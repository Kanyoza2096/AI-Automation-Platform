import asyncio
from types import SimpleNamespace

from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
import pytest


def _build_director_app(monkeypatch):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    from services.director import Director, create_app
    director = Director(supabase_client=None)
    return director, create_app(director)


def _invoke_cognition_assessment(app, token=None):
    endpoint = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None) == "/platform/cognition/assessment"
        and "POST" in getattr(route, "methods", set())
    )
    headers = []
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode("ascii")))
    request = Request({
        "type": "http",
        "method": "POST",
        "path": "/platform/cognition/assessment",
        "query_string": b"",
        "headers": headers,
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
        "state": {},
    })
    async def invoke():
        return await endpoint(request, None)

    return asyncio.run(invoke())


def test_cognition_assessment_requires_authentication(monkeypatch):
    _director, app = _build_director_app(monkeypatch)

    with pytest.raises(HTTPException) as exc:
        _invoke_cognition_assessment(app)

    assert exc.value.status_code == 401


def test_service_token_cannot_run_platform_cognition_assessment(monkeypatch):
    _director, app = _build_director_app(monkeypatch)

    with pytest.raises(HTTPException) as exc:
        _invoke_cognition_assessment(app, "service-test-token")

    assert exc.value.status_code == 403


def test_platform_operator_runs_advisory_cognition_assessment_without_creating_or_dispatching_tasks(monkeypatch):
    director, app = _build_director_app(monkeypatch)
    before_tasks = dict(director.tasks)

    payload = _invoke_cognition_assessment(app, "master-test-token")

    assert payload["assessment_only"] is True
    assert payload["requested_by"] == "platform-operator"
    assert payload["requested_at"]
    assert payload["execution_authority"] is False
    assert payload["task_creation_performed"] is False
    assert payload["dispatch_performed"] is False
    assert payload["action_kernel_invoked"] is False
    assert payload["task_candidate_count"] == 0
    assert payload["trace"]["trace_id"]
    assert payload["authority"]["last_trace_id"] == payload["trace"]["trace_id"]
    assert director.tasks == before_tasks
    assert director.last_decision_trace.trace_id == payload["trace"]["trace_id"]
    persisted = asyncio.run(director.store.list_decision_traces(limit=1, scope_type="platform"))
    assert persisted[0]["assessment_metadata"]["actor"] == "platform-operator"
    assert persisted[0]["assessment_metadata"]["trigger"] == "manual_platform_operator"


def test_manual_cognition_assessment_is_rate_limited(monkeypatch):
    director, app = _build_director_app(monkeypatch)

    first = _invoke_cognition_assessment(app, "master-test-token")
    with pytest.raises(HTTPException) as exc:
        _invoke_cognition_assessment(app, "master-test-token")

    assert first["assessment_only"] is True
    assert exc.value.status_code == 429
    assert exc.value.headers["Retry-After"] == "10"
    assert len(director.decision_traces) == 1


def test_manual_cognition_assessment_does_not_advance_or_reset_promotion_hysteresis(monkeypatch):
    director, app = _build_director_app(monkeypatch)
    director.cognition.authority_governor.restore({"promotion_streak": 2})
    prior_meta = director.cognition.last_meta
    prior_plan = director.cognition.last_plan
    prior_forecast = director.cognition.last_forecast
    prior_attribution = director.cognition.last_attribution
    prior_pending = tuple(director.cognition.last_pending_records)
    prior_memory = len(director.cognition.memory.records)
    prior_forecast_samples = tuple(director.cognition.forecaster.health_history)

    payload = _invoke_cognition_assessment(app, "master-test-token")

    assert payload["trace"]["authority"]["promotion_streak"] == 2
    assert payload["authority"]["governor"]["promotion_streak"] == 2
    assert director.cognition.authority_governor.describe()["promotion_streak"] == 2
    assert payload["trace"]["authority"]["authoritative"] is False
    assert director.cognition.last_meta is prior_meta
    assert director.cognition.last_plan is prior_plan
    assert director.cognition.last_forecast is prior_forecast
    assert director.cognition.last_attribution is prior_attribution
    assert tuple(director.cognition.last_pending_records) == prior_pending
    assert len(director.cognition.memory.records) == prior_memory
    assert tuple(director.cognition.forecaster.health_history) == prior_forecast_samples


def test_authority_state_requires_authentication(monkeypatch):
    _director, app = _build_director_app(monkeypatch)

    response = TestClient(app).get("/platform/cognition/authority")

    assert response.status_code == 401


