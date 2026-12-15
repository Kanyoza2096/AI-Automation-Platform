from types import SimpleNamespace

from core.species_auth import SpeciesAuth


class FakeQuery:
    def __init__(self, tables, table_name):
        self.tables = tables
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
        rows = self.tables.get(self.table_name, [])
        rows = [
            row for row in rows
            if all(str(row.get(key)) == str(value) for key, value in self.filters.items())
        ]
        if self.limit_value is not None:
            rows = rows[: self.limit_value]
        return SimpleNamespace(data=rows)


class FakeSupabase:
    def __init__(self, tables):
        self.tables = tables

    def table(self, table_name):
        return FakeQuery(self.tables, table_name)


def test_workspace_owner_is_not_downgraded_by_viewer_membership():
    client = FakeSupabase({
        "workspace_members": [{
            "workspace_id": "ws-owner",
            "role": "viewer",
            "accepted_at": "2026-11-01T00:00:00Z",
        }],
        "workspaces": [{
            "id": "ws-owner",
            "owner_email": "Owner@Example.com",
        }],
    })

    assert SpeciesAuth()._resolve_workspace_for_email(
        client, "owner@example.com", "auth-user-1"
    ) == ("ws-owner", "owner")


def test_non_owner_keeps_authoritative_membership_role():
    client = FakeSupabase({
        "workspace_members": [{
            "workspace_id": "ws-member",
            "role": "viewer",
            "accepted_at": "2026-11-01T00:00:00Z",
        }],
        "workspaces": [{
            "id": "ws-member",
            "owner_email": "different-owner@example.com",
        }],
    })

    assert SpeciesAuth()._resolve_workspace_for_email(
        client, "member@example.com", "auth-user-2"
    ) == ("ws-member", "viewer")


def test_explicitly_requested_owned_workspace_overrides_stale_membership():
    client = FakeSupabase({
        "workspace_members": [{
            "workspace_id": "ws-selected",
            "role": "viewer",
            "accepted_at": "2026-11-01T00:00:00Z",
        }],
        "workspaces": [{
            "id": "ws-selected",
            "owner_email": "owner@example.com",
        }],
    })

    assert SpeciesAuth()._resolve_workspace_for_email(
        client, "owner@example.com", "auth-user-3", "ws-selected"
    ) == ("ws-selected", "owner")

def _jwt_with_claims(claims):
    import base64
    import json

    encoded = base64.urlsafe_b64encode(
        json.dumps(claims, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return "eyJhbGciOiJub25lIn0." + encoded + ".signature"


def test_supabase_auth_identity_uses_validated_session_and_server_app_metadata():
    user = SimpleNamespace(
        email="owner@example.com",
        id="auth-user-10",
        app_metadata={"tenant_id": "org-tenant-10"},
        user_metadata={"tenant_id": "user-controlled-tenant"},
    )
    client = FakeSupabase({
        "workspace_members": [{
            "workspace_id": "ws-10",
            "role": "owner",
            "accepted_at": "2026-11-01T00:00:00Z",
        }],
        "workspaces": [{
            "id": "ws-10",
            "owner_email": "owner@example.com",
        }],
    })
    client.auth = SimpleNamespace(
        get_user=lambda token: SimpleNamespace(user=user)
    )
    token = _jwt_with_claims({
        "sub": "auth-user-10",
        "session_id": "supabase-session-10",
        "exp": 4102444800,
    })

    identity = SpeciesAuth()._validate_supabase_jwt(token, client)

    assert identity.valid is True
    assert identity.workspace_id == "ws-10"
    assert identity.tenant_id == "org-tenant-10"
    assert identity.session_id == "supabase-session-10"


def test_supabase_auth_identity_does_not_trust_user_metadata_for_tenant():
    user = SimpleNamespace(
        email="member@example.com",
        id="auth-user-11",
        app_metadata={},
        user_metadata={"tenant_id": "attacker-selected-tenant"},
    )
    client = FakeSupabase({
        "workspace_members": [{
            "workspace_id": "ws-11",
            "role": "owner",
            "accepted_at": "2026-11-01T00:00:00Z",
        }],
        "workspaces": [{
            "id": "ws-11",
            "owner_email": "member@example.com",
        }],
    })
    client.auth = SimpleNamespace(
        get_user=lambda token: SimpleNamespace(user=user)
    )
    token = _jwt_with_claims({
        "sub": "auth-user-11",
        "session_id": "supabase-session-11",
        "exp": 4102444800,
    })

    identity = SpeciesAuth()._validate_supabase_jwt(token, client)

    assert identity.valid is True
    assert identity.tenant_id == "workspace:ws-11"
    assert identity.tenant_id != "attacker-selected-tenant"
    assert identity.session_id == "supabase-session-11"


def test_supabase_session_claim_subject_must_match_validated_user():
    token = _jwt_with_claims({
        "sub": "different-user",
        "session_id": "supabase-session-12",
        "exp": 4102444800,
    })

    assert SpeciesAuth._verified_supabase_session_claims(
        token, "auth-user-12"
    ) == {}

