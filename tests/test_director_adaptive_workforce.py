"""Adaptive workforce: mission-driven capability composition and safety boundaries."""
from __future__ import annotations

import pytest

from services.director.orchestration.contracts import AdapterRegistry
from services.director.plan_contract import ReplanTrigger
from services.director.workforce import (
    AdaptiveWorkforceCoordinator,
    CapabilityCatalogue,
    CapabilityDescriptor,
    CapabilityRequirement,
    MissionUnderstanding,
    RoleManifest,
    WorkforceAdmissionContext,
    WorkforceLimits,
    WorkforceOutcome,
    validate_workforce,
)
from services.director.workforce.catalogue import CataloguePolicy
from tests.workforce_support import workspace_manifest


class WorkspaceAdapter:
    scope_type = "workspace"
    max_concurrency = 2
    timeout_seconds = 30.0

    def __init__(self, engine_id: str, capabilities: tuple[str, ...]):
        self.engine_id = engine_id
        self.capabilities = frozenset(capabilities)


def _registry(*adapters: WorkspaceAdapter) -> AdapterRegistry:
    registry = AdapterRegistry()
    for adapter in adapters:
        registry.register(
            adapter,
            manifest=workspace_manifest(
                adapter.engine_id, tuple(sorted(adapter.capabilities))
            ),
        )
    return registry


def _policy(*pairs: tuple[str, str], enabled: bool = True) -> CataloguePolicy:
    return CataloguePolicy(
        workspace_id="workspace-1",
        enabled=enabled,
        allowed_pairs=frozenset(pairs),
    )


def _catalogue(registry: AdapterRegistry, policy: CataloguePolicy) -> CapabilityCatalogue:
    return CapabilityCatalogue.from_adapter_registry(
        registry, policy=policy, scope_type="workspace"
    )


def _profile(
    tasks: list[dict],
    *,
    requested_requirements: list[CapabilityRequirement] | None = None,
):
    return MissionUnderstanding().infer(
        mission_id="mission-1",
        workspace_id="workspace-1",
        objective="Deliver the mission with evidence",
        tasks=tasks,
        requested_requirements=requested_requirements or (),
    )


def _design(
    tasks: list[dict],
    *,
    registry: AdapterRegistry | None = None,
    policy: CataloguePolicy | None = None,
    limits: WorkforceLimits | None = None,
    requested_requirements: list[CapabilityRequirement] | None = None,
):
    registry = registry or _registry(
        WorkspaceAdapter("research", ("research.analyze",)),
        WorkspaceAdapter("drafting", ("content.draft_text",)),
        WorkspaceAdapter("meta", ("platform.health",)),
    )
    policy = policy or _policy(
        ("research", "research.analyze"),
        ("drafting", "content.draft_text"),
        ("meta", "platform.health"),
    )
    catalogue = _catalogue(registry, policy)
    profile = _profile(tasks, requested_requirements=requested_requirements)
    design = AdaptiveWorkforceCoordinator().design(
        profile=profile,
        catalogue=catalogue,
        task_ids=[task["task_id"] for task in tasks],
        limits=limits,
    )
    return design, catalogue, policy


def _context(
    *,
    policy: CataloguePolicy | None,
    task_ids: tuple[str, ...],
    identity_verified: bool = True,
    workspace_id: str = "workspace-1",
    budget_max_tokens: int | None = None,
    budget_tokens_used: int = 0,
    budget_exhausted: bool = False,
) -> WorkforceAdmissionContext:
    return WorkforceAdmissionContext(
        mission_id="mission-1",
        scope_type="workspace",
        workspace_id=workspace_id,
        actor_id="operator-1",
        identity_verified=identity_verified,
        policy=policy,
        budget_max_tokens=budget_max_tokens,
        budget_tokens_used=budget_tokens_used,
        budget_exhausted=budget_exhausted,
        mission_task_ids=task_ids,
    )


def test_familiar_mission_composes_roles_from_registered_capabilities() -> None:
    design, catalogue, policy = _design(
        [
            {"task_id": "t1", "description": "Research the market", "capability": "research.analyze"},
            {"task_id": "t2", "description": "Draft the brief", "capability": "content.draft_text"},
        ]
    )

    assert design.status == "READY"
    assert [role.primary_capability for role in design.roles] == [
        "research.analyze",
        "content.draft_text",
    ]
    validation = validate_workforce(
        design,
        context=_context(policy=policy, task_ids=("t1", "t2")),
        catalogue=catalogue,
    )
    assert validation.allowed is True
    assert validation.status == "VALIDATED"
    assert validation.authority_granted is False
    assert validation.execution_requested is False


