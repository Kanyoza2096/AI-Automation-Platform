from types import SimpleNamespace

from fastapi.testclient import TestClient


def _build_app(monkeypatch, *, tenant_id=None, session_id=None):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="workspace-a",
            tenant_id=tenant_id,
            session_id=session_id,
            session_expires_at=(
                "2099-01-01T00:00:00+00:00" if session_id else None
            ),
            principal_id="human-owner-a",
            principal_type="human",
            auth_method="supabase_jwt",
            role="owner",
            platform_role="",
            species_privileges=False,
            metadata={},
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    return app


def test_multi_organisation_workspace_registration_rejects_missing_verified_tenant_and_session(monkeypatch):
    app = _build_app(monkeypatch)
    response = TestClient(app).post(
        "/multi-organisation/workspace",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"policy_version": "v1"},
    )

    assert response.status_code == 403
    assert response.json()["detail"] == (
        "A canonical tenant identity and verified session binding are required"
    )


def test_multi_organisation_grant_requires_persisted_identity_and_isolation_configuration(monkeypatch):
    for name in (
        "KDO_DIRECTOR_MULTI_ORG_IDENTITY_DB_PATH",
        "KDO_DIRECTOR_MULTI_ORG_ISOLATION_DB_PATH",
        "KDO_DIRECTOR_MULTI_ORG_RESOURCE_LEDGER_PATH",
        "KDO_ISOLATION_INTEGRITY_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    app = _build_app(
        monkeypatch,
        tenant_id="workspace:workspace-a",
        session_id="supabase-session-a",
    )
    response = TestClient(app).post(
        "/multi-organisation/cross-tenant-grants",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "target_tenant_id": "workspace:workspace-b",
            "target_workspace_id": "workspace-b",
            "resource_type": "mission",
            "resource_id": "mission-b",
            "reason": "approved shared mission review",
            "ttl_seconds": 900,
            "decision_id": "decision-not-validated-because-storage-is-unavailable",
        },
    )

    assert response.status_code == 503
    assert "not configured" in response.json()["detail"]
