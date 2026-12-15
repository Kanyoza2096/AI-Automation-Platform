"""WP-03 spawn/execution boundary parity and no-event-on-denial proofs."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.director.orchestration import AdapterRegistry, MissionTaskContext
from services.director.orchestration.runtime import (
    MissionOrchestrationRuntime,
    MissionRuntimeNotFound,
)
from services.director.orchestration.workspace_authorization import (
    WorkspaceAuthorizationDenied,
    WorkspaceAuthorizationGate,
)
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore


class _StorePolicyProvider:
    def __init__(self, store):
        self.store = store

    async def get_workspace_admission_policy_record(self, workspace_id):
        return await self.store.get_workspace_admission_policy_record(workspace_id)


def _runtime(store, *, audit=None):
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Authorized advisory result."))
    return MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        authorization_audit=audit,
    )


def _deny_engine(store, engine_id):
    store.workspace_admission_policy["allowed_specialists"] = [
        pair
        for pair in store.workspace_admission_policy["allowed_specialists"]
        if pair["engine_id"] != engine_id
    ]


async def _spawn(runtime, store, *, agent_id="agent-1"):
    return await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id=agent_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        role="researcher",
        idempotency_key=f"spawn-{agent_id}",
        correlation_id="corr-1",
    )


async def _approve(runtime, store):
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-1",
        correlation_id="corr-1",
    )
    approved_at = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-1",
    )


@pytest.mark.asyncio
async def test_allowed_spawn_writes_exactly_one_agent_event():
    store = MemoryMissionStore()
    runtime = _runtime(store)

    await _spawn(runtime, store)

    assert [event["event_type"] for event in store.events] == ["agent.spawned"]


@pytest.mark.asyncio
async def test_denied_spawn_writes_no_agent_event():
    store = MemoryMissionStore()
    _deny_engine(store, "content_intelligence")
    runtime = _runtime(store)

    with pytest.raises(WorkspaceAuthorizationDenied) as exc:
        await _spawn(runtime, store)

    assert exc.value.reason == "specialist_not_authorized"
    assert store.events == []


@pytest.mark.asyncio
async def test_denied_spawn_swarm_writes_no_agent_events():
    store = MemoryMissionStore()
    _deny_engine(store, "content_intelligence")
    runtime = _runtime(store)
    from services.director.orchestration.swarm_planning import SwarmCandidate

    with pytest.raises(WorkspaceAuthorizationDenied):
        await runtime.spawn_swarm(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_ids=[store.task_id],
            candidates=[
                SwarmCandidate(
                    agent_id="agent-1",
                    task_id=store.task_id,
                    engine_id="content_intelligence",
                    capability="research.analyze",
                    role="researcher",
                )
            ],
            complexity_score=0.5,
            idempotency_prefix="wave-1",
            correlation_id="corr-1",
        )

    assert store.events == []


@pytest.mark.asyncio
async def test_denied_assign_writes_no_task_event():
    store = MemoryMissionStore()
    _deny_engine(store, "content_intelligence")
    runtime = _runtime(store)

    with pytest.raises(WorkspaceAuthorizationDenied) as exc:
        await runtime.assign_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            capability="research.analyze",
            idempotency_key="assign-1",
            correlation_id="corr-1",
        )

    assert exc.value.reason == "specialist_not_authorized"
    assert store.events == []


@pytest.mark.asyncio
async def test_denied_execute_agent_writes_no_execution_event_and_does_not_invoke():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _spawn(runtime, store)
    _deny_engine(store, "content_intelligence")

    with pytest.raises(WorkspaceAuthorizationDenied):
        await runtime.execute_agent(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            agent_id="agent-1",
            objective="Research the topic.",
            inputs={},
            idempotency_prefix="run-1",
            correlation_id="corr-1",
        )

    assert [event["event_type"] for event in store.events] == ["agent.spawned"]
    assert store.row["state_snapshot"]["agents"]["agent-1"]["status"] == "spawned"
    adapter = runtime.adapters.get("content_intelligence")
    assert adapter.calls == []


@pytest.mark.asyncio
async def test_denied_execute_approved_task_writes_no_task_started_event():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _approve(runtime, store)
    _deny_engine(store, "content_intelligence")

    with pytest.raises(WorkspaceAuthorizationDenied):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            objective="Execute the approved task.",
            inputs={},
            operator_id="operator-1",
            idempotency_prefix="execute-1",
            correlation_id="corr-1",
        )

    assert not any(event["event_type"] == "task.started" for event in store.events)
    adapter = runtime.adapters.get("content_intelligence")
    assert adapter.calls == []


@pytest.mark.asyncio
async def test_allowed_execute_approved_task_invokes_once():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _approve(runtime, store)

    contribution = await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Execute the approved task.",
        inputs={},
        operator_id="operator-1",
        idempotency_prefix="execute-1",
        correlation_id="corr-1",
    )

    assert contribution.status == "completed"
    assert runtime.adapters.get("content_intelligence").calls
    assert any(event["event_type"] == "task.started" for event in store.events)


@pytest.mark.asyncio
async def test_spawn_and_execution_emit_the_same_policy_decision():
    decisions = []
    store = MemoryMissionStore()
    runtime = _runtime(store, audit=decisions.append)
    await _spawn(runtime, store)
    await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="agent-1",
        objective="Research the topic.",
        inputs={},
        idempotency_prefix="run-1",
        correlation_id="corr-1",
    )

    assert decisions[0].boundary == "spawn"
    assert decisions[0].allowed is True
    assert all(item.allowed for item in decisions)
    execution_decisions = [item for item in decisions if item.boundary == "execute"]
    assert execution_decisions
    assert all(
        item.reason == "workspace_policy_authorized" for item in execution_decisions
    )
    assert decisions[0].reason == "workspace_policy_authorized"
    assert decisions[0].policy_revision == execution_decisions[0].policy_revision == 1


@pytest.mark.asyncio
async def test_registry_final_boundary_denies_direct_invoke_before_adapter():
    store = MemoryMissionStore()
    adapter = FakeNativeAdapter("content_intelligence", "Should not run.")
    registry = AdapterRegistry()
    registry.register(adapter)
    gate = WorkspaceAuthorizationGate(
        policy_provider=_StorePolicyProvider(store),
        adapters=registry,
    )
    registry.set_workspace_authorization(gate.require_context)
    _deny_engine(store, "content_intelligence")
    context = MissionTaskContext(
        task_id=store.task_id,
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        capability="research.analyze",
        objective="Direct invoke.",
        correlation_id="corr-1",
    )

    with pytest.raises(WorkspaceAuthorizationDenied) as exc:
        await registry.invoke("content_intelligence", context)

    assert exc.value.reason == "specialist_not_authorized"
    assert adapter.calls == []


@pytest.mark.asyncio
async def test_cross_workspace_spawn_is_denied_before_any_event():
    store = MemoryMissionStore()
    runtime = _runtime(store)

    with pytest.raises(MissionRuntimeNotFound):
        await runtime.spawn_agent(
            mission_id=store.mission_id,
            workspace_id="other-workspace",
            task_id=store.task_id,
            agent_id="agent-1",
            engine_id="content_intelligence",
            capability="research.analyze",
            role="researcher",
            idempotency_key="spawn-1",
            correlation_id="corr-1",
        )

    assert store.events == []
