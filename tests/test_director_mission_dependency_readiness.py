"""Canonical dependency-readiness classification for advisory dispatch.

A prerequisite that has failed or been cancelled can never satisfy the
readiness gate on its own, so dispatch must report it as a permanent block
instead of the transient "not completed" reason. This mirrors the legacy
scheduler's ``mission_dependency_unavailable`` classification and lets an
operator distinguish "wait" from "replan or close the dependent task".
"""
import pytest

from services.director.orchestration import (
    AdapterRegistry,
    MissionOrchestrationRuntime,
    MissionTaskNotReady,
)

from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore


async def _spawned_agent_runtime(store: MemoryMissionStore) -> tuple[
    MissionOrchestrationRuntime, FakeNativeAdapter
]:
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter(
        "content_intelligence", "Three evidence-backed findings were collected."
    )
    registry.register(researcher)
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="swarm-researcher-dependent",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Evidence researcher",
        estimated_tokens=500,
        idempotency_key="swarm-agent-spawn-dependent",
        correlation_id="corr-swarm-dependent",
    )
    return runtime, researcher


def _prerequisite(store: MemoryMissionStore, task_id: str, status: str) -> None:
    store.extra_tasks[task_id] = {
        "id": task_id,
        "scope_type": "workspace",
        "workspace_id": store.workspace_id,
        "status": status,
        "payload": {"id": task_id},
    }


async def _run_agent(runtime: MissionOrchestrationRuntime, store: MemoryMissionStore):
    return await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-researcher-dependent",
        objective="Research the admitted mission topic.",
        inputs={"topic": "Malawi SME digital adoption"},
        idempotency_prefix="swarm-agent-run-dependent",
        correlation_id="corr-swarm-dependent",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["executing", "approved", "blocked"])
async def test_transient_prerequisite_reports_not_completed_with_id(status):
    store = MemoryMissionStore()
    runtime, researcher = await _spawned_agent_runtime(store)
    store.task["payload"]["depends_on"] = ["task-prerequisite"]
    _prerequisite(store, "task-prerequisite", status)

    with pytest.raises(MissionTaskNotReady) as excinfo:
        await _run_agent(runtime, store)

    assert str(excinfo.value) == "mission_dependency_not_completed:task-prerequisite"
    assert researcher.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "cancelled", "ineffective", "skipped"])
async def test_unsuccessful_prerequisite_reports_permanent_block_with_id(status):
    store = MemoryMissionStore()
    runtime, researcher = await _spawned_agent_runtime(store)
    store.task["payload"]["depends_on"] = ["task-prerequisite"]
    _prerequisite(store, "task-prerequisite", status)

    with pytest.raises(MissionTaskNotReady) as excinfo:
        await _run_agent(runtime, store)

    assert str(excinfo.value) == "mission_dependency_unsuccessful:task-prerequisite"
    assert researcher.calls == []


@pytest.mark.asyncio
async def test_unsuccessful_prerequisite_reported_before_pending_one():
    store = MemoryMissionStore()
    runtime, researcher = await _spawned_agent_runtime(store)
    store.task["payload"]["depends_on"] = ["task-pending", "task-failed"]
    _prerequisite(store, "task-pending", "executing")
    _prerequisite(store, "task-failed", "failed")

    with pytest.raises(MissionTaskNotReady) as excinfo:
        await _run_agent(runtime, store)

    # A permanently blocked prerequisite is the actionable reason even when a
    # transiently pending prerequisite is also listed.
    assert str(excinfo.value) == "mission_dependency_unsuccessful:task-failed"
    assert researcher.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "verified"])
async def test_satisfied_prerequisite_allows_dispatch(status):
    store = MemoryMissionStore()
    runtime, researcher = await _spawned_agent_runtime(store)
    store.task["payload"]["depends_on"] = ["task-prerequisite"]
    _prerequisite(store, "task-prerequisite", status)

    contribution = await _run_agent(runtime, store)

    assert contribution.status == "completed"
    assert len(researcher.calls) == 1


@pytest.mark.asyncio
async def test_missing_prerequisite_still_fails_closed():
    store = MemoryMissionStore()
    runtime, researcher = await _spawned_agent_runtime(store)
    store.task["payload"]["depends_on"] = ["task-missing"]

    with pytest.raises(MissionTaskNotReady) as excinfo:
        await _run_agent(runtime, store)

    assert str(excinfo.value) == "mission_dependency_missing_or_out_of_scope"
    assert researcher.calls == []


@pytest.mark.asyncio
async def test_unsuccessful_reason_lists_at_most_ten_prerequisites():
    store = MemoryMissionStore()
    runtime, researcher = await _spawned_agent_runtime(store)
    dependency_ids = [f"task-failed-{index}" for index in range(12)]
    store.task["payload"]["depends_on"] = dependency_ids
    for dependency_id in dependency_ids:
        _prerequisite(store, dependency_id, "failed")

    with pytest.raises(MissionTaskNotReady) as excinfo:
        await _run_agent(runtime, store)

    reason = str(excinfo.value)
    assert reason.startswith("mission_dependency_unsuccessful:")
    assert reason.split(":", 1)[1].split(",") == dependency_ids[:10]
    assert researcher.calls == []