def test_unfamiliar_mission_is_composed_from_capabilities_not_a_fixed_roster() -> None:
    design, _, _ = _design(
        [
            {"task_id": "t1", "description": "Analyze evidence", "capability": "research.analyze"},
            {"task_id": "t2", "description": "Draft narrative", "capability": "content.draft_text"},
            {"task_id": "t3", "description": "Check platform state", "capability": "platform.health"},
        ],
        registry=_registry(
            WorkspaceAdapter("research", ("research.analyze",)),
            WorkspaceAdapter("drafting", ("content.draft_text",)),
            WorkspaceAdapter("meta", ("platform.health",)),
        ),
    )

    assert design.status == "READY"
    assert {role.primary_capability for role in design.roles} == {
        "research.analyze",
        "content.draft_text",
        "platform.health",
    }
    assert {role.engine_id for role in design.roles} == {"research", "drafting", "meta"}
    assert all(role.source == "synthesized_from_registered_capability" for role in design.roles)
    assert all(role.authority_scope == "advisory" for role in design.roles)


def test_unregistered_capability_is_explicit_unsupported_gap_with_evidence() -> None:
    design, catalogue, policy = _design(
        [{"task_id": "t1", "description": "Optimize a quantum circuit", "capability": "quantum.optimize"}]
    )

    assert design.status == "UNSUPPORTED"
    assert design.roles == ()
    gap = design.gaps[0]
    assert gap.kind == "capability_not_registered"
    assert gap.blocking is True
    assert gap.confidence > 0.0
    assert gap.evidence_refs
    assert gap.safe_next_steps
    validation = validate_workforce(
        design,
        context=_context(policy=policy, task_ids=("t1",)),
        catalogue=catalogue,
    )
    assert validation.allowed is False
    assert "design_not_admissible:unsupported" in validation.reason_codes


def test_policy_denied_capability_is_blocked_not_reported_as_missing() -> None:
    design, catalogue, policy = _design(
        [{"task_id": "t1", "description": "Check platform", "capability": "platform.health"}],
        policy=_policy(("research", "research.analyze")),
    )

    assert design.status == "BLOCKED"
    assert design.roles == ()
    gap = design.gaps[0]
    assert gap.kind == "capability_policy_denied"
    assert gap.blocking is True
    validation = validate_workforce(
        design,
        context=_context(policy=policy, task_ids=("t1",)),
        catalogue=catalogue,
    )
    assert validation.allowed is False


def test_unverified_manifest_is_not_selectable() -> None:
    catalogue = CapabilityCatalogue(
        [
            CapabilityDescriptor(
                capability="research.analyze",
                engine_id="research",
                scope_type="workspace",
                trust_level="unverified",
                policy_allowed=True,
            )
        ],
        policy=_policy(("research", "research.analyze")),
        scope_type="workspace",
    )
    profile = _profile(
        [{"task_id": "t1", "description": "Research", "capability": "research.analyze"}]
    )
    design = AdaptiveWorkforceCoordinator().design(
        profile=profile, catalogue=catalogue, task_ids=["t1"]
    )

    assert design.status == "UNSUPPORTED"
    assert design.gaps[0].kind == "capability_manifest_unverified"
    assert design.roles == ()


def test_registered_adapter_without_manifest_is_not_trusted_by_default() -> None:
    registry = AdapterRegistry()
    registry.register(WorkspaceAdapter("research", ("research.analyze",)))
    policy = _policy(("research", "research.analyze"))
    profile = _profile(
        [{"task_id": "t1", "description": "Research", "capability": "research.analyze"}]
    )

    design = AdaptiveWorkforceCoordinator().design(
        profile=profile,
        catalogue=_catalogue(registry, policy),
        task_ids=["t1"],
    )

    assert design.status == "UNSUPPORTED"
    assert design.roles == ()
    assert design.gaps[0].kind == "capability_manifest_unverified"
    assert "specialist_manifest_unverified" in design.reason_codes


