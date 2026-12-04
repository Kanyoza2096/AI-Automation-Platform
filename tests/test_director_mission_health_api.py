from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director.orchestration.mission_health import MissionHealthAssessment


class FakeMissionRuntime:
    def __init__(self):
        self.calls = []

    async def assess_mission_health(self, **kwargs):
        self.calls.append(kwargs)
        return MissionHealthAssessment(
            classification="HEALTHY",
            mission_id=kwargs["mission_id"],
            scope_type="workspace",
            workspace_id=kwargs["workspace_id"],
            mission_version=kwargs.get("expected_version") or 7,
            reason_codes=("all_tasks_verified_with_complete_scoped_evidence",),
            evidence_event_ids=("event-1",),
            task_counts=(("verified", 1),),
        )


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


def test_mission_health_endpoint_returns_read_only_assessment(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/health?expected_version=7",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200
    assert response.json() == {
        "classification": "HEALTHY",
        "mission_id": "mission-1",
        "scope_type": "workspace",
        "workspace_id": "workspace-1",
        "mission_version": 7,
        "reason_codes": ["all_tasks_verified_with_complete_scoped_evidence"],
        "evidence_event_ids": ["event-1"],
        "task_counts": {"verified": 1},
        "read_only": True,
        "automatic_retry_permitted": False,
        "execution_authority_granted": False,
    }
    assert runtime.calls == [{
        "mission_id": "mission-1",
        "workspace_id": "workspace-1",
        "expected_version": 7,
        "stale_after_seconds": 300.0,
    }]


def test_mission_health_endpoint_rejects_negative_expected_version(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/health?expected_version=-1",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 422
    assert runtime.calls == []