def test_platform_operator_reads_authority_state(monkeypatch):
    director, app = _build_director_app(monkeypatch)

    response = TestClient(app).get(
        "/platform/cognition/authority",
        headers={"Authorization": "Bearer master-test-token"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["configured_mode"] == director.cognition.mode
    assert payload["mode_source"] == "default"
    assert payload["mode_persistence"] == "in_memory"
    assert payload["execution_authority"] is False
    assert payload["last_decision"] == {}
    assert payload["governor"]["required_promotion_cycles"] >= 1
    assert payload["governor"]["demotion_target"] == "shadow"


def test_platform_operator_changes_authority_mode(monkeypatch):
    director, app = _build_director_app(monkeypatch)
    director.cognition.authority_governor.restore({"promotion_streak": 1})

    response = TestClient(app).post(
        "/platform/cognition/authority/mode",
        headers={"Authorization": "Bearer master-test-token"},
        json={"mode": "adaptive", "reason": "enable bounded adaptive admission"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["configured_mode"] == "adaptive"
    assert payload["mode_source"] == "operator"
    assert payload["governor"]["promotion_streak"] == 0
    assert payload["change"]["previous_mode"] == "shadow"
    assert payload["change"]["mode"] == "adaptive"
    assert payload["change"]["execution_authority"] is False
    assert payload["change"]["actor"] == "platform-operator"
    assert director.cognition.mode == "adaptive"
    assert director.store.runtime_state["cognition_mode"]["mode"] == "adaptive"


def test_operator_mode_restores_from_store_after_restart(monkeypatch):
    director, app = _build_director_app(monkeypatch)
    TestClient(app).post(
        "/platform/cognition/authority/mode",
        headers={"Authorization": "Bearer master-test-token"},
        json={"mode": "adaptive", "reason": "enable bounded adaptive admission"},
    )

    restored = type(director)(supabase_client=None)
    restored.store = director.store
    summary = asyncio.run(restored._restore_cognition())

    assert summary["cognition_mode_restored"] == "adaptive"
    assert restored.cognition.mode == "adaptive"
    assert restored.cognition_authority_state()["mode_source"] == "persisted_operator"


def test_authority_mode_change_fails_closed_when_persistence_fails(monkeypatch):
    director, app = _build_director_app(monkeypatch)

    async def fail_persistence(*_args, **_kwargs):
        return False

    director.store = SimpleNamespace(save_runtime_state=fail_persistence)
    response = TestClient(app).post(
        "/platform/cognition/authority/mode",
        headers={"Authorization": "Bearer master-test-token"},
        json={"mode": "adaptive", "reason": "persistence failure must not apply"},
    )

    assert response.status_code == 503
    assert director.cognition.mode == "shadow"


def test_remote_mode_is_reconciled_without_restart(monkeypatch):
    director, app = _build_director_app(monkeypatch)
    TestClient(app).post(
        "/platform/cognition/authority/mode",
        headers={"Authorization": "Bearer master-test-token"},
        json={"mode": "adaptive", "reason": "enable bounded adaptive admission"},
    )
    other = type(director)(supabase_client=None)
    other.store = director.store

    applied = asyncio.run(other._refresh_cognition_mode(force=True))

    assert applied == "adaptive"
    assert other.cognition.mode == "adaptive"
    state = other.cognition_authority_state()
    assert state["mode_source"] == "persisted_operator"
    assert state["mode_last_checked_at"] is not None


def test_mode_refresh_preserves_governor_when_mode_is_unchanged(monkeypatch):
    director, _app = _build_director_app(monkeypatch)
    director.cognition.authority_governor.restore({"promotion_streak": 1})
    asyncio.run(director.store.save_runtime_state(
        "cognition_mode",
        {"mode": "shadow", "reason": "same mode must not reset hysteresis"},
    ))

    applied = asyncio.run(director._refresh_cognition_mode(force=True))

    assert applied == "shadow"
    assert director.cognition.authority_governor.describe()["promotion_streak"] == 1


def test_mode_refresh_ignores_invalid_persisted_mode(monkeypatch):
    director, _app = _build_director_app(monkeypatch)
    asyncio.run(director.store.save_runtime_state(
        "cognition_mode",
        {"mode": "automatic", "reason": "invalid persisted state"},
    ))

    applied = asyncio.run(director._refresh_cognition_mode(force=True))

    assert applied is None
    assert director.cognition.mode == "shadow"


def test_platform_operator_rejects_unknown_authority_mode(monkeypatch):
    director, app = _build_director_app(monkeypatch)
    previous = director.cognition.mode

    response = TestClient(app).post(
        "/platform/cognition/authority/mode",
        headers={"Authorization": "Bearer master-test-token"},
        json={"mode": "automatic", "reason": "invalid mode must fail closed"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_cognition_mode"
    assert director.cognition.mode == previous


def test_workspace_operator_cannot_change_platform_authority_mode(monkeypatch):
    director, app = _build_director_app(monkeypatch)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-test",
            role="operator",
            species_privileges=False,
            platform_role="",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    response = TestClient(app).post(
        "/platform/cognition/authority/mode",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"mode": "enforce", "reason": "workspace operator must not change platform state"},
    )

    assert response.status_code == 403
    assert director.cognition.mode == "shadow"
