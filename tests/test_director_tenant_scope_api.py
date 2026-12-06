from types import SimpleNamespace

from fastapi.testclient import TestClient


class FakeMissionRuntime:
    def __init__(self):
        self.snapshot = SimpleNamespace(
            mission_id="mission-1",
            scope_type="workspace",
            workspace_id="workspace-1",
            version=7,
            status="running",
            phase="collaboration",
            task_ids=("t1",),
            state_snapshot={},
        )
        self.events = [
            {
                "event_id": "e1",
                "mission_id": "mission-1",
                "scope_type": "workspace",
                "workspace_id": "workspace-1",
                "task_id": "t1",
                "actor_id": "director",
            }
        ]
        self.snapshot_error = None
        self.calls = []

    async def load_snapshot(self, **kwargs):
        self.calls.append(("load_snapshot", kwargs))
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return self.snapshot

    async def timeline(self, **kwargs):
        self.calls.append(("timeline", kwargs))
        return self.events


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


def test_scope_audit_returns_clean(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/scope-audit",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["classification"] == "clean"
    assert payload["checked_event_count"] == 1
    assert payload["violations"] == []
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False


def test_scope_audit_surfaces_cross_workspace_violation(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    runtime.events[0]["workspace_id"] = "workspace-2"
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/scope-audit",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["classification"] == "violated"
    assert payload["violations"][0]["reason"] == "workspace_scope_mismatch"


def test_scope_audit_rejects_cross_workspace_snapshot(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    runtime.snapshot.workspace_id = "workspace-2"
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/scope-audit",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "mission_workspace_scope_mismatch"
    assert not any(name == "timeline" for name, _ in runtime.calls)


def test_scope_audit_rejects_invalid_limit(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/scope-audit?limit=0",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 422
    assert runtime.calls == []


def test_scope_audit_returns_503_when_snapshot_unavailable(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    runtime.snapshot_error = RuntimeError("store unavailable")
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/scope-audit",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Mission scope audit is temporarily unavailable"
