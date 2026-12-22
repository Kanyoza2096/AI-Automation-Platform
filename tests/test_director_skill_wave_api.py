"""Route-level proof that the live worker-wave route supplies the skill service."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from tests.test_director_colony_dispatch_integration import (
    BODY,
    HEADERS,
    PATH,
    RecordingColonyStore,
    RecordingRuntime,
    _app,
)


def test_worker_wave_route_passes_skill_service_when_integration_enabled(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = RecordingColonyStore()
    runtime = RecordingRuntime(
        store,
        context_result=SimpleNamespace(dispatch_permitted=True, dispatch_blockers=()),
    )
    app = _app(monkeypatch, runtime)
    calls = []

    async def fake_coordinated_wave(runtime, **kwargs):
        calls.append(kwargs)
        return {
            "mission_id": kwargs["mission_id"],
            "workspace_id": kwargs["workspace_id"],
            "status": "skill_gap_hold",
            "results": [],
            "replayed": False,
            "skill_wave": {
                "status": "skill_gap_hold",
                "publish_permitted": False,
                "execution_authority_granted": False,
            },
        }

    import services.director.orchestration.colony as colony

    monkeypatch.setattr(colony, "run_coordinated_wave", fake_coordinated_wave)

    response = TestClient(app).post(PATH, headers=HEADERS, json=BODY)

    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0]["skill_service"] is not None
    body = response.json()
    assert body["accepted"] is False
    assert body["status"] == "skill_gap_hold"
    assert body["skill_wave"]["publish_permitted"] is False


def test_worker_wave_route_keeps_skill_service_none_when_flag_off(monkeypatch):
    monkeypatch.delenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", raising=False)
    store = RecordingColonyStore()
    runtime = RecordingRuntime(
        store,
        context_result=SimpleNamespace(dispatch_permitted=True, dispatch_blockers=()),
    )
    app = _app(monkeypatch, runtime)
    calls = []

    async def fake_coordinated_wave(runtime, **kwargs):
        calls.append(kwargs)
        return {
            "mission_id": kwargs["mission_id"],
            "workspace_id": kwargs["workspace_id"],
            "status": "completed",
            "results": [],
            "replayed": False,
        }

    import services.director.orchestration.colony as colony

    monkeypatch.setattr(colony, "run_coordinated_wave", fake_coordinated_wave)

    response = TestClient(app).post(PATH, headers=HEADERS, json=BODY)

    assert response.status_code == 200
    assert calls[0]["skill_service"] is None
    assert response.json()["accepted"] is True
