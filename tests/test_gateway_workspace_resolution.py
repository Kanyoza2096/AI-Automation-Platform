"""Gateway session repair: resolve an issued human session to its canonical active workspace.

Covers the resolver semantics (archived workspace skipped, active ownership
preferred, accepted membership honoured, fail closed with no binding, fail
closed on a failed read) and the service-auth-only HTTP surface that KCPG calls.
No live database is used.
"""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.species_auth import (
    SpeciesAuth,
    WorkspaceResolutionUnavailable,
    species_auth,
)
from middleware.request_context_middleware import (
    PUBLIC_EXACT,
    SERVICE_AUTH_ONLY_EXACT,
    _is_service_auth_only,
)

PRINCIPAL = "8c2f0000-0000-4000-8000-0000000000aa"
PRINCIPAL_EMAIL = "owner@example.com"
RESOLVE_PATH = "/api/v1/auth/workspace/resolve"


# ───────────────────────────────────────────────────────────────────────────
# Fakes
# ───────────────────────────────────────────────────────────────────────────


class FakeQuery:
    def __init__(self, store, table_name):
        self.store = store
        self.table_name = table_name
        self.filters = {}
        self.limit_value = None

    def select(self, _columns):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def execute(self):
        failure = self.store.failures.get(self.table_name)
        if failure is not None:
            raise failure
        rows = [
            row for row in self.store.tables.get(self.table_name, [])
            if all(str(row.get(key)) == str(value) for key, value in self.filters.items())
        ]
        if self.limit_value is not None:
            rows = rows[: self.limit_value]
        return SimpleNamespace(data=rows)


class FakeSupabase:
    """Minimal PostgREST-shaped table client, with per-table read failures."""

    def __init__(self, tables, failures=None):
        self.tables = tables
        self.failures = failures or {}

    def table(self, table_name):
        return FakeQuery(self, table_name)


def production_shaped_tables():
    """Archived workspace with a stale accepted owner membership, plus an active default."""
    return {
        "workspace_members": [
            {
                "workspace_id": "ws-archived",
                "user_id": PRINCIPAL,
                "role": "owner",
                "accepted_at": "2026-11-03T19:27:58Z",
            },
        ],
        "workspaces": [
            {
                "id": "ws-archived",
                "owner_email": PRINCIPAL_EMAIL,
                "status": "archived",
                "created_at": "2026-11-03T19:27:58Z",
            },
            {
                "id": "ws-active-default",
                "owner_email": PRINCIPAL_EMAIL,
                "status": "active",
                "created_at": "2026-09-02T19:33:46Z",
            },
        ],
    }


# ───────────────────────────────────────────────────────────────────────────
# Resolver semantics
# ───────────────────────────────────────────────────────────────────────────


def test_archived_owned_workspace_is_skipped_for_the_active_one():
    client = FakeSupabase(production_shaped_tables())

    assert SpeciesAuth().resolve_principal_workspace(
        client, principal_id=PRINCIPAL, email=PRINCIPAL_EMAIL
    ) == ("ws-active-default", "owner")


def test_archived_workspace_is_never_selected_without_an_active_replacement():
    tables = production_shaped_tables()
    tables["workspaces"] = [tables["workspaces"][0]]

    with pytest.raises(PermissionError):
        SpeciesAuth().resolve_principal_workspace(
            FakeSupabase(tables), principal_id=PRINCIPAL, email=PRINCIPAL_EMAIL
        )


def test_accepted_active_membership_is_honoured_with_its_role():
    client = FakeSupabase({
        "workspace_members": [{
            "workspace_id": "ws-member",
            "user_id": PRINCIPAL,
            "role": "operator",
            "accepted_at": "2026-12-01T00:00:00Z",
        }],
        "workspaces": [{
            "id": "ws-member",
            "owner_email": "someone-else@example.com",
            "status": "active",
        }],
    })

    assert SpeciesAuth().resolve_principal_workspace(
        client, principal_id=PRINCIPAL, email=PRINCIPAL_EMAIL
    ) == ("ws-member", "operator")


def test_unaccepted_membership_is_not_authority():
    client = FakeSupabase({
        "workspace_members": [{
            "workspace_id": "ws-member",
            "user_id": PRINCIPAL,
            "role": "owner",
            "accepted_at": None,
        }],
        "workspaces": [{
            "id": "ws-member",
            "owner_email": "someone-else@example.com",
            "status": "active",
        }],
    })

    with pytest.raises(PermissionError):
        SpeciesAuth().resolve_principal_workspace(
            client, principal_id=PRINCIPAL, email=PRINCIPAL_EMAIL
        )


def test_no_membership_and_no_ownership_fails_closed():
    client = FakeSupabase({
        "workspace_members": [],
        "workspaces": [{
            "id": "ws-other-tenant",
            "owner_email": "someone-else@example.com",
            "status": "active",
        }],
    })

    with pytest.raises(PermissionError):
        SpeciesAuth().resolve_principal_workspace(
            client, principal_id=PRINCIPAL, email=PRINCIPAL_EMAIL
        )


