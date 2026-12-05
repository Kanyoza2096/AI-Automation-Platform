"""Read-only task evidence review for canonical and advisory swarm results."""
from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director.orchestration.runtime import MissionRuntimeNotFound


class FakeMissionRuntime:
    class Store:
        def __init__(self, runtime):
            self.runtime = runtime

        async def get_workspace_task(self, **kwargs):
            assert kwargs == {
                "task_id": "task-1",
                "workspace_id": "workspace-1",
                "mission_id": "mission-1",
            }
            return self.runtime.task_row

    def __init__(self):
        self.snapshot = SimpleNamespace(
            mission_id="mission-1",
            scope_type="workspace",
            workspace_id="workspace-1",
            version=9,
            status="running",
            phase="collaboration",
            task_ids=("task-1",),
            state_snapshot={
                "task_results": {
                    "task-1": {
                        "engine_id": "research",
                        "capability": "research.analyze",
                        "summary": "Canonical result.",
                        "evidence_refs": ["evidence-1"],
                        "agent_contributions": [
                            {
                                "agent_id": "agent-1",
                                "engine_id": "research",
                                "capability": "research.analyze",
                                "status": "completed",
                                "summary": "Advisory evidence.",
                                "evidence_refs": ["source:research"],
                                "authority": "none",
                                "side_effect_class": "advisory_only",
                            }
                        ],
                    }
                }
            },
        )
        self.task_row = {
            "id": "task-1",
            "status": "approval_required",
            "payload": {"id": "task-1", "capability": "research.analyze"},
        }
        self.snapshot_error = None
        self._store = FakeMissionRuntime.Store(self)

    @property
    def store(self):
        return self._store

    async def load_snapshot(self, **kwargs):
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return self.snapshot


def _build_app(monkeypatch):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="workspace-1",
            principal_id="trusted-user-123",
            role="owner",
            species_privileges=False,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    runtime = FakeMissionRuntime()
    app.state.director_mission_runtime = runtime
    return app, runtime


def test_task_evidence_returns_canonical_and_advisory_results(monkeypatch):
    app, _ = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/tasks/task-1/evidence",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mission_version"] == 9
    assert payload["task_status"] == "approval_required"
    assert payload["task_capability"] == "research.analyze"
    assert payload["task_result"]["summary"] == "Canonical result."
    assert payload["task_result"]["evidence_refs"] == ["evidence-1"]
    assert payload["agent_contributions"][0]["agent_id"] == "agent-1"
    assert payload["agent_contributions"][0]["summary"] == "Advisory evidence."
    assert payload["agent_contributions"][0]["authority"] == "none"
    assert payload["read_only"] is True
    assert payload["execution_authority_granted"] is False


def test_task_evidence_hides_tasks_outside_the_mission(monkeypatch):
    app, _ = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/tasks/task-2/evidence",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 404


def test_task_evidence_maps_missing_mission_to_404(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    runtime.snapshot_error = MissionRuntimeNotFound("workspace_mission_not_found")
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/tasks/task-1/evidence",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 404