def test_unavailable_tool_is_an_explicit_gap_and_denies_validation() -> None:
    requirement = CapabilityRequirement(
        capability="research.analyze",
        necessity="required",
        rationale="The mission needs web evidence",
        confidence=0.9,
        evidence_refs=("mission:tool-requirement",),
        task_ids=("t1",),
        requested_tools=("web.search",),
    )
    design, catalogue, policy = _design(
        [{"task_id": "t1", "description": "Research", "capability": "research.analyze"}],
        requested_requirements=[requirement],
    )

    assert design.status == "BLOCKED"
    assert design.roles == ()
    assert design.gaps[0].kind == "capability_tool_unavailable"
    validation = validate_workforce(
        design,
        context=_context(policy=policy, task_ids=("t1",)),
        catalogue=catalogue,
    )
    assert validation.allowed is False


def test_internal_write_and_external_action_capabilities_are_not_synthesized() -> None:
    for side_effect, expected_kind in (
        ("internal_write", "capability_internal_write_requires_governed_execution"),
        ("external_action", "capability_external_action_requires_decision_gate"),
    ):
        catalogue = CapabilityCatalogue(
            [
                CapabilityDescriptor(
                    capability="platform.change",
                    engine_id="platform",
                    scope_type="workspace",
                    trust_level="trusted",
                    policy_allowed=True,
                    side_effect_class=side_effect,
                )
            ],
            policy=_policy(("platform", "platform.change")),
            scope_type="workspace",
        )
        profile = _profile(
            [{"task_id": "t1", "description": "Change", "capability": "platform.change"}]
        )
        design = AdaptiveWorkforceCoordinator().design(
            profile=profile, catalogue=catalogue, task_ids=["t1"]
        )

        assert design.status == "BLOCKED"
        assert design.roles == ()
        assert design.gaps[0].kind == expected_kind


def test_budget_exhaustion_and_insufficient_budget_deny_admission() -> None:
    design, catalogue, policy = _design(
        [{"task_id": "t1", "description": "Research", "capability": "research.analyze"}]
    )
    exhausted = validate_workforce(
        design,
        context=_context(policy=policy, task_ids=("t1",), budget_exhausted=True),
        catalogue=catalogue,
    )
    assert exhausted.allowed is False
    assert "mission_budget_exhausted" in exhausted.reason_codes

    too_small = validate_workforce(
        design,
        context=_context(
            policy=policy,
            task_ids=("t1",),
            budget_max_tokens=100,
            budget_tokens_used=0,
        ),
        catalogue=catalogue,
    )
    assert too_small.allowed is False
    assert "role_exceeds_remaining_budget" in too_small.reason_codes


def test_identity_and_workspace_boundaries_are_enforced() -> None:
    design, catalogue, policy = _design(
        [{"task_id": "t1", "description": "Research", "capability": "research.analyze"}]
    )
    unverified = validate_workforce(
        design,
        context=_context(policy=policy, task_ids=("t1",), identity_verified=False),
        catalogue=catalogue,
    )
    assert unverified.allowed is False
    assert "actor_identity_unverified" in unverified.reason_codes

    wrong_workspace = validate_workforce(
        design,
        context=_context(policy=policy, task_ids=("t1",), workspace_id="workspace-2"),
        catalogue=catalogue,
    )
    assert wrong_workspace.allowed is False
    assert "workspace_boundary_mismatch" in wrong_workspace.reason_codes


def test_replanning_adds_one_bounded_followup_role_and_then_exhausts() -> None:
    design, catalogue, _ = _design(
        [
            {"task_id": "t1", "description": "Research", "capability": "research.analyze"},
            {"task_id": "t2", "description": "Draft", "capability": "content.draft_text"},
        ]
    )
    coordinator = AdaptiveWorkforceCoordinator()
    completed = WorkforceOutcome(
        role_id=design.roles[0].role_id,
        task_id="t1",
        capability="research.analyze",
        engine_id="research",
        agent_id=design.roles[0].role_id,
        status="completed",
        evidence_refs=("source:research",),
        confidence=0.8,
    )
    trigger = ReplanTrigger(
        reason="Missing evidence",
        severity="medium",
        evidence_refs=("source:research",),
        observed_deviation="The drafting capability has no evidence.",
    )
    decision = coordinator.replan(
        design=design,
        outcomes=[completed],
        catalogue=catalogue,
        trigger=trigger,
        task_ids=["t1", "t2"],
    )

    assert decision.allowed is True
    assert decision.status == "REPLANNED"
    assert [role.primary_capability for role in decision.added_roles] == ["content.draft_text"]
    assert decision.next_design.replans_used == 1
    assert decision.authority_granted is False

    exhausted = coordinator.replan(
        design=decision.next_design,
        outcomes=[completed],
        catalogue=catalogue,
        trigger=trigger,
        task_ids=["t1", "t2"],
    )
    assert exhausted.allowed is False
    assert exhausted.status == "REPLAN_EXHAUSTED"
    assert exhausted.requires_operator is True


