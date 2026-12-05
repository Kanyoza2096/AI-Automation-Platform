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
            task_ids=("t1",),
            state_snapshot={
                "budget": {
                    "tokens_used": 1_000_000,
                    "provider_calls": 3,
                    "max_tokens": 2_000_000,
                    "max_provider_calls": 10,
                },
                "agents": {
                    "a1": {"task_id": "t1", "contribution": {"usage_tokens": 500_000}}
                },
            },
        )
        self.snapshot_error = None
        self.calls = []

    async def load_snapshot(self, **kwargs):
        self.calls.append(kwargs)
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


def test_cost_projection_returns_estimate(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/cost",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["model"] == "gpt-4o-mini"
    assert payload["tokens_used"] == 1_000_000
    assert payload["cost_source"] == "estimated"
    assert payload["estimated_cost_usd"] > 0
    assert payload["per_agent"][0]["agent_id"] == "a1"
    assert payload["budget"]["remaining_tokens"] == 1_000_000
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False


def test_cost_projection_accepts_model_and_ceiling(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/cost?model=gpt-4o&max_cost_usd=0.01&estimated_cost_usd=0.02",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["model"] == "gpt-4o"
    assert payload["budget"]["exhausted"] is True
    assert payload["budget"]["exhaustion_reason"] == "mission_cost_ceiling_reached"
    assert payload["dispatch"]["dispatch_permitted"] is False
    assert "mission_cost_budget_would_be_exceeded" in payload["dispatch"]["reason_codes"]


def test_cost_projection_exposes_dispatch_assessment(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/cost?estimated_tokens=1500000&estimated_provider_calls=1",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["dispatch"]["dispatch_permitted"] is False
    assert "mission_token_budget_would_be_exceeded" in payload["dispatch"]["reason_codes"]
    assert payload["dispatch"]["read_only"] is True
    assert payload["dispatch"]["automatic_retry_permitted"] is False


def test_cost_projection_rejects_negative_dispatch_estimates(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/cost?estimated_tokens=-1",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 422

    response = TestClient(app).get(
        "/missions/mission-1/orchestration/cost?estimated_cost_usd=-1",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 422


def test_cost_projection_rejects_unknown_model(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/cost?model=unknown-model",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 422
    assert "model_price_unknown" in response.json()["detail"]


def test_cost_projection_rejects_invalid_output_ratio(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/cost?output_ratio=1.5",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 422


def test_cost_projection_returns_503_when_snapshot_unavailable(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    runtime.snapshot_error = RuntimeError("store unavailable")
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/cost",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Mission cost projection is temporarily unavailable"
