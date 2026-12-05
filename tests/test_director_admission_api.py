from types import SimpleNamespace

from fastapi.testclient import TestClient

HEADERS = {"Authorization": "Bearer valid-user-session"}


def _build_app(monkeypatch, *, workspace_id="ws-1", principal_type="human", auth_method="supabase_jwt"):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    from services.director import Director, create_app

    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id=workspace_id,
            principal_id="operator-1",
            role="owner",
            species_privileges=False,
            principal_type=principal_type,
            auth_method=auth_method,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    return app, director


def test_admission_approval_api_grants_checks_lists_and_revokes(monkeypatch):
    app, director = _build_app(monkeypatch)

    async def load_plan(plan_id):
        return {"plan_id": plan_id, "created_by": "requester-2"}

    monkeypatch.setattr(director, "load_strategic_plan", load_plan)
    client = TestClient(app)

    granted = client.post(
        "/admission/approvals",
        headers=HEADERS,
        json={
            "scope": "mission_admission",
            "subject_id": "plan-1",
            "reason": "bounded mission admission",
            "ttl_seconds": 3600,
        },
    )
    assert granted.status_code == 200
    record = granted.json()
    assert record["workspace_id"] == "ws-1"
    assert record["requested_by"] == "requester-2"
    assert record["approved_by"] == "operator-1"
    assert record["revoked_at"] is None

    checked = client.get(
        "/admission/check",
        headers=HEADERS,
        params={"scope": "mission_admission", "subject_id": "plan-1"},
    )
    assert checked.status_code == 200
    assert checked.json()["allowed"] is True
    assert checked.json()["approval_id"] == record["approval_id"]
    assert checked.json()["execution_authority_granted"] is False

    listed = client.get("/admission/approvals", headers=HEADERS)
    assert listed.status_code == 200
    assert [item["approval_id"] for item in listed.json()["approvals"]] == [
        record["approval_id"]
    ]

    revoked = client.post(
        f"/admission/approvals/{record['approval_id']}/revoke",
        headers=HEADERS,
        json={"reason": "scope changed"},
    )
    assert revoked.status_code == 200
    assert revoked.json()["revoked_at"] is not None

    denied = client.get(
        "/admission/check",
        headers=HEADERS,
        params={"scope": "mission_admission", "subject_id": "plan-1"},
    )
    assert denied.status_code == 200
    assert denied.json()["allowed"] is False
    assert denied.json()["reason"] == "approval_revoked"

    audit = client.get("/admission/approvals/audit", headers=HEADERS)
    assert audit.status_code == 200
    assert [event["event"] for event in audit.json()["events"]] == [
        "approval.granted",
        "admission.checked",
        "approval.revoked",
        "admission.checked",
    ]


def test_admission_approval_api_rejects_self_approval(monkeypatch):
    app, director = _build_app(monkeypatch)

    async def load_plan(plan_id):
        return {"plan_id": plan_id, "created_by": "operator-1"}

    monkeypatch.setattr(director, "load_strategic_plan", load_plan)
    response = TestClient(app).post(
        "/admission/approvals",
        headers=HEADERS,
        json={
            "scope": "mission_admission",
            "subject_id": "plan-1",
            "requested_by": "forged-other-requester",
            "reason": "self approval",
        },
    )

    assert response.status_code == 403
    assert "distinct_approver" in response.json()["detail"]


def test_admission_approval_api_rejects_unknown_scope(monkeypatch):
    app, _ = _build_app(monkeypatch)
    response = TestClient(app).post(
        "/admission/approvals",
        headers=HEADERS,
        json={
            "scope": "root",
            "subject_id": "plan-1",
            "reason": "invalid scope",
        },
    )

    assert response.status_code == 422


def test_admission_check_returns_missing_approval(monkeypatch):
    app, _ = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/admission/check",
        headers=HEADERS,
        params={"scope": "mission_admission", "subject_id": "unknown-plan"},
    )

    assert response.status_code == 200
    assert response.json()["allowed"] is False
    assert response.json()["reason"] == "approval_missing"


def test_admission_revocation_returns_not_found_for_unknown_approval(monkeypatch):
    app, _ = _build_app(monkeypatch)
    response = TestClient(app).post(
        "/admission/approvals/approval-999/revoke",
        headers=HEADERS,
        json={"reason": "scope changed"},
    )

    assert response.status_code == 404


def test_admission_approval_api_rejects_plans_without_requester_provenance(monkeypatch):
    app, director = _build_app(monkeypatch)

    async def load_plan(plan_id):
        return {"plan_id": plan_id}

    monkeypatch.setattr(director, "load_strategic_plan", load_plan)
    response = TestClient(app).post(
        "/admission/approvals",
        headers=HEADERS,
        json={
            "scope": "mission_admission",
            "subject_id": "plan-1",
            "reason": "bounded mission admission",
        },
    )

    assert response.status_code == 409
    assert "requester identity is unavailable" in response.json()["detail"]


def test_admission_approval_api_rejects_machine_actor(monkeypatch):
    app, director = _build_app(
        monkeypatch, principal_type="machine", auth_method="python_service"
    )

    async def load_plan(plan_id):
        return {"plan_id": plan_id, "created_by": "requester-2"}

    monkeypatch.setattr(director, "load_strategic_plan", load_plan)
    response = TestClient(app).post(
        "/admission/approvals",
        headers=HEADERS,
        json={
            "scope": "mission_admission",
            "subject_id": "plan-1",
            "reason": "machine must not approve",
        },
    )

    assert response.status_code == 403
    assert "trusted human actor" in response.json()["detail"]