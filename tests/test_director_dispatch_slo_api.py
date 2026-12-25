"""Dispatch SLO read path: bounded, workspace-scoped, read-only."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi.testclient import TestClient


def _recent(seconds: float = 5) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


class FakeStore:
    def __init__(self, missions=None, waves=None, missions_more=False, waves_more=False):
        self._missions = missions or []
        self._waves = waves or []
        self._missions_more = missions_more
        self._waves_more = waves_more
        self.calls = []
        self.error = None

    async def list_workspace_missions(self, **kwargs):
        self.calls.append(("missions", kwargs))
        if self.error is not None:
            raise self.error
        return {
            "missions": self._missions,
            "limit": kwargs["limit"],
            "offset": kwargs["offset"],
            "has_more": self._missions_more,
        }

    async def list_workspace_worker_waves(self, **kwargs):
        self.calls.append(("waves", kwargs))
        if self.error is not None:
            raise self.error
        return {"waves": self._waves, "limit": kwargs["limit"], "has_more": self._waves_more}


def _app(monkeypatch, store, flag="1"):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "1")
    monkeypatch.setenv("KDO_DIRECTOR_DISPATCH_SLO_ENABLED", flag)
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))
    app.state.director_mission_runtime = SimpleNamespace(store=store)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="workspace-a",
            principal_id="trusted-operator",
            role="operator",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    return app


def _headers():
    return {"Authorization": "Bearer valid-user-session"}


def test_slo_route_returns_read_only_projection(monkeypatch):
    store = FakeStore(
        missions=[{"mission_id": "m1", "status": "running", "created_at": _recent()}],
        waves=[{"wave_id": "w1", "status": "completed", "created_at": _recent(120), "updated_at": _recent(60)}],
    )
    response = TestClient(_app(monkeypatch, store)).get("/dispatch/slo", headers=_headers())
    assert response.status_code == 200
    payload = response.json()
    assert payload["workspace_id"] == "workspace-a"
    assert payload["status"] == "healthy"
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False
    assert payload["publish_authority_granted"] is False
    assert store.calls[0] == ("missions", {"workspace_id": "workspace-a", "limit": 100, "offset": 0})
    assert store.calls[1] == ("waves", {"workspace_id": "workspace-a", "limit": 100})


def test_slo_route_reports_blocked_outcome_unknown(monkeypatch):
    store = FakeStore(
        missions=[{"mission_id": "m-rec", "status": "needs_reconciliation", "created_at": _recent(30)}],
        waves=[{"wave_id": "w-rec", "status": "needs_reconciliation", "created_at": _recent(30)}],
    )
    payload = TestClient(_app(monkeypatch, store)).get("/dispatch/slo", headers=_headers()).json()
    assert payload["status"] == "blocked"
    assert payload["blocked"] is True
    assert payload["blocked_mission_count"] == 1
    assert payload["outcome_unknown_count"] == 1


def test_slo_route_propagates_truncation(monkeypatch):
    store = FakeStore(
        missions=[{"mission_id": "m1", "status": "running", "created_at": _recent()}],
        waves=[],
        missions_more=True,
        waves_more=True,
    )
    payload = TestClient(_app(monkeypatch, store)).get("/dispatch/slo", headers=_headers()).json()
    assert payload["missions_truncated"] is True
    assert payload["waves_truncated"] is True


def test_slo_route_flag_defaults_closed(monkeypatch):
    store = FakeStore()
    response = TestClient(_app(monkeypatch, store, flag="0")).get("/dispatch/slo", headers=_headers())
    assert response.status_code == 404
    assert store.calls == []


def test_slo_route_rejects_invalid_mission_limit(monkeypatch):
    store = FakeStore()
    response = TestClient(_app(monkeypatch, store)).get("/dispatch/slo?mission_limit=0", headers=_headers())
    assert response.status_code == 422
    assert store.calls == []


def test_slo_route_rejects_invalid_wave_limit(monkeypatch):
    store = FakeStore()
    response = TestClient(_app(monkeypatch, store)).get("/dispatch/slo?wave_limit=500", headers=_headers())
    assert response.status_code == 422
    assert store.calls == []


def test_slo_route_maps_store_failure_to_503(monkeypatch):
    store = FakeStore()
    store.error = RuntimeError("store down with secret detail")
    response = TestClient(_app(monkeypatch, store)).get("/dispatch/slo", headers=_headers())
    assert response.status_code == 503
    assert "secret detail" not in response.text


def test_slo_route_exposes_per_mission_stall_alarms(monkeypatch):
    store = FakeStore(
        missions=[
            {
                "mission_id": "m-stalled",
                "status": "running",
                "created_at": _recent(9000),
                "updated_at": _recent(9000),
            },
            {"mission_id": "m-moving", "status": "running", "updated_at": _recent(5)},
        ]
    )
    payload = TestClient(_app(monkeypatch, store)).get("/dispatch/slo", headers=_headers()).json()

    (alarm,) = payload["alarms"]
    assert alarm["mission_id"] == "m-stalled"
    assert alarm["alarm_code"] == "mission_progress_stalled"
    assert alarm["severity"] == "critical"
    assert alarm["alarm_id"] == "mission_progress_stalled:m-stalled"
    assert alarm["automatic_retry_permitted"] is False
    assert alarm["execution_authority_granted"] is False
    assert alarm["publish_authority_granted"] is False

    summary = payload["alarm_summary"]
    assert summary["alarm_raised"] is True
    assert summary["active_alarm_count"] == 1
    assert summary["critical_count"] == 1
    assert summary["highest_severity"] == "critical"


def test_slo_route_reports_no_alarm_for_a_healthy_window(monkeypatch):
    store = FakeStore(
        missions=[{"mission_id": "m1", "status": "running", "updated_at": _recent(5)}]
    )
    payload = TestClient(_app(monkeypatch, store)).get("/dispatch/slo", headers=_headers()).json()
    assert payload["alarms"] == []
    assert payload["alarm_summary"]["alarm_raised"] is False
    assert payload["alarm_summary"]["highest_severity"] is None


def test_slo_route_alarms_flag_truncation_of_the_mission_page(monkeypatch):
    store = FakeStore(
        missions=[
            {
                "mission_id": "m1",
                "status": "running",
                "created_at": _recent(9000),
                "updated_at": _recent(9000),
            }
        ],
        missions_more=True,
    )
    payload = TestClient(_app(monkeypatch, store)).get("/dispatch/slo", headers=_headers()).json()
    assert payload["alarm_summary"]["truncated"] is True


def test_slo_route_maps_unreadable_mission_row_to_503(monkeypatch):
    store = FakeStore(missions=[{"status": "running", "created_at": _recent(9000)}])
    response = TestClient(_app(monkeypatch, store)).get("/dispatch/slo", headers=_headers())
    assert response.status_code == 503
    assert "mission_progress" not in response.text
