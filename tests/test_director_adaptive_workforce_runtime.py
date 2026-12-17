"""Runtime-bound adaptive workforce: design, preview, spawn and completion."""
from __future__ import annotations

import pytest

from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.state_machine import MissionStateMachine
from services.director.workforce import (
    WorkforceAdmissionDenied,
    WorkforceLimits,
    WorkforceRuntimeService,
)
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore
from tests.workforce_support import workspace_manifest


class WorkspaceFakeAdapter(FakeNativeAdapter):
    scope_type = "workspace"


SECOND_TASK_ID = "task-runtime-second"


def _store(*, policy_pairs: list[dict] | None = None, budget: dict | None = None) -> MemoryMissionStore:
    store = MemoryMissionStore()
    store.row["task_ids"] = [store.task_id, SECOND_TASK_ID]
    store.row["state_snapshot"] = MissionStateMachine.initial_state(
        [store.task_id, SECOND_TASK_ID]
    )
    store.task["payload"]["description"] = "Research the campaign"
    store.task["payload"]["capability"] = "research.analyze"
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
            "description": "Draft the campaign brief",
            "capability": "content.draft_text",
        },
    }
    if policy_pairs is not None:
        store.workspace_admission_policy["allowed_specialists"] = policy_pairs
    if budget is not None:
        store.row["state_snapshot"]["budget"].update(budget)
    return store


def _runtime(store: MemoryMissionStore) -> MissionOrchestrationRuntime:
    registry = AdapterRegistry()
    research = WorkspaceFakeAdapter("content_intelligence", "Research completed with evidence.")
    drafting = WorkspaceFakeAdapter(
        "content_drafting",
        "Draft completed with evidence.",
        capability="content.draft_text",
    )
    registry.register(
        research,
        manifest=workspace_manifest(research.engine_id, tuple(sorted(research.capabilities))),
    )
    registry.register(
        drafting,
        manifest=workspace_manifest(drafting.engine_id, tuple(sorted(drafting.capabilities))),
    )
    return MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
    )


@pytest.mark.asyncio
async def test_design_preview_and_spawn_delegate_to_existing_runtime() -> None:
    store = _store()
    runtime = _runtime(store)
    service = WorkforceRuntimeService(runtime)

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
    )
    assert design.design.status == "READY"
    assert design.validation.allowed is True
    assert design.design.execution_requested is False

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
    assert store.row["state_snapshot"]["agents"] == {}

    spawned = await service.spawn(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
        idempotency_prefix="wf-runtime-1",
        correlation_id="corr-wf-runtime-1",
    )
    assert len(spawned.spawned_agent_ids) == 2
    assert set(store.row["state_snapshot"]["agents"]) == set(spawned.spawned_agent_ids)
    assert spawned.to_operator_view()["spawn"]["execution_started"] is False
    assert spawned.to_operator_view()["authority"] == "advisory_only"
    assert spawned.to_operator_view()["execution_authority_granted"] is False
    assert all(
        event["event_type"] == "agent.spawned"
        for event in store.events
    )


@pytest.mark.asyncio
async def test_missing_workspace_policy_is_denied_not_implicitly_granted() -> None:
    store = _store()

    async def no_policy_record(workspace_id):
        return None

    store.get_workspace_admission_policy_record = no_policy_record
    runtime = _runtime(store)
    service = WorkforceRuntimeService(runtime)

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
    )

    assert design.design.status == "BLOCKED"
    assert design.design.roles == ()
    assert design.validation.allowed is False
    assert "workspace_policy_disabled" in design.validation.reason_codes


