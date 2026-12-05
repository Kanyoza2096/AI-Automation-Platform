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
            phase="execution",
            task_ids=("t1", "t2"),
            state_snapshot={
                "task_status": {"t1": "verified", "t2": "failed"},
                "task_results": {
                    "t1": {
                        "summary": "done t1",
                        "engine_id": "research",
                        "capability": "research.analyze",
                    }
                },
                "task_assignments": {},
            },
        )
        self.health = SimpleNamespace(classification="DEGRADED")
        self.health_error = None
        self.snapshot_error = None
        self.calls = []

    async def load_snapshot(self, **kwargs):
        self.calls.append(("load_snapshot", kwargs))
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return self.snapshot

    async def assess_mission_health(self, **kwargs):
        self.calls.append(("assess_mission_health", kwargs))
        if self.health_error is not None:
            raise self.health_error
        return self.health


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


def test_partial_result_defaults_to_blocked_for_degraded_mission(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/partial-result",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["classification"] == "blocked"
    assert payload["readiness_blocked"] is True
    assert payload["health_classification"] == "DEGRADED"
    assert payload["verified_task_ids"] == ["t1"]
    assert payload["failed_task_ids"] == ["t2"]
    assert len(payload["retained_results"]) == 1
    assert "failed_task_threshold_exceeded" in payload["reason_codes"]
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False
    assert any(
        name == "assess_mission_health" and kwargs["expected_version"] == 7
        for name, kwargs in runtime.calls
    )


def test_partial_result_allows_partial_with_explicit_policy(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/partial-result?allow_partial=true&max_failed_tasks=1",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["classification"] == "partial"
    assert payload["readiness_blocked"] is False
    assert payload["failed_task_ids"] == ["t2"]


def test_partial_result_degrades_health_to_unestablished(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    runtime.health_error = RuntimeError("supabase unavailable")
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/partial-result?allow_partial=true&max_failed_tasks=1",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["classification"] == "blocked"
    assert payload["health_classification"] == "UNESTABLISHED"
    assert "mission_health_unestablished" in payload["reason_codes"]


def test_partial_result_rejects_negative_threshold(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/partial-result?max_failed_tasks=-1",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 422
    assert runtime.calls == []


def test_partial_result_returns_503_when_snapshot_unavailable(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    runtime.snapshot_error = RuntimeError("store unavailable")
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/partial-result",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 503
    assert (
        response.json()["detail"]
        == "Mission partial-result projection is temporarily unavailable"
    )
