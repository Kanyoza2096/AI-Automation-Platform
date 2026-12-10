"""Canonical task capability must not be contradicted by assignment or spawn.

The admitted task payload records the capability the mission was staged for.
Assignment and advisory spawn both carry their own capability, and execution
later trusts the persisted assignment. Without a cross-check a caller could bind
an engine to a different capability the task was never admitted for, and the
recorded outcome would describe work the mission never authorised.
"""
import pytest

from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.state_machine import MissionTransitionRejected

from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore


DECLARED = "research.analyze"
OTHER = "review.analyze"


def _runtime(store):
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Research summary."))
    registry.register(
        FakeNativeAdapter("meta_engine", "Independent review.", capability=OTHER)
    )
    return MissionOrchestrationRuntime(store=store, adapters=registry)


@pytest.mark.asyncio
async def test_assign_task_rejects_capability_outside_canonical_task():
    store = MemoryMissionStore()
    store.task["payload"]["capability"] = DECLARED
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="task_capability_assignment_mismatch"):
        await runtime.assign_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="meta_engine",
            capability=OTHER,
            idempotency_key="assign-capability-mismatch",
            correlation_id="corr-capability-mismatch",
        )

    assert store.events == []
    assert store.row["version"] == 0
    assert store.row["state_snapshot"]["task_assignments"] == {}


@pytest.mark.asyncio
async def test_assign_task_accepts_declared_capability():
    store = MemoryMissionStore()
    store.task["payload"]["capability"] = DECLARED
    runtime = _runtime(store)

    snapshot = await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability=DECLARED,
        idempotency_key="assign-capability-match",
        correlation_id="corr-capability-match",
    )

    assignment = snapshot.state_snapshot["task_assignments"][store.task_id]
    assert assignment == {
        "engine_id": "content_intelligence",
        "capability": DECLARED,
    }
    assert [event["event_type"] for event in store.events] == ["task.assigned"]


@pytest.mark.asyncio
async def test_spawn_agent_rejects_capability_outside_canonical_task():
    store = MemoryMissionStore()
    store.task["payload"]["capability"] = DECLARED
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="task_capability_assignment_mismatch"):
        await runtime.spawn_agent(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            agent_id="swarm-reviewer-1",
            engine_id="meta_engine",
            capability=OTHER,
            role="Independent reviewer",
            idempotency_key="spawn-capability-mismatch",
            correlation_id="corr-capability-mismatch",
        )

    assert store.events == []
    assert store.row["version"] == 0
    assert store.row["state_snapshot"]["agents"] == {}


@pytest.mark.asyncio
async def test_spawn_agent_accepts_declared_capability():
    store = MemoryMissionStore()
    store.task["payload"]["capability"] = DECLARED
    runtime = _runtime(store)

    snapshot = await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="swarm-researcher-1",
        engine_id="content_intelligence",
        capability=DECLARED,
        role="Evidence researcher",
        idempotency_key="spawn-capability-match",
        correlation_id="corr-capability-match",
    )

    agent = snapshot.state_snapshot["agents"]["swarm-researcher-1"]
    assert agent["capability"] == DECLARED
    assert [event["event_type"] for event in store.events] == ["agent.spawned"]


@pytest.mark.asyncio
async def test_legacy_task_without_declared_capability_stays_assignable():
    """Rows admitted before the capability field existed must not be over-blocked."""
    store = MemoryMissionStore()
    store.task["payload"].pop("capability", None)
    runtime = _runtime(store)

    snapshot = await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="meta_engine",
        capability=OTHER,
        idempotency_key="assign-legacy-row",
        correlation_id="corr-legacy-row",
    )

    assert snapshot.state_snapshot["task_assignments"][store.task_id]["capability"] == OTHER
