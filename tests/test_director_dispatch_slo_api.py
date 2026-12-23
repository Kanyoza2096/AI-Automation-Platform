from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director.orchestration.dispatch_slo import project_dispatch_slo


def _report(workspace_id):
    return project_dispatch_slo(
        [
            {"mission_id": "m-1", "status": "needs_reconciliation",
             "created_at": "2026-12-23T10:00:00+00:00", "updated_at": "2026-12-23T10:05:00+00:00"},
        ],
        [
            {"wave_id": "w-1", "status": "needs_reconciliation",
             "created_at": "2026-12-23T10:00:00+00:00", "updated_at": "2026-12-23T10:04:00+00:00"},
        ],
        workspace_id=workspace_id,
        now=datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc),
    )


class FakeRuntime:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    async def assess_dispatch_slo(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return _report(kwargs["workspace_id"])


def _app(monkeypatch, runtime, *, authenticated=True):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "1")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))
    app.state.director_mission_runtime = runtime

    @app.middleware("http")
    async def canonical_context(request, call_next):
        if authenticated:
            request.state.request_context = SimpleNamespace(
                workspace_id="workspace-a", principal_id="trusted-operator",
                role="operator", species_privileges=False,
                principal_type="human", auth_method="supabase_jwt",
            )
            request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    return app


def test_dispatch_slo_route_returns_bounded_read_only_report(monkeypatch):
    runtime = FakeRuntime()
    response = TestClient(_app(monkeypatch, runtime)).get(
        "/workspace/dispatch/slo",
        params={
            "mission_limit": 10,
            "wave_limit": 20,
            "stale_after_seconds": 600,
            "slow_wave_after_seconds": 120,
            "max_active_missions": 5,
        },
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["workspace_id"] == "workspace-a"
    assert payload["status"] == "blocked"
    assert payload["blocked"] is True
    assert payload["degraded"] is True
    assert payload["read_only"] is True
    assert payload["execution_authority_granted"] is False
    assert payload["automatic_retry_permitted"] is False
    assert payload["publish_authority_granted"] is False
    assert payload["missions"]["blocked"] == 1
    assert payload["waves"]["outcome_unknown"] == 1
    call = runtime.calls[0]
    assert call["workspace_id"] == "workspace-a"
    assert call["mission_limit"] == 10
    assert call["wave_limit"] == 20
    assert call["stale_mission_seconds"] == 600
    assert call["slow_wave_seconds"] == 120
    assert call["max_active_missions"] == 5


def test_dispatch_slo_route_rejects_out_of_range_parameters(monkeypatch):
    runtime = FakeRuntime()
    client = TestClient(_app(monkeypatch, runtime))
    headers = {"Authorization": "Bearer valid-user-session"}
    for params in (
        {"mission_limit": 0},
        {"mission_limit": 101},
        {"wave_limit": 0},
        {"stale_after_seconds": 0},
        {"slow_wave_after_seconds": 0},
        {"max_active_missions": -1},
    ):
        response = client.get("/workspace/dispatch/slo", params=params, headers=headers)
        assert response.status_code == 422, params
    assert runtime.calls == []


def test_dispatch_slo_route_maps_value_error_to_422(monkeypatch):
    runtime = FakeRuntime(error=ValueError("dispatch_slo_mission_limit_out_of_range"))
    response = TestClient(_app(monkeypatch, runtime)).get(
        "/workspace/dispatch/slo", headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 422


def test_dispatch_slo_route_maps_unexpected_error_to_503(monkeypatch):
    runtime = FakeRuntime(error=RuntimeError("store exploded"))
    response = TestClient(_app(monkeypatch, runtime)).get(
        "/workspace/dispatch/slo", headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 503


def test_dispatch_slo_route_requires_authentication(monkeypatch):
    runtime = FakeRuntime()
    response = TestClient(_app(monkeypatch, runtime, authenticated=False)).get(
        "/workspace/dispatch/slo",
    )
    assert response.status_code == 401
    assert runtime.calls == []
