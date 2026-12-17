"""Bounded capability inference for unfamiliar Director missions."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.state_machine import MissionStateMachine
from services.director.workforce import (
    CapabilityInferenceResult,
    CapabilityRequirement,
    ModelCapabilityInference,
    WorkforceAdmissionDenied,
    WorkforceRuntimeService,
    canonical_evidence_refs,
)
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore
from tests.workforce_support import workspace_manifest

SECOND_TASK_ID = "task-inference-second"


class WorkspaceFakeAdapter(FakeNativeAdapter):
    scope_type = "workspace"


class ScriptedInference:
    def __init__(self, builder):
        self.builder = builder
        self.requests = []

    async def infer(self, request):
        self.requests.append(request)
        return self.builder(request)


class FailingInference:
    async def infer(self, request):
        raise RuntimeError("provider unavailable")


class FakeGateway:
    def __init__(self, payload):
        self.payload = payload
        self.prompts = []

    async def complete_async_structured(self, prompt, **kwargs):
        self.prompts.append(prompt)
        return SimpleNamespace(
            ok=True,
            text=json.dumps(self.payload),
            provider="fake_gateway",
            model="fake-model",
            reason="",
        )


def _objective_ref(objective: str) -> str:
    return f"mission:objective:{hashlib.sha256(objective.encode('utf-8')).hexdigest()[:16]}"


def _store(
    *,
    first_description: str,
    second_description: str,
    objective: str = "Handle an unfamiliar mission",
    second_depends_on: tuple[str, ...] = (),
    policy_pairs: list[dict] | None = None,
) -> MemoryMissionStore:
    store = MemoryMissionStore()
    store.row["task_ids"] = [store.task_id, SECOND_TASK_ID]
    store.row["state_snapshot"] = MissionStateMachine.initial_state(
        [store.task_id, SECOND_TASK_ID]
    )
    store.task["payload"] = {
        "id": store.task_id,
        "scope_type": "workspace",
        "workspace_id": store.workspace_id,
        "mission_id": store.mission_id,
        "status": "approval_required",
        "description": first_description,
    }
    store.extra_tasks[SECOND_TASK_ID] = {
        "id": SECOND_TASK_ID,
        "scope_type": "workspace",
        "workspace_id": store.workspace_id,
        "status": "approval_required",
        "payload": {
            "id": SECOND_TASK_ID,
            "scope_type": "workspace",
            "workspace_id": store.workspace_id,
            "mission_id": store.mission_id,
            "status": "approval_required",
            "description": second_description,
            "depends_on": list(second_depends_on),
        },
    }
    if policy_pairs is not None:
        store.workspace_admission_policy["allowed_specialists"] = policy_pairs
    store.row["state_snapshot"]["mission_type"] = "unfamiliar_mission"
    store.row["state_snapshot"]["objective"] = objective
    return store


def _runtime(store: MemoryMissionStore, pairs: tuple[tuple[str, str], ...]) -> MissionOrchestrationRuntime:
    registry = AdapterRegistry()
    for engine_id, capability in pairs:
        adapter = WorkspaceFakeAdapter(engine_id, f"{engine_id} completed.", capability=capability)
        registry.register(
            adapter,
            manifest=workspace_manifest(engine_id, tuple(sorted(adapter.capabilities))),
        )
    return MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
    )


def _requirement(
    request,
    capability: str,
    task_id: str,
    *,
    necessity: str = "required",
    rationale: str = "Inferred from the mission task.",
    confidence: float = 0.8,
) -> CapabilityRequirement:
    refs = canonical_evidence_refs(request)
    task_ref = f"task:{task_id}:description"
    assert task_ref in refs
    return CapabilityRequirement(
        capability=capability,
        necessity=necessity,
        rationale=rationale,
        confidence=confidence,
        evidence_refs=(task_ref,),
        task_ids=(task_id,),
        risk_class="LOW",
        side_effect_class="advisory_only",
        origin="model_inference",
    )


@pytest.mark.asyncio
async def test_missing_model_inference_is_reported_as_incomplete_not_success() -> None:
    store = _store(
        first_description="Coordinate a specialist workflow",
        second_description="Verify the resulting evidence",
        objective="Coordinate an unfamiliar specialist workflow",
    )
    service = WorkforceRuntimeService(
        _runtime(store, (("content_intelligence", "research.analyze"),))
    )

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Coordinate an unfamiliar specialist workflow",
        actor_id="operator-1",
        identity_verified=True,
    )

    assert design.profile.inference_used is False
    assert design.profile.inference_provider == "deterministic_fallback"
    assert "capability_inference_not_configured" in design.profile.reason_codes
    assert design.design.roles == ()
    assert design.design.status == "NEEDS_REVIEW"
    assert design.validation.allowed is False
    assert store.events == []


@pytest.mark.asyncio
async def test_natural_language_mission_uses_bounded_canonical_inference() -> None:
    store = _store(
        first_description="Analyze the campaign evidence",
        second_description="Draft the campaign brief",
        objective="Research and draft the campaign",
    )
    inference = ScriptedInference(
        lambda request: CapabilityInferenceResult(
            requirements=(
                _requirement(request, "research.analyze", store.task_id),
                _requirement(request, "content.draft_text", SECOND_TASK_ID),
            ),
            provider="scripted_gateway",
            model="scripted-model",
            used=True,
        )
    )
    service = WorkforceRuntimeService(
        _runtime(
            store,
            (
                ("content_intelligence", "research.analyze"),
                ("content_drafting", "content.draft_text"),
            ),
        ),
        inference=inference,
    )

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
    )

    assert inference.requests
    assert design.profile.inference_used is True
    assert design.profile.inference_provider == "scripted_gateway"
    assert design.design.status == "READY"
    assert {role.primary_capability for role in design.design.roles} == {
        "research.analyze",
        "content.draft_text",
    }
    assert design.validation.allowed is True
    assert store.events == []

    preview = await service.preview(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
    )
    assert preview.plan is not None
    assert len(preview.plan.selected) == 2
    assert store.events == []


@pytest.mark.asyncio
async def test_unregistered_task_capabilities_trigger_bounded_inference() -> None:
    store = _store(
        first_description="Analyze the campaign evidence",
        second_description="Draft the campaign brief",
        objective="Research and draft the campaign",
    )
    store.task["payload"]["capability"] = "legacy.unregistered_research"
    store.extra_tasks[SECOND_TASK_ID]["payload"]["capability"] = "legacy.unregistered_drafting"
    inference = ScriptedInference(
        lambda request: CapabilityInferenceResult(
            requirements=(
                _requirement(request, "research.analyze", store.task_id),
                _requirement(request, "content.draft_text", SECOND_TASK_ID),
            ),
            provider="scripted_gateway",
            model="scripted-model",
            used=True,
        )
    )
    service = WorkforceRuntimeService(
        _runtime(
            store,
            (
                ("content_intelligence", "research.analyze"),
                ("content_drafting", "content.draft_text"),
            ),
        ),
        inference=inference,
    )

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
    )

    assert inference.requests
    assert "capability_requirement_unregistered" in design.profile.reason_codes
    assert design.profile.inference_used is True
    assert design.profile.inference_provider == "scripted_gateway"
    assert {
        role.primary_capability for role in design.design.roles
    } >= {"research.analyze", "content.draft_text"}
    assert store.events == []


@pytest.mark.asyncio
async def test_hallucinated_capability_is_rejected_as_an_explicit_proposed_gap() -> None:
    store = _store(
        first_description="Optimize the quantum workflow",
        second_description="Validate the result",
        objective="Optimize an unfamiliar quantum workflow",
    )
    objective = "Optimize an unfamiliar quantum workflow"
    inference = ModelCapabilityInference(
        gateway_factory=lambda: FakeGateway(
            {
                "requirements": [
                    {
                        "capability": "quantum.optimize",
                        "necessity": "required",
                        "rationale": "The mission asks for quantum optimization.",
                        "confidence": 0.8,
                        "evidence_refs": [_objective_ref(objective)],
                        "task_ids": [store.task_id],
                        "risk_class": "LOW",
                        "side_effect_class": "advisory_only",
                    }
                ],
                "proposed_capability_gaps": [],
            }
        )
    )
    service = WorkforceRuntimeService(
        _runtime(store, (("content_intelligence", "research.analyze"),)),
        inference=inference,
    )

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Optimize an unfamiliar quantum workflow",
        actor_id="operator-1",
        identity_verified=True,
    )

    assert all(
        item.capability != "quantum.optimize" for item in design.profile.requirements
    )
    gap = next(
        item for item in design.design.gaps if item.capability == "proposed.quantum.optimize"
    )
    assert gap.kind == "capability_not_registered"
    assert gap.origin == "model_proposal"
    assert gap.safe_next_steps
    assert design.design.roles == ()
    assert design.design.status == "UNSUPPORTED"
    assert design.validation.allowed is False
    assert store.events == []


@pytest.mark.asyncio
async def test_proposed_capability_cannot_execute_even_if_an_adapter_matches_it() -> None:
    store = _store(
        first_description="Optimize the quantum workflow",
        second_description="Validate the result",
        objective="Optimize an unfamiliar quantum workflow",
        policy_pairs=[
            {
                "engine_id": "proposed_engine",
                "capability": "proposed.quantum.optimize",
            }
        ],
    )
    inference = ScriptedInference(
        lambda request: CapabilityInferenceResult(
            proposed_requirements=(
                CapabilityRequirement(
                    capability="proposed.quantum.optimize",
                    necessity="required",
                    rationale="No registered capability exists.",
                    confidence=0.8,
                    evidence_refs=(canonical_evidence_refs(request)[0],),
                    origin="model_proposal",
                ),
            ),
            provider="scripted_gateway",
            model="scripted-model",
            used=True,
        )
    )
    service = WorkforceRuntimeService(
        _runtime(store, (("proposed_engine", "proposed.quantum.optimize"),)),
        inference=inference,
    )

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Optimize an unfamiliar quantum workflow",
        actor_id="operator-1",
        identity_verified=True,
    )

    assert design.design.roles == ()
    assert design.design.status == "UNSUPPORTED"
    assert design.validation.allowed is False
    gap = next(
        item
        for item in design.design.gaps
        if item.capability == "proposed.quantum.optimize"
    )
    assert gap.kind == "capability_not_registered"
    assert store.events == []


@pytest.mark.asyncio
async def test_inference_rejects_unavailable_tools_and_authority_claims() -> None:
    store = _store(
        first_description="Analyze the campaign evidence",
        second_description="Draft the campaign brief",
        objective="Research and draft the campaign",
    )
    objective = "Research and draft the campaign"
    inference = ModelCapabilityInference(
        gateway_factory=lambda: FakeGateway(
            {
                "requirements": [
                    {
                        "capability": "research.analyze",
                        "necessity": "required",
                        "rationale": "Analyze evidence with an unapproved tool.",
                        "confidence": 0.8,
                        "evidence_refs": [f"task:{store.task_id}:description"],
                        "task_ids": [store.task_id],
                        "requested_tools": ["shell.exec"],
                        "risk_class": "LOW",
                        "side_effect_class": "advisory_only",
                    },
                    {
                        "capability": "content.draft_text",
                        "necessity": "required",
                        "rationale": "Model asks for external action.",
                        "confidence": 0.8,
                        "evidence_refs": [f"task:{SECOND_TASK_ID}:description"],
                        "task_ids": [SECOND_TASK_ID],
                        "risk_class": "LOW",
                        "side_effect_class": "external_action",
                    },
                ],
                "proposed_capability_gaps": [],
            }
        )
    )
    service = WorkforceRuntimeService(
        _runtime(
            store,
            (
                ("content_intelligence", "research.analyze"),
                ("content_drafting", "content.draft_text"),
            ),
        ),
        inference=inference,
    )

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective=objective,
        actor_id="operator-1",
        identity_verified=True,
    )

    assert design.profile.inference_used is True
    assert design.design.roles == ()
    assert design.design.status == "NEEDS_REVIEW"
    assert design.validation.allowed is False
    assert "model_requirement_tool_unavailable" in design.profile.reason_codes
    assert "model_requirement_authority_claim_rejected" in design.profile.reason_codes
    assert store.events == []


@pytest.mark.asyncio
async def test_model_inference_is_workspace_allowlisted_and_fails_closed() -> None:
    store = _store(
        first_description="Analyze the campaign evidence",
        second_description="Draft the campaign brief",
        objective="Research and draft the campaign",
    )
    inference = ModelCapabilityInference(
        gateway_factory=lambda: FakeGateway(
            {"requirements": [], "proposed_capability_gaps": []}
        ),
        allowed_workspaces=frozenset({"workspace-other"}),
    )
    service = WorkforceRuntimeService(
        _runtime(
            store,
            (
                ("content_intelligence", "research.analyze"),
                ("content_drafting", "content.draft_text"),
            ),
        ),
        inference=inference,
    )

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
    )

    assert design.profile.inference_used is False
    assert "capability_inference_workspace_not_enabled" in design.profile.reason_codes
    assert design.design.roles == ()
    assert design.design.status == "NEEDS_REVIEW"
    assert store.events == []


@pytest.mark.asyncio
async def test_model_unavailable_returns_deterministic_profile_and_fails_closed() -> None:
    store = _store(
        first_description="Analyze the campaign evidence",
        second_description="Draft the campaign brief",
        objective="Research and draft the campaign",
    )
    service = WorkforceRuntimeService(
        _runtime(store, (("content_intelligence", "research.analyze"),)),
        inference=FailingInference(),
    )

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
    )

    assert design.profile.inference_used is False
    assert design.profile.inference_provider == "deterministic_fallback"
    assert "capability_inference_unavailable" in design.profile.reason_codes
    assert design.design.status == "NEEDS_REVIEW"
    assert design.validation.allowed is False
    assert store.events == []


@pytest.mark.asyncio
async def test_publishing_mission_is_knowledge_base_only_and_rejects_web_research() -> None:
    store = _store(
        first_description="Select the source topic from the brand Knowledge Base",
        second_description="Draft the devotional",
        objective="Publish a New Nature devotional from the brand Knowledge Base",
        second_depends_on=(),
        policy_pairs=[
            {"engine_id": "content_intelligence", "capability": "research.analyze"},
            {"engine_id": "knowledge_base", "capability": "knowledge.retrieve_brand_material"},
            {"engine_id": "content_drafting", "capability": "content.draft_text"},
        ],
    )
    store.extra_tasks[SECOND_TASK_ID]["payload"]["depends_on"] = [store.task_id]
    objective = "Publish a New Nature devotional from the brand Knowledge Base"
    gateway = FakeGateway(
        {
            "requirements": [
                    {
                        "capability": "research.analyze",
                        "necessity": "required",
                        "rationale": "Model suggested external research.",
                        "confidence": 0.8,
                        "evidence_refs": [f"task:{store.task_id}:description"],
                        "task_ids": [store.task_id],
                        "risk_class": "LOW",
                        "side_effect_class": "advisory_only",
                    },
                    {
                        "capability": "content.draft_text",
                        "necessity": "required",
                        "rationale": "Draft the publishing output.",
                        "confidence": 0.8,
                        "evidence_refs": [f"task:{SECOND_TASK_ID}:description"],
                        "task_ids": [SECOND_TASK_ID],
                        "risk_class": "LOW",
                        "side_effect_class": "advisory_only",
                    },
            ],
            "proposed_capability_gaps": [
                {
                    "capability_label": "web research",
                    "necessity": "required",
                    "rationale": "Model suggested external research.",
                    "confidence": 0.7,
                    "evidence_refs": [_objective_ref(objective)],
                    "task_ids": [store.task_id],
                    "risk_class": "LOW",
                }
            ],
        }
    )
    inference = ModelCapabilityInference(gateway_factory=lambda: gateway)
    service = WorkforceRuntimeService(
        _runtime(
            store,
            (
                ("content_intelligence", "research.analyze"),
                ("knowledge_base", "knowledge.retrieve_brand_material"),
                ("content_drafting", "content.draft_text"),
            ),
        ),
        inference=inference,
    )

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Publish a New Nature devotional from the brand Knowledge Base",
        constraints=("knowledge_base_only",),
        actor_id="operator-1",
        identity_verified=True,
    )

    prompt = gateway.prompts[0]
    assert "content-publishing mission" in prompt
    assert "engine=knowledge_base" in prompt
    assert "engine=content_drafting" in prompt
    assert "engine=content_intelligence" not in prompt
    assert {role.primary_capability for role in design.design.roles} == {
        "knowledge.retrieve_brand_material",
        "content.draft_text",
    }
    assert all(role.engine_id != "content_intelligence" for role in design.design.roles)
    assert "publishing_internet_research_forbidden" in design.design.reason_codes
    assert "publishing_knowledge_base_required" in design.design.reason_codes
    assert design.design.status == "READY"
    assert store.events == []


@pytest.mark.asyncio
async def test_publishing_guard_blocks_declared_research_without_any_model() -> None:
    store = _store(
        first_description="Select the source topic from the brand Knowledge Base",
        second_description="Draft the devotional",
        objective="Publish a New Nature devotional from the brand Knowledge Base",
        policy_pairs=[
            {"engine_id": "content_intelligence", "capability": "research.analyze"},
            {"engine_id": "content_drafting", "capability": "content.draft_text"},
        ],
    )
    store.task["payload"]["capability"] = "research.analyze"
    store.extra_tasks[SECOND_TASK_ID]["payload"]["capability"] = "content.draft_text"
    service = WorkforceRuntimeService(
        _runtime(
            store,
            (
                ("content_intelligence", "research.analyze"),
                ("content_drafting", "content.draft_text"),
            ),
        )
    )

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Publish a New Nature devotional from the brand Knowledge Base",
        actor_id="operator-1",
        identity_verified=True,
    )

    assert design.profile.inference_used is False
    assert design.design.status == "UNSUPPORTED"
    assert design.validation.allowed is False
    assert all(role.engine_id != "content_intelligence" for role in design.design.roles)
    assert {
        gap.capability for gap in design.design.gaps if gap.blocking
    } >= {
        "proposed.research_analyze",
        "proposed.publishing_knowledge_base_retrieval",
    }
    assert "publishing_internet_research_forbidden" in design.design.reason_codes

    with pytest.raises(WorkforceAdmissionDenied):
        await service.spawn(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            objective="Publish a New Nature devotional from the brand Knowledge Base",
            actor_id="operator-1",
            identity_verified=True,
            idempotency_prefix="wf-publishing-guard",
            correlation_id="corr-wf-publishing-guard",
        )
    assert store.events == []


@pytest.mark.asyncio
async def test_inferred_candidate_cannot_bypass_workspace_policy_or_identity() -> None:
    store = _store(
        first_description="Analyze the campaign evidence",
        second_description="Draft the campaign brief",
        objective="Research and draft the campaign",
        policy_pairs=[
            {"engine_id": "content_drafting", "capability": "content.draft_text"}
        ],
    )
    inference = ScriptedInference(
        lambda request: CapabilityInferenceResult(
            requirements=(
                _requirement(request, "research.analyze", store.task_id),
                _requirement(request, "content.draft_text", SECOND_TASK_ID),
            ),
            provider="scripted_gateway",
            model="scripted-model",
            used=True,
        )
    )
    service = WorkforceRuntimeService(
        _runtime(
            store,
            (
                ("content_intelligence", "research.analyze"),
                ("content_drafting", "content.draft_text"),
            ),
        ),
        inference=inference,
    )

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
    )
    assert design.design.status == "BLOCKED"
    assert design.validation.allowed is False
    assert any(gap.kind == "capability_policy_denied" for gap in design.design.gaps)

    with pytest.raises(WorkforceAdmissionDenied):
        await service.spawn(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            objective="Research and draft the campaign",
            actor_id="operator-1",
            identity_verified=True,
            idempotency_prefix="wf-inference-denied",
            correlation_id="corr-wf-inference-denied",
        )
    assert store.events == []

    unverified_identity = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=False,
    )
    assert unverified_identity.validation.allowed is False
    assert "actor_identity_unverified" in unverified_identity.validation.reason_codes
    assert store.events == []
