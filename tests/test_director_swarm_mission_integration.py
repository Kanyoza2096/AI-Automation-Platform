"""Phase 2 integration: swarm results flow into the canonical mission task.

The swarm remains advisory. These tests prove that specialist contributions are
indexed on the canonical task for the Director and Mission Control, survive the
canonical execution/verification lifecycle, and never satisfy the canonical
result contract on their own.
"""
from datetime import datetime, timezone

import pytest

from services.director.evidence_verification import (
    EvidenceRegistry,
    build_verification_record,
    evidence_hashes_for_refs,
)
from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore
from tests.verification_support import (
    issue_with_authority_key,
    register_evidence,
    trusted_authority,
)


def _independent_verification(
    store, *, verification_id, verifier_id="independent-reviewer", authority=None
):
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    evidence_refs = tuple(task_result.get("evidence_refs") or ())
    record = build_verification_record(
        verification_id=verification_id,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        verifier_id=verifier_id,
        producer_id=str(task_result.get("engine_id") or ""),
        method="independent_review",
        independent=True,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        result="PASS",
        reason="independent review of task evidence",
    )
    if authority is not None:
        record = issue_with_authority_key(authority, record)
    return record


async def _spawn_and_execute(store, runtime, *, agent_id="swarm-researcher-1"):
    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id=agent_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Evidence researcher",
        estimated_tokens=500,
        idempotency_key=f"phase2-spawn-{agent_id}",
        correlation_id="phase2-corr-1",
    )
    return await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id=agent_id,
        objective="Research the admitted mission topic.",
        inputs={"topic": "Malawi SME digital adoption"},
        idempotency_prefix=f"phase2-run-{agent_id}",
        correlation_id="phase2-corr-1",
    )


@pytest.mark.asyncio
async def test_swarm_contribution_is_indexed_on_the_canonical_task():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(
        FakeNativeAdapter("content_intelligence", "Three evidence-backed findings.")
    )
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    contribution = await _spawn_and_execute(store, runtime)

    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    assert task_result["agent_contributions"] == [
        {
            "agent_id": "swarm-researcher-1",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "status": "completed",
            "summary": "Three evidence-backed findings.",
            "evidence_refs": ["source:content_intelligence"],
            "execution_provenance": "advisory_adapter_invocation",
            "adapter_invoked": True,
            "execution_attempt_id": "phase2-run-swarm-researcher-1",
            "recorded_at": task_result["agent_contributions"][0]["recorded_at"],
            "authority": "none",
            "side_effect_class": "advisory_only",
        }
    ]
    # Advisory evidence is not a canonical execution result.
    assert "summary" not in task_result
    assert "engine_id" not in task_result
    assert contribution.authority == "none"
    assert store.task["status"] == "approval_required"


@pytest.mark.asyncio
async def test_sequential_swarm_waves_can_record_more_than_three_contributions():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(
        FakeNativeAdapter("content_intelligence", "Sequential advisory evidence.")
    )
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    for index in range(4):
        await _spawn_and_execute(
            store,
            runtime,
            agent_id=f"swarm-researcher-{index + 1}",
        )

    contributions = store.row["state_snapshot"]["task_results"][store.task_id][
        "agent_contributions"
    ]
    assert len(contributions) == 4
    assert [item["agent_id"] for item in contributions] == [
        "swarm-researcher-1",
        "swarm-researcher-2",
        "swarm-researcher-3",
        "swarm-researcher-4",
    ]
    assert all(item["authority"] == "none" for item in contributions)
    assert all(item["side_effect_class"] == "advisory_only" for item in contributions)
    assert store.task["status"] == "approval_required"


@pytest.mark.asyncio
async def test_swarm_contribution_survives_canonical_completion_and_verification():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(
        FakeNativeAdapter("content_intelligence", "Swarm evidence summary.")
    )
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
    )

    await _spawn_and_execute(store, runtime)

    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="phase2-assign-1",
        correlation_id="phase2-corr-1",
    )
    approved_at = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="phase2-corr-1",
    )
    await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Execute the canonical task.",
        inputs={},
        operator_id="operator-1",
        idempotency_prefix="phase2-execute-1",
        correlation_id="phase2-corr-1",
    )
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    evidence_refs = tuple(task_result.get("evidence_refs") or ())
    authority, _, _ = trusted_authority("independent-reviewer")
    runtime.verification_authority = authority
    evidence_registry = EvidenceRegistry(verification_authority=authority)
    register_evidence(
        evidence_registry,
        evidence_refs,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
    )
    runtime.evidence_registry = evidence_registry
    verification_record = _independent_verification(
        store,
        verification_id="phase2-verification-record-1",
        authority=authority,
    )
    evidence_registry.add_verification(verification_record)
    await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="phase2-verification-1",
        actor_id="operator-phase2",
        idempotency_key="phase2-verify-1",
        correlation_id="phase2-corr-1",
        verification=verification_record,
    )

    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    assert task_result["summary"] == "Swarm evidence summary."
    assert task_result["engine_id"] == "content_intelligence"
    assert task_result["agent_contributions"][0]["summary"] == "Swarm evidence summary."
    assert task_result["agent_contributions"][0]["authority"] == "none"
    assert store.task["status"] == "verified"