def test_failed_membership_read_is_unavailable_not_a_permission_decision():
    client = FakeSupabase(
        production_shaped_tables(),
        failures={"workspace_members": RuntimeError("connection reset")},
    )

    with pytest.raises(WorkspaceResolutionUnavailable) as excinfo:
        SpeciesAuth().resolve_principal_workspace(
            client, principal_id=PRINCIPAL, email=PRINCIPAL_EMAIL
        )
    assert not isinstance(excinfo.value, PermissionError)


def test_failed_workspace_read_does_not_fall_through_to_another_workspace():
    class FlakyQuery(FakeQuery):
        def execute(self):
            if self.table_name == "workspaces" and "status" in self.filters:
                raise RuntimeError("statement timeout")
            return super().execute()

    class FlakyClient(FakeSupabase):
        def table(self, table_name):
            return FlakyQuery(self, table_name)

    with pytest.raises(WorkspaceResolutionUnavailable):
        SpeciesAuth().resolve_principal_workspace(
            FlakyClient(production_shaped_tables()),
            principal_id=PRINCIPAL,
            email=PRINCIPAL_EMAIL,
        )


def test_missing_identity_client_is_unavailable():
    with pytest.raises(WorkspaceResolutionUnavailable):
        SpeciesAuth().resolve_principal_workspace(
            None, principal_id=PRINCIPAL, email=PRINCIPAL_EMAIL
        )


def test_login_resolution_stays_lenient_on_read_failure():
    # Login must keep its historical behaviour: a read failure is not a crash,
    # it simply yields no workspace binding (401), unchanged by this feature.
    client = FakeSupabase(
        {"workspace_members": [], "workspaces": []},
        failures={"workspace_members": RuntimeError("connection reset")},
    )

    with pytest.raises(PermissionError):
        SpeciesAuth()._resolve_workspace_for_email(client, PRINCIPAL_EMAIL, PRINCIPAL)


# ───────────────────────────────────────────────────────────────────────────
# HTTP surface
# ───────────────────────────────────────────────────────────────────────────


class FakeSupabaseService:
    def __init__(self, client):
        self.service_client = client


class _NoRateLimiter:
    def try_resolve(self, _service):
        return None


def _build_client(monkeypatch, *, client, auth_method="python_service"):
    from api import v1 as v1_module
    from api.dependencies import auth_method_var, require_auth

    async def _service_auth_override():
        token = auth_method_var.set(auth_method)
        try:
            yield True
        finally:
            auth_method_var.reset(token)

    app = FastAPI()
    app.state.key_store = object()
    app.state.container = _NoRateLimiter()
    app.include_router(v1_module.router)
    app.dependency_overrides[require_auth] = _service_auth_override
    monkeypatch.setattr(
        "services.supabase.supabase_service", FakeSupabaseService(client)
    )
    return TestClient(app, raise_server_exceptions=False)


def _body(**overrides):
    payload = {"principal_id": PRINCIPAL, "email": PRINCIPAL_EMAIL}
    payload.update(overrides)
    return payload


def test_resolve_returns_active_workspace_and_human_identity(monkeypatch):
    monkeypatch.setattr("config.settings.settings.platform_super_admin_user_ids", "")
    monkeypatch.setattr("config.settings.settings.platform_operator_user_ids", "")

    with _build_client(monkeypatch, client=FakeSupabase(production_shaped_tables())) as http:
        response = http.post(RESOLVE_PATH, json=_body())

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["principal_id"] == PRINCIPAL
    assert body["workspace_id"] == "ws-active-default"
    assert body["role"] == "owner"
    assert body["platformRole"] is None
    assert body["platformPermissions"] == []
    assert body["principalType"] == "human"


def test_platform_authority_comes_only_from_server_configuration(monkeypatch):
    monkeypatch.setattr(
        "config.settings.settings.platform_super_admin_user_ids", PRINCIPAL
    )
    monkeypatch.setattr("config.settings.settings.platform_operator_user_ids", "")

    with _build_client(monkeypatch, client=FakeSupabase(production_shaped_tables())) as http:
        response = http.post(RESOLVE_PATH, json=_body())

    assert response.status_code == 200
    assert response.json()["platformRole"] == "super_admin"
    assert response.json()["platformPermissions"] == ["platform:*"]


def test_request_cannot_supply_role_scope_or_workspace(monkeypatch):
    with _build_client(monkeypatch, client=FakeSupabase(production_shaped_tables())) as http:
        response = http.post(
            RESOLVE_PATH,
            json=_body(role="owner", platformRole="super_admin", workspace_id="ws-other"),
        )

    assert response.status_code == 422


