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
            phase="recovery",
            task_ids=("t1", "t2"),
            state_snapshot={
                "task_status": {"t1": "verified", "t2": "failed"},
                "task_results": {
                    "t1": {
                        "summary": "done t1",
                        "engine_id": "research",
                        "capability": "research.analyze",
                        "evidence_refs": ["evidence-1"],
                    },
                    "t2": {
                        "status": "failed",
                        "reason": "provider timeout",
                    },
                },
                "task_assignments": {},
            },
        )
        self.health = SimpleNamespace(classification="DEGRADED")
        self.health_error = None
        self.calls = []

    async def load_snapshot(self, **kwargs):
        self.calls.append(("load_snapshot", kwargs))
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
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    runtime = FakeMissionRuntime()
    app.state.director_mission_runtime = runtime
    return app, runtime


def test_recovery_projection_exposes_failure_category_and_synthesis_limits(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/recovery?allow_partial=true&max_failed_tasks=1",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["partial_result"]["classification"] == "partial"
    assert payload["partial_result"]["completeness_ratio"] == 0.5
    assert payload["synthesis"]["permitted"] is True
    assert payload["synthesis"]["confidence_limit"] == 0.5
    assert payload["tasks"][0]["failure_category"] == "timeout"
    assert payload["tasks"][0]["requires_reconciliation"] is True
    assert payload["retry_policy"]["max_attempts"] == 3
    assert payload["retry_policy"]["automatic_retry_permitted"] is False
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False
    assert any(
        name == "assess_mission_health" and kwargs["expected_version"] == 7
        for name, kwargs in runtime.calls
    )


def test_recovery_projection_degrades_health_to_unestablished(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    runtime.health_error = RuntimeError("supabase unavailable")

    response = TestClient(app).get(
        "/missions/mission-1/orchestration/recovery?allow_partial=true&max_failed_tasks=1",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["partial_result"]["health_classification"] == "UNESTABLISHED"
    assert payload["partial_result"]["classification"] == "blocked"
    assert payload["synthesis"]["permitted"] is False


def test_recovery_projection_rejects_invalid_retry_bounds(monkeypatch):
    app, _ = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/recovery?max_retry_attempts=0",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 422

    response = TestClient(app).get(
        "/missions/mission-1/orchestration/recovery?max_cost_usd=-1",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 422
