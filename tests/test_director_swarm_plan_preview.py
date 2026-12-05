"""Admission-time swarm planning preview without spawning agents."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.swarm_planning import SwarmCandidate
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore


def _candidate(task_id: str, agent_id: str = "agent-1") -> SwarmCandidate:
    return SwarmCandidate(
        agent_id=agent_id,
        task_id=task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Evidence researcher",
        priority=10,
        estimated_tokens=500,
    )


def _runtime(store: MemoryMissionStore) -> MissionOrchestrationRuntime:
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Preview evidence."))
    return MissionOrchestrationRuntime(store=store, adapters=registry)


def _build_app(monkeypatch, runtime: MissionOrchestrationRuntime):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id=runtime.store.workspace_id,
            principal_id="trusted-user-123",
            role="owner",
            species_privileges=False,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    app.state.director_mission_runtime = runtime
    return app


@pytest.mark.asyncio
async def test_preview_swarm_plans_without_mutating_state():
    store = MemoryMissionStore()
    runtime = _runtime(store)

    plan, snapshot = await runtime.preview_swarm(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_ids=[store.task_id],
        candidates=[_candidate(store.task_id)],
        complexity_score=0.6,
    )

    assert [item.agent_id for item in plan.selected] == ["agent-1"]
    assert list(plan.deferred) == []
    assert snapshot.version == 0
    assert snapshot.state_snapshot["agents"] == {}
    assert store.events == []


def test_swarm_plan_endpoint_previews_without_spawning(monkeypatch):
    store = MemoryMissionStore()
    runtime = _runtime(store)
    app = _build_app(monkeypatch, runtime)

    response = TestClient(app).post(
        f"/missions/{store.mission_id}/orchestration/swarm/plan",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "complexity_score": 0.6,
            "task_ids": [store.task_id],
            "candidates": [
                {
                    "agent_id": "agent-1",
                    "task_id": store.task_id,
                    "engine_id": "content_intelligence",
                    "capability": "research.analyze",
                    "role": "Evidence researcher",
                    "priority": 10,
                    "estimated_tokens": 500,
                }
            ],
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["selected_agents"] == ["agent-1"]
    assert payload["spawned_agents"] == []
    assert payload["state_changed"] is False
    assert payload["execution_started"] is False
    assert store.events == []