def test_requester_outside_the_allowlist_gets_no_platform_grant(monkeypatch):
    other = "8c2f0000-0000-4000-8000-0000000000bb"
    monkeypatch.setattr(
        "config.settings.settings.platform_super_admin_user_ids", other
    )

    with _build_client(monkeypatch, client=FakeSupabase(production_shaped_tables())) as http:
        response = http.post(RESOLVE_PATH, json=_body())

    assert response.status_code == 200
    assert response.json()["platformRole"] is None


def test_no_active_workspace_returns_403(monkeypatch):
    tables = {
        "workspace_members": [],
        "workspaces": [{
            "id": "ws-archived",
            "owner_email": PRINCIPAL_EMAIL,
            "status": "archived",
            "created_at": "2026-11-03T19:27:58Z",
        }],
    }

    with _build_client(monkeypatch, client=FakeSupabase(tables)) as http:
        response = http.post(RESOLVE_PATH, json=_body())

    assert response.status_code == 403
    assert "workspace" in response.json()["detail"].lower()


def test_identity_store_read_failure_returns_503(monkeypatch):
    client = FakeSupabase(
        production_shaped_tables(),
        failures={"workspace_members": RuntimeError("connection reset")},
    )

    with _build_client(monkeypatch, client=client) as http:
        response = http.post(RESOLVE_PATH, json=_body())

    assert response.status_code == 503


def test_missing_service_client_returns_503(monkeypatch):
    with _build_client(monkeypatch, client=None) as http:
        response = http.post(RESOLVE_PATH, json=_body())

    assert response.status_code == 503


@pytest.mark.parametrize(
    "payload",
    [
        {"principal_id": "not-a-uuid", "email": PRINCIPAL_EMAIL},
        {"principal_id": "", "email": PRINCIPAL_EMAIL},
        {"principal_id": PRINCIPAL, "email": "not-an-email"},
        {"principal_id": PRINCIPAL, "email": "two@example.com@example.com"},
        {"principal_id": PRINCIPAL},
    ],
)
def test_invalid_request_is_rejected_before_any_lookup(monkeypatch, payload):
    called = {"lookups": 0}

    class CountingClient(FakeSupabase):
        def table(self, table_name):
            called["lookups"] += 1
            return super().table(table_name)

    with _build_client(monkeypatch, client=CountingClient(production_shaped_tables())) as http:
        response = http.post(RESOLVE_PATH, json=payload)

    assert response.status_code == 422
    assert called["lookups"] == 0


def test_browser_credential_cannot_call_the_endpoint(monkeypatch):
    with _build_client(
        monkeypatch,
        client=FakeSupabase(production_shaped_tables()),
        auth_method="supabase_jwt",
    ) as http:
        response = http.post(RESOLVE_PATH, json=_body())

    assert response.status_code == 403
    assert response.json()["detail"] == "KCPG service credential required"


def test_unauthenticated_call_is_rejected_by_the_route_dependency(monkeypatch):
    from api import v1 as v1_module

    app = FastAPI()
    app.state.key_store = object()
    app.state.container = _NoRateLimiter()
    app.include_router(v1_module.router)

    with TestClient(app, raise_server_exceptions=False) as http:
        response = http.post(RESOLVE_PATH, json=_body())

    assert response.status_code == 401


# ───────────────────────────────────────────────────────────────────────────
# Transport + wiring contracts
# ───────────────────────────────────────────────────────────────────────────


def test_resolve_path_is_service_auth_only_and_exact():
    assert RESOLVE_PATH in SERVICE_AUTH_ONLY_EXACT
    assert RESOLVE_PATH not in PUBLIC_EXACT
    assert _is_service_auth_only(RESOLVE_PATH) is True
    # Exact match only: no prefix/subpath widening to sibling auth routes.
    assert _is_service_auth_only(RESOLVE_PATH + "/") is False
    assert _is_service_auth_only("/api/v1/auth/workspace/resolve/extra") is False


def test_route_requires_the_service_dependency_and_rate_limit():
    import inspect

    from api import v1 as v1_module

    signature = str(inspect.signature(v1_module.auth_workspace_resolve))
    assert "_service_auth" in signature
    assert "require_auth" in signature
    assert "create_rate_limit_dependency" in inspect.getsource(
        v1_module.auth_workspace_resolve
    )
    assert 'auth_method_var.get() != "python_service"' in inspect.getsource(
        v1_module.auth_workspace_resolve
    )


def test_repair_resolver_delegates_to_the_login_resolver_in_strict_mode(monkeypatch):
    seen = {}

    def _fake_resolver(self, client, email, user_id, requested_workspace_id=None, *, strict_lookups=False):
        seen["args"] = (client, email, user_id, requested_workspace_id, strict_lookups)
        return "ws-active", "owner"

    monkeypatch.setattr(SpeciesAuth, "_resolve_workspace_for_email", _fake_resolver)
    sentinel = object()

    assert species_auth.resolve_principal_workspace(
        sentinel, principal_id=PRINCIPAL, email=PRINCIPAL_EMAIL
    ) == ("ws-active", "owner")
    assert seen["args"] == (sentinel, PRINCIPAL_EMAIL, PRINCIPAL, None, True)
