from types import SimpleNamespace

from fastapi.testclient import TestClient


def _build_director_app(monkeypatch):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    from services.director import Director, create_app
    director = Director(supabase_client=None)
    return director, create_app(director)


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
    assert payload["mode_persistence"] == "process_only"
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
    assert director.cognition.mode == "adaptive"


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
