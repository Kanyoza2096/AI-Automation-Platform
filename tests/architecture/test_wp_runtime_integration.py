"""Regression tests for WP evidence/resource integration in the runtime."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.director.evidence_verification import (
    EvidenceRegistry,
    build_verification_record,
    evidence_hashes_for_refs,
)
from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.state_machine import MissionTransitionRejected
from services.director.resource_controller import ResourceController
from services.director.resource_governor import ResourceLimits
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore
from tests.verification_support import issue_with_authority_key, trusted_authority


APPROVED_AT = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)


async def _run_approved_task(runtime, store):
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="integration-assign-1",
        correlation_id="integration-corr-1",
    )
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=APPROVED_AT,
        idempotency_key=(
            f"director-task-approval:{store.task_id}:{APPROVED_AT.isoformat()}"
        ),
        correlation_id="integration-corr-1",
    )
    return await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Integration evidence test.",
        inputs={},
        operator_id="operator-1",
        idempotency_prefix="integration-execute-1",
        correlation_id="integration-corr-1",
    )


@pytest.mark.asyncio
async def test_runtime_rejects_unregistered_evidence_refs():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(
        FakeNativeAdapter("content_intelligence", "Evidence summary.")
    )
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        evidence_registry=EvidenceRegistry(),
    )
    authority, _, _ = trusted_authority("independent-reviewer")
    runtime.verification_authority = authority
    runtime.evidence_registry = EvidenceRegistry(verification_authority=authority)
    await _run_approved_task(runtime, store)
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    evidence_refs = tuple(task_result.get("evidence_refs") or ())
    assert evidence_refs
    record = build_verification_record(
        verification_id="integration-verification-1",
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        verifier_id="independent-reviewer",
        producer_id=str(task_result.get("engine_id") or ""),
        method="independent_review",
        independent=True,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        result="PASS",
        reason="independent review",
    )
    record = issue_with_authority_key(authority, record)

    with pytest.raises(
        MissionTransitionRejected, match="verification_evidence_invalid"
    ):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="integration-verification-1",
            actor_id="operator-1",
            idempotency_key="integration-verify-1",
            correlation_id="integration-corr-1",
            verification=record,
        )


@pytest.mark.asyncio
async def test_runtime_denies_execution_when_resource_budget_is_exhausted():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    adapter = FakeNativeAdapter("content_intelligence", "Should not run.")
    registry.register(adapter)
    controller = ResourceController(lease_ttl_seconds=60)
    controller.configure(
        ResourceLimits(
            workspace_id=store.workspace_id,
            max_tokens=10,
            max_provider_calls=1,
            max_cost_usd=1.0,
            max_concurrent_tasks=1,
        )
    )
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        resource_controller=controller,
        resource_cost_estimator=lambda engine_id, capability, tokens: 0.02,
    )

    with pytest.raises(
        MissionTransitionRejected, match="resource_token_budget_exceeded"
    ):
        await _run_approved_task(runtime, store)
    assert adapter.calls == []

@pytest.mark.asyncio
async def test_runtime_requires_cost_estimate_when_resource_controller_is_enabled():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Must not run."))
    controller = ResourceController(lease_ttl_seconds=60)
    controller.configure(
        ResourceLimits(
            workspace_id=store.workspace_id,
            max_tokens=10000,
            max_provider_calls=10,
            max_cost_usd=1.0,
            max_concurrent_tasks=1,
        )
    )
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        resource_controller=controller,
    )

    with pytest.raises(
        MissionTransitionRejected, match="resource_cost_estimate_required"
    ):
        await _run_approved_task(runtime, store)


@pytest.mark.asyncio
async def test_runtime_enforces_workspace_cost_budget_before_engine_invocation():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    adapter = FakeNativeAdapter("content_intelligence", "Must not run.")
    registry.register(adapter)
    controller = ResourceController(lease_ttl_seconds=60)
    controller.configure(
        ResourceLimits(
            workspace_id=store.workspace_id,
            max_tokens=10000,
            max_provider_calls=10,
            max_cost_usd=0.01,
            max_concurrent_tasks=1,
        )
    )
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        resource_controller=controller,
        resource_cost_estimator=lambda engine_id, capability, tokens: 0.02,
    )

    with pytest.raises(
        MissionTransitionRejected, match="resource_cost_budget_exceeded"
    ):
        await _run_approved_task(runtime, store)
    assert adapter.calls == []

@pytest.mark.asyncio
async def test_runtime_validates_persisted_plan_contract_before_engine_invocation():
    from services.director.plan_contract import build_plan_contract_for_mission

    store = MemoryMissionStore()
    registry = AdapterRegistry()
    adapter = FakeNativeAdapter("content_intelligence", "Should not run.")
    registry.register(adapter)
    contract = build_plan_contract_for_mission(
        plan_id="plan-runtime-test",
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        objective="Research a scoped question.",
        summary="An advisory research result.",
        steps=({
            "step_id": "step-1",
            "task_id": store.task_id,
            "capability": "research.analyze",
            "depends_on": (),
        },),
    )
    store.task["payload"].update({
        "plan_contract_required": True,
        "plan_contract": contract.to_dict(),
        "plan_contract_fingerprint": contract.fingerprint(),
    })
    # A modified persisted contract must not be executable under the original
    # fingerprint, even after normal assignment and operator approval.
    store.task["payload"]["plan_contract"]["objective"] = "Tampered objective."
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
    )

    with pytest.raises(
        MissionTransitionRejected,
        match="mission_plan_contract_invalid:plan_contract_fingerprint_mismatch",
    ):
        await _run_approved_task(runtime, store)
    assert adapter.calls == []