def test_replan_preserves_existing_requirements_and_adds_new_ones() -> None:
    registry = _registry(
        WorkspaceAdapter("research", ("research.analyze",)),
        WorkspaceAdapter("drafting", ("content.draft_text",)),
        WorkspaceAdapter("review", ("design.review",)),
    )
    policy = _policy(
        ("research", "research.analyze"),
        ("drafting", "content.draft_text"),
        ("review", "design.review"),
    )
    design, catalogue, _ = _design(
        [
            {"task_id": "t1", "description": "Research", "capability": "research.analyze"},
            {"task_id": "t2", "description": "Draft", "capability": "content.draft_text"},
        ],
        registry=registry,
        policy=policy,
    )
    trigger = ReplanTrigger(
        reason="New evidence requirement",
        severity="medium",
        evidence_refs=("operator:review",),
        observed_deviation="The mission now needs a design review.",
    )

    decision = AdaptiveWorkforceCoordinator().replan(
        design=design,
        outcomes=(),
        catalogue=catalogue,
        trigger=trigger,
        new_requirements=[
            CapabilityRequirement(
                capability="design.review",
                rationale="An operator added a design review requirement.",
                confidence=0.8,
                evidence_refs=("operator:review",),
            )
        ],
        task_ids=["t1", "t2"],
    )

    assert decision.allowed is True
    assert decision.next_design.profile.requirement("research.analyze") is not None
    assert decision.next_design.profile.requirement("content.draft_text") is not None
    assert decision.next_design.profile.requirement("design.review") is not None
    assert any(
        role.primary_capability == "design.review" for role in decision.added_roles
    )


def test_completion_requires_evidence_and_reports_partial_blocked_and_unsupported() -> None:
    design, _, _ = _design(
        [
            {"task_id": "t1", "description": "Research", "capability": "research.analyze"},
            {"task_id": "t2", "description": "Draft", "capability": "content.draft_text"},
        ]
    )
    coordinator = AdaptiveWorkforceCoordinator()
    no_evidence = coordinator.assess_completion(
        design=design,
        outcomes=[
            WorkforceOutcome(
                role_id=design.roles[0].role_id,
                task_id="t1",
                capability="research.analyze",
                engine_id="research",
                agent_id=design.roles[0].role_id,
                status="completed",
                evidence_refs=(),
            )
        ],
    )
    assert no_evidence.status == "NEEDS_EVIDENCE"
    assert any("completion_evidence_missing" in code for code in no_evidence.reason_codes)

    partial = coordinator.assess_completion(
        design=design,
        outcomes=[
            WorkforceOutcome(
                role_id=design.roles[0].role_id,
                task_id="t1",
                capability="research.analyze",
                engine_id="research",
                agent_id=design.roles[0].role_id,
                status="completed",
                evidence_refs=("source:research",),
                confidence=0.8,
            )
        ],
    )
    assert partial.status == "PARTIAL"
    assert partial.missing_capabilities == ("content.draft_text",)

    complete = coordinator.assess_completion(
        design=design,
        outcomes=[
            WorkforceOutcome(
                role_id=design.roles[0].role_id,
                task_id="t1",
                capability="research.analyze",
                engine_id="research",
                agent_id=design.roles[0].role_id,
                status="completed",
                evidence_refs=("source:research",),
                confidence=0.8,
            ),
            WorkforceOutcome(
                role_id=design.roles[1].role_id,
                task_id="t2",
                capability="content.draft_text",
                engine_id="drafting",
                agent_id=design.roles[1].role_id,
                status="completed",
                evidence_refs=("source:drafting",),
                confidence=0.9,
            ),
        ],
    )
    assert complete.status == "COMPLETE"
    assert complete.reason_codes == ("all_required_capabilities_evidence_backed",)
    assert complete.authority_granted is False

    unsupported_design, _, _ = _design(
        [{"task_id": "t1", "description": "Unknown", "capability": "quantum.optimize"}]
    )
    unsupported = coordinator.assess_completion(design=unsupported_design, outcomes=[])
    assert unsupported.status == "UNSUPPORTED"
    assert unsupported.unsupported_capabilities == ("quantum.optimize",)

    blocked_design, _, _ = _design(
        [{"task_id": "t1", "description": "Check platform", "capability": "platform.health"}],
        policy=_policy(("research", "research.analyze")),
    )
    blocked = coordinator.assess_completion(design=blocked_design, outcomes=[])
    assert blocked.status == "BLOCKED"
    assert blocked.blocked_capabilities == ("platform.health",)


