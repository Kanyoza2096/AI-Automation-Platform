from types import SimpleNamespace

from fastapi.testclient import TestClient


class FakeMissionStore:
    async def list_workspace_missions(self, *, workspace_id, limit, offset):
        assert workspace_id == "workspace-1"
        return {
            "missions": [
                {
                    "mission_id": "mission-1",
                    "workspace_id": workspace_id,
                    "status": "executing",
                    "phase": "execution",
                    "version": 4,
                    "updated_at": "2026-12-15T07:30:00+00:00",
                },
                {
                    "mission_id": "mission-2",
                    "workspace_id": workspace_id,
                    "status": "completed",
                    "phase": "completed",
                    "version": 8,
                    "updated_at": "2026-12-15T07:00:00+00:00",
                },
            ],
            "limit": limit,
            "offset": offset,
            "has_more": False,
            "next_offset": None,
        }

    async def list_adaptive_learning_state(self, *, workspace_id):
        assert workspace_id == "workspace-1"
        return (
            {"workspace_id": workspace_id, "learning_key": "capability_success:research", "value": 0.8},
        )

    async def list_ooda_learning_signals(self, *, workspace_id, limit=500):
        assert workspace_id == "workspace-1"
        return (
            {"workspace_id": workspace_id, "signal_id": "signal-1", "cycle_id": "cycle-1"},
        )


class FakeRuntime:
    def __init__(self):
        self.store = FakeMissionStore()
        self.resource_controller = SimpleNamespace(durable=True, _ttl=__import__("datetime").timedelta(minutes=5))


def _build_app(monkeypatch, *, runtime=None):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    from services.director import Director, create_app

    monkeypatch.setattr(
        Director,
        "status",
        lambda self: {"status": "running", "read_only": True},
        raising=False,
    )
    monkeypatch.setattr(
        Director,
        "capability_catalog",
        lambda self: {
            "research.analyze": {
                "sector": "intelligence",
                "ready": True,
                "runtime_binding_confirmed": True,
                "issues": [],
            },
            "content.publish": {
                "sector": "content",
                "ready": False,
                "runtime_binding_confirmed": False,
                "issues": ["action_kernel_binding_missing"],
            },
        },
        raising=False,
    )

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

    if runtime is not None:
        app.state.director_mission_runtime = runtime
    return app


def test_command_center_truth_is_workspace_scoped_and_source_backed(monkeypatch):
    app = _build_app(monkeypatch, runtime=FakeRuntime())
    response = TestClient(app).get(
        "/command-center/truth",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["workspace_id"] == "workspace-1"
    assert payload["read_only"] is True
    assert payload["can_execute"] is False
    sections = {item["section"]: item for item in payload["sections"]}

    assert sections["director"]["state"] == "AVAILABLE"
    assert sections["director"]["source"] == "Director.status"
    assert sections["capabilities"]["payload"]["total"] == 2
    assert sections["capabilities"]["payload"]["ready"] == 1
    assert sections["capabilities"]["payload"]["runtime_bound"] == 1
    assert sections["missions"]["payload"]["count"] == 2
    assert sections["missions"]["payload"]["by_status"] == {
        "executing": 1,
        "completed": 1,
    }
    assert sections["learning"]["payload"]["adaptive_state_count"] == 1
    assert sections["learning"]["payload"]["ooda_signal_count"] == 1
    assert sections["resources"]["payload"]["durable"] is True
    assert sections["organisational_intelligence"]["state"] == "UNAVAILABLE"
    assert all(item["workspace_id"] == "workspace-1" for item in payload["sections"])
    assert all(item["execution_authority_granted"] is False for item in payload["sections"])


def test_command_center_truth_reports_runtime_unavailable_instead_of_inventing_missions(monkeypatch):
    app = _build_app(monkeypatch)
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "false")
    response = TestClient(app).get(
        "/command-center/truth",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    sections = {item["section"]: item for item in payload["sections"]}
    assert sections["missions"]["state"] == "UNAVAILABLE"
    assert sections["missions"]["payload"] is None
    assert sections["learning"]["state"] == "UNAVAILABLE"
    assert sections["resources"]["state"] == "UNAVAILABLE"
    assert payload["can_execute"] is False