@pytest.mark.asyncio
async def test_completion_is_evidence_backed_after_real_agent_execution() -> None:
    store = _store()
    runtime = _runtime(store)
    service = WorkforceRuntimeService(runtime)
    spawned = await service.spawn(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
        idempotency_prefix="wf-runtime-2",
        correlation_id="corr-wf-runtime-2",
    )

    before = await service.assess_completion(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
    )
    assert before.assessment.status == "NEEDS_EVIDENCE"

    for index, agent_id in enumerate(spawned.spawned_agent_ids):
        await runtime.execute_agent(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            agent_id=agent_id,
            objective="Produce bounded evidence",
            inputs={},
            idempotency_prefix=f"wf-exec-{index}",
            correlation_id=f"corr-wf-exec-{index}",
            director_id="operator-1",
        )

    after = await service.assess_completion(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
    )
    assert after.assessment.status == "COMPLETE"
    assert after.assessment.reason_codes == ("all_required_capabilities_evidence_backed",)
    assert after.assessment.evidence_refs
    assert after.assessment.authority_granted is False
    assert after.to_operator_view()["completion"]["execution_authority_granted"] is False


@pytest.mark.asyncio
async def test_workforce_limits_are_projected_into_bounded_runtime_waves() -> None:
    store = _store()
    runtime = _runtime(store)
    service = WorkforceRuntimeService(runtime)
    limits = WorkforceLimits(
        max_roles=2,
        max_parallel_roles=1,
        max_roles_per_task=1,
        max_total_estimated_tokens=3000,
    )

    preview = await service.preview(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
        limits=limits,
    )
    assert preview.plan is not None
    assert len(preview.plan.selected) == 1
    assert len(preview.plan.deferred) == 1
    assert preview.plan.max_parallel_agents == 1
    assert store.events == []


@pytest.mark.asyncio
async def test_policy_denied_capability_never_reaches_runtime_spawn() -> None:
    store = _store(
        policy_pairs=[{"engine_id": "content_intelligence", "capability": "research.analyze"}]
    )
    runtime = _runtime(store)
    service = WorkforceRuntimeService(runtime)

    design = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
    )
    assert design.design.status == "BLOCKED"
    assert design.validation.allowed is False
    assert any(
        gap.kind == "capability_policy_denied" for gap in design.design.gaps
    )

    with pytest.raises(WorkforceAdmissionDenied):
        await service.spawn(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            objective="Research and draft the campaign",
            actor_id="operator-1",
            identity_verified=True,
            idempotency_prefix="wf-runtime-3",
            correlation_id="corr-wf-runtime-3",
        )
    assert store.events == []


@pytest.mark.asyncio
async def test_budget_exhaustion_and_unverified_identity_deny_spawn() -> None:
    store = _store(budget={"exhausted": True, "exhaustion_reason": "test"})
    runtime = _runtime(store)
    service = WorkforceRuntimeService(runtime)

    budget_denied = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
    )
    assert budget_denied.validation.allowed is False
    assert "mission_budget_exhausted" in budget_denied.validation.reason_codes

    identity_denied = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=False,
    )
    assert identity_denied.validation.allowed is False
    assert "actor_identity_unverified" in identity_denied.validation.reason_codes
    assert store.events == []


@pytest.mark.asyncio
async def test_replan_after_partial_execution_adds_a_bounded_followup_role() -> None:
    store = _store()
    runtime = _runtime(store)
    service = WorkforceRuntimeService(runtime)
    spawned = await service.spawn(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
        idempotency_prefix="wf-runtime-4",
        correlation_id="corr-wf-runtime-4",
    )
    await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id=spawned.spawned_agent_ids[0],
        objective="Produce bounded evidence",
        inputs={},
        idempotency_prefix="wf-exec-partial",
        correlation_id="corr-wf-exec-partial",
        director_id="operator-1",
    )

    replanned = await service.replan(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Research and draft the campaign",
        actor_id="operator-1",
        identity_verified=True,
        evidence_refs=("source:content_intelligence",),
    )
    assert replanned.decision.allowed is True
    assert replanned.decision.status == "REPLANNED"
    assert [role.primary_capability for role in replanned.decision.added_roles] == [
        "content.draft_text"
    ]
    assert replanned.decision.next_design.replans_used == 1
    assert replanned.to_operator_view()["replan"]["execution_started"] is False