def test_role_manifest_has_required_fields_and_stable_fingerprint() -> None:
    design, _, _ = _design(
        [{"task_id": "t1", "description": "Research", "capability": "research.analyze"}]
    )
    role = design.roles[0]
    assert isinstance(role, RoleManifest)
    assert role.role_id.startswith("role_")
    assert role.objective
    assert role.responsibilities
    assert role.required_capabilities == ("research.analyze",)
    assert role.input_contract == "kdo.director.mission-task-context.v1"
    assert role.output_contract == "kdo.director.engine-contribution.v1"
    assert role.dependencies == ()
    assert role.estimated_tokens >= 100
    assert role.risk_class in {"LOW", "MEDIUM", "HIGH", "CRITICAL"}
    assert role.allowed_tools == ()
    assert role.authority_scope == "advisory"
    assert role.fingerprint == role.compute_fingerprint()
    assert role.fingerprint.startswith("sha256:")


def test_operator_view_is_concise_and_does_not_expose_raw_internal_state() -> None:
    design, catalogue, policy = _design(
        [{"task_id": "t1", "description": "Research", "capability": "research.analyze"}]
    )
    validation = validate_workforce(
        design,
        context=_context(policy=policy, task_ids=("t1",)),
        catalogue=catalogue,
    )
    view = design.to_operator_view()

    assert view["status"] == "READY"
    assert view["headline"].startswith("Workforce ready")
    assert view["authority"] == "advisory_only"
    assert view["execution_started"] is False
    assert "state_snapshot" not in view
    assert "profile" not in view
    assert "signature" not in view
    assert "fingerprint" not in view["roles"][0]
    assert validation.to_operator_view()["execution_started"] is False


def test_catalogue_reports_registration_and_policy_as_distinct_facts() -> None:
    registry = _registry(WorkspaceAdapter("research", ("research.analyze",)))
    catalogue = _catalogue(registry, _policy(("research", "research.analyze")))
    descriptor = catalogue.descriptors_for("research.analyze")[0]
    assert descriptor.registered is True
    assert descriptor.policy_allowed is True

    denied_catalogue = _catalogue(registry, _policy(("other", "research.analyze")))
    denied = denied_catalogue.descriptors_for("research.analyze")[0]
    assert denied.registered is True
    assert denied.policy_allowed is False


@pytest.mark.parametrize(
    "bad_requirement",
    [
        {"capability": "research.analyze", "rationale": "x", "confidence": 0.9},
    ],
)
def test_requirement_requires_evidence(bad_requirement: dict) -> None:
    with pytest.raises(Exception, match="requirement_evidence_required"):
        CapabilityRequirement(**bad_requirement)



def test_design_operator_view_exposes_understanding_and_inference_diagnostics() -> None:
    design, _, _ = _design(
        [{ "task_id": "t1", "description": "Analyze evidence", "capability": "research.analyze" }]
    )

    view = design.to_operator_view()

    assert view["understanding"]["mission_id"] == "mission-1"
    assert view["understanding"]["inference"] == {
        "provider": "deterministic",
        "model": None,
        "used": False,
    }
    assert view["capability_requirements"][0]["capability"] == "research.analyze"
    assert view["capability_requirements"][0]["task_ids"] == ["t1"]
    assert view["evidence_refs"]
    assert view["execution_authority_granted"] is False
    assert view["execution_started"] is False
