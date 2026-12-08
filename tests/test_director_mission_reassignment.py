"""Operator-reachable reassignment of an unstarted canonical mission task."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.director.orchestration import (
    AdapterRegistry,
    MissionOrchestrationRuntime,
    MissionRuntimeNotFound,
    MissionTaskNotReady,
)
from services.director.orchestration.state_machine import MissionTransitionRejected
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore


WORKSPACE = "workspace-runtime-test"
MISSION = "mission-runtime-test"
TASK = "task-runtime-test"


def _runtime(store):
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Research completed."))
    registry.register(
        FakeNativeAdapter("meta_engine", "Review completed.", capability="review.analyze")
    )
    return MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
    )


async def _assigned_store():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await runtime.assign_task(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        task_id=TASK,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-reassign-001",
        correlation_id="corr-reassign-001",
    )
    return store, runtime


@pytest.mark.asyncio
async def test_reassign_task_moves_unstarted_task_to_new_owner():
    store, runtime = await _assigned_store()

    snapshot = await runtime.reassign_task(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        task_id=TASK,
        engine_id="meta_engine",
        capability="review.analyze",
        idempotency_key="reassign-task-001",
        correlation_id="corr-reassign-002",
        reason="Primary engine is unavailable",
        director_id="trusted-operator",
    )

    event = store.events[-1]
    assert event["event_type"] == "task.reassigned"
    assert event["actor_type"] == "director"
    assert event["actor_id"] == "trusted-operator"
    assert event["payload"]["previous_engine_id"] == "content_intelligence"
    assert event["payload"]["previous_capability"] == "research.analyze"
    assert event["payload"]["reason"] == "Primary engine is unavailable"

    assignment = snapshot.state_snapshot["task_assignments"][TASK]
    assert assignment == {
        "engine_id": "meta_engine",
        "capability": "review.analyze",
        "attempt": 1,
    }
    assert snapshot.state_snapshot["task_status"][TASK] == "approval_required"
    assert store.task["status"] == "approval_required"


@pytest.mark.asyncio
async def test_reassign_task_invalidates_prior_approval():
    store, runtime = await _assigned_store()
    await runtime.approve_task(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        task_id=TASK,
        operator_id="operator-1",
        approved_at=datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc),
        idempotency_key="approve-reassign-001",
        correlation_id="corr-reassign-003",
    )
    assert store.task["status"] == "approved"

    snapshot = await runtime.reassign_task(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        task_id=TASK,
        engine_id="meta_engine",
        capability="review.analyze",
        idempotency_key="reassign-task-002",
        correlation_id="corr-reassign-004",
    )

    assert store.task["status"] == "approval_required"
    assert store.task["payload"]["status"] == "approval_required"
    assert snapshot.state_snapshot["task_status"][TASK] == "approval_required"


@pytest.mark.asyncio
async def test_reassign_task_rejects_unregistered_engine_and_capability():
    store, runtime = await _assigned_store()

    with pytest.raises(KeyError, match="native_engine_adapter_unavailable"):
        await runtime.reassign_task(
            mission_id=MISSION,
            workspace_id=WORKSPACE,
            task_id=TASK,
            engine_id="unknown_engine",
            capability="research.analyze",
            idempotency_key="reassign-unknown-engine",
            correlation_id="corr-reassign-005",
        )

    with pytest.raises(MissionTransitionRejected, match="engine_capability_not_registered"):
        await runtime.reassign_task(
            mission_id=MISSION,
            workspace_id=WORKSPACE,
            task_id=TASK,
            engine_id="meta_engine",
            capability="research.analyze",
            idempotency_key="reassign-unknown-capability",
            correlation_id="corr-reassign-006",
        )

    with pytest.raises(MissionRuntimeNotFound, match="workspace_mission_not_found"):
        await runtime.reassign_task(
            mission_id=MISSION,
            workspace_id="another-workspace",
            task_id=TASK,
            engine_id="meta_engine",
            capability="review.analyze",
            idempotency_key="reassign-cross-tenant",
            correlation_id="corr-reassign-007",
        )


@pytest.mark.asyncio
async def test_reassign_task_requires_a_prior_assignment():
    store = MemoryMissionStore()
    runtime = _runtime(store)

    with pytest.raises(MissionTaskNotReady, match="canonical_task_not_assigned"):
        await runtime.reassign_task(
            mission_id=MISSION,
            workspace_id=WORKSPACE,
            task_id=TASK,
            engine_id="meta_engine",
            capability="review.analyze",
            idempotency_key="reassign-never-assigned",
            correlation_id="corr-reassign-008",
        )

    assert store.events == []


@pytest.mark.asyncio
async def test_reassign_task_refuses_task_that_may_have_executed():
    store, runtime = await _assigned_store()
    store.task["status"] = "executing"
    store.task["payload"]["status"] = "executing"

    with pytest.raises(MissionTaskNotReady, match="canonical_task_not_reassignable"):
        await runtime.reassign_task(
            mission_id=MISSION,
            workspace_id=WORKSPACE,
            task_id=TASK,
            engine_id="meta_engine",
            capability="review.analyze",
            idempotency_key="reassign-executing",
            correlation_id="corr-reassign-009",
        )


@pytest.mark.asyncio
async def test_reassign_to_the_same_owner_is_a_no_op():
    store, runtime = await _assigned_store()
    events_before = len(store.events)
    version_before = store.row["version"]

    snapshot = await runtime.reassign_task(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        task_id=TASK,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="reassign-same-owner",
        correlation_id="corr-reassign-010",
    )

    assert len(store.events) == events_before
    assert store.row["version"] == version_before
    assert snapshot.version == version_before


def test_native_mission_reassignment_endpoint_awaits_workspace_binding(monkeypatch):
    from services.director import Director, create_app

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    director.tasks["task-a"] = SimpleNamespace(
        id="task-a", workspace_id="ws-a", mission_id="mission-a",
    )

    class FakeRuntime:
        class Store:
            async def get_workspace_task(self, **kwargs):
                assert kwargs == {
                    "task_id": "task-a",
                    "workspace_id": "ws-a",
                    "mission_id": "mission-a",
                }
                return {"payload": {"task_id": "task-a", "description": "mission task"}}

        store = Store()

        async def load_snapshot(self, **kwargs):
            assert kwargs == {"mission_id": "mission-a", "workspace_id": "ws-a"}
            return SimpleNamespace(
                version=3,
                state_snapshot={
                    "task_assignments": {
                        "task-a": {
                            "engine_id": "content_intelligence",
                            "capability": "research.analyze",
                        }
                    }
                },
            )

        async def reassign_task(self, **kwargs):
            assert kwargs["workspace_id"] == "ws-a"
            assert kwargs["task_id"] == "task-a"
            assert kwargs["engine_id"] == "meta_engine"
            assert kwargs["capability"] == "review.analyze"
            assert kwargs["director_id"] == "trusted-operator"
            assert kwargs["reason"] == "primary engine unavailable"
            return SimpleNamespace(version=8)

    app.state.director_mission_runtime = FakeRuntime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/reassign",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "engine_id": "meta_engine",
            "capability": "review.analyze",
            "idempotency_key": "reassign-api-test-001",
            "correlation_id": "correlation-api-test-002",
            "reason": "primary engine unavailable",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mission_version"] == 8
    assert body["status"] == "approval_required"
    assert body["previous_engine_id"] == "content_intelligence"
    assert body["engine_id"] == "meta_engine"
