from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.director_workload_identity import (
    VerifiedWorkloadPrincipal,
    WorkloadGrant,
    WorkloadIdentityError,
    WorkloadKeyUnavailable,
    public_jwk_thumbprint,
)
from services.director_workload_runtime import (
    DIRECTOR_SIGNING_KEY_ID,
    DirectorWorkloadRequestAuthenticator,
    PostgresDirectorWorkloadGrantResolver,
    VaultDirectorWorkloadKeyProvider,
)
from services.v71_1_agent_identity import AgentIdentity, AgentStatus
from services.v71_2_agent_capability_permissions import (
    AgentCapabilityPermission,
    PermissionEffect,
)


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


class _Cursor:
    def __init__(self, value):
        self.value = value
        self.query = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, query, params):
        self.query = (query, params)

    def fetchone(self):
        return (self.value,)


class _Connection:
    def __init__(self, value):
        self.cursor_instance = _Cursor(value)
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def close(self):
        self.closed = True


def test_vault_key_provider_uses_restricted_function_and_derives_public_key():
    private = Ed25519PrivateKey.generate()
    raw = private.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    encoded = _b64u(raw)
    connection = _Connection(encoded)
    provider = VaultDirectorWorkloadKeyProvider(
        "postgresql://restricted",
        connection_factory=lambda: connection,
        cache_seconds=0,
    )

    signing_key = provider.signing_key(DIRECTOR_SIGNING_KEY_ID)
    verification_key = provider.verification_key(DIRECTOR_SIGNING_KEY_ID)

    assert signing_key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    ) == raw
    assert verification_key.public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    ) == private.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    assert connection.cursor_instance.query[0].endswith("kdo_director_signing_key(%s)")
    assert connection.cursor_instance.query[1] == (DIRECTOR_SIGNING_KEY_ID,)
    assert connection.closed


def test_vault_key_provider_fails_closed_without_dedicated_database_url(monkeypatch):
    monkeypatch.delenv("KDO_DIRECTOR_SIGNER_DATABASE_URL", raising=False)
    with pytest.raises(WorkloadKeyUnavailable):
        VaultDirectorWorkloadKeyProvider()


def test_vault_key_provider_rejects_unknown_key_id_without_connecting():
    called = []
    provider = VaultDirectorWorkloadKeyProvider(
        "postgresql://restricted",
        connection_factory=lambda: called.append(True),
    )
    with pytest.raises(WorkloadKeyUnavailable):
        provider.signing_key("unexpected-key")
    assert called == []


class _Repository:
    def __init__(self, records):
        self.records = records

    def get_workload_grant_records(self, **_):
        return self.records


def _valid_records(*, deny=False):
    now = datetime.now(timezone.utc)
    private = Ed25519PrivateKey.generate()
    public_raw = private.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": _b64u(public_raw)}
    thumbprint = public_jwk_thumbprint(jwk)
    identity = AgentIdentity(
        agent_id="director-test",
        workspace_id="workspace-test",
        name="Director workload test",
        purpose="Exercise bounded workload grants",
        agent_class="director",
        status=AgentStatus.ACTIVE,
        declared_capabilities=("director:read",),
    )
    identity = AgentIdentity(
        **{**identity.__dict__, "identity_fingerprint": identity.fingerprint()}
    )
    permission = AgentCapabilityPermission(
        permission_id="perm-read",
        workspace_id="workspace-test",
        agent_id="director-test",
        capability="director:read",
        effect=PermissionEffect.ALLOW,
        scope={"environment": "production"},
    )
    permission = AgentCapabilityPermission(
        **{**permission.__dict__, "permission_fingerprint": permission.fingerprint()}
    )
    permissions = [{
        "permission_id": permission.permission_id,
        "workspace_id": permission.workspace_id,
        "agent_id": permission.agent_id,
        "capability": permission.capability,
        "effect": permission.effect.value,
        "scope_json": json.dumps(dict(permission.scope)),
        "version": permission.version,
        "permission_fingerprint": permission.permission_fingerprint,
    }]
    if deny:
        denied = AgentCapabilityPermission(
            permission_id="perm-deny-read",
            workspace_id="workspace-test",
            agent_id="director-test",
            capability="director:read",
            effect=PermissionEffect.DENY,
            scope={"environment": "production"},
        )
        denied = AgentCapabilityPermission(
            **{**denied.__dict__, "permission_fingerprint": denied.fingerprint()}
        )
        permissions.append({
            "permission_id": denied.permission_id,
            "workspace_id": denied.workspace_id,
            "agent_id": denied.agent_id,
            "capability": denied.capability,
            "effect": denied.effect.value,
            "scope_json": json.dumps(dict(denied.scope)),
            "version": denied.version,
            "permission_fingerprint": denied.permission_fingerprint,
        })
    return {
        "identity": {
            "workspace_id": identity.workspace_id,
            "agent_id": identity.agent_id,
            "name": identity.name,
            "purpose": identity.purpose,
            "agent_class": identity.agent_class,
            "version": identity.version,
            "status": identity.status.value,
            "declared_capabilities": list(identity.declared_capabilities),
            "metadata": dict(identity.metadata),
            "identity_fingerprint": identity.identity_fingerprint,
        },
        "key": {
            "workspace_id": "workspace-test",
            "agent_id": "director-test",
            "key_id": "key-test",
            "key_thumbprint": thumbprint,
            "public_jwk": jwk,
            "status": "active",
            "valid_from": now - timedelta(minutes=1),
            "expires_at": now + timedelta(hours=1),
        },
        "sessions": [{
            "workspace_id": "workspace-test",
            "agent_id": "director-test",
            "session_id": "session-test",
            "key_thumbprint": thumbprint,
            "environment": "production",
            "status": "active",
            "valid_from": now - timedelta(minutes=1),
            "expires_at": now + timedelta(minutes=30),
        }],
        "permissions": permissions,
    }, thumbprint


def test_grant_resolver_intersects_identity_key_session_and_allow_permission():
    records, thumbprint = _valid_records()
    resolver = PostgresDirectorWorkloadGrantResolver(_Repository(records))

    grant = resolver.resolve_active_grant(
        workspace_id="workspace-test",
        agent_id="director-test",
        key_thumbprint=thumbprint,
    )

    assert grant is not None
    assert grant.granted_scopes == frozenset({"director:read"})
    assert grant.environment == "production"
    assert grant.session_id == "session-test"


def test_grant_resolver_accepts_non_expiring_registered_public_key():
    records, thumbprint = _valid_records()
    records["key"]["expires_at"] = None
    resolver = PostgresDirectorWorkloadGrantResolver(_Repository(records))

    grant = resolver.resolve_active_grant(
        workspace_id="workspace-test",
        agent_id="director-test",
        key_thumbprint=thumbprint,
    )

    assert grant is not None
    assert grant.granted_scopes == frozenset({"director:read"})


def test_grant_resolver_explicit_deny_overrides_allow():
    records, thumbprint = _valid_records(deny=True)
    resolver = PostgresDirectorWorkloadGrantResolver(_Repository(records))

    grant = resolver.resolve_active_grant(
        workspace_id="workspace-test",
        agent_id="director-test",
        key_thumbprint=thumbprint,
    )

    assert grant is None


def test_grant_resolver_rejects_tampered_identity_and_ambiguous_sessions():
    records, thumbprint = _valid_records()
    records["identity"]["name"] = "tampered"
    resolver = PostgresDirectorWorkloadGrantResolver(_Repository(records))
    assert resolver.resolve_active_grant(
        workspace_id="workspace-test",
        agent_id="director-test",
        key_thumbprint=thumbprint,
    ) is None

    records, thumbprint = _valid_records()
    records["sessions"].append(dict(records["sessions"][0], session_id="session-2"))
    resolver = PostgresDirectorWorkloadGrantResolver(_Repository(records))
    assert resolver.resolve_active_grant(
        workspace_id="workspace-test",
        agent_id="director-test",
        key_thumbprint=thumbprint,
    ) is None


class _TokenVerifier:
    def __init__(self, principal):
        self.principal = principal

    def verify(self, token):
        assert token == "access-token"
        return self.principal


class _GrantResolver:
    def __init__(self, grant):
        self.grant = grant

    def resolve_active_grant(self, **_):
        return self.grant


class _DpopVerifier:
    def __init__(self):
        self.calls = []

    def verify(self, **kwargs):
        self.calls.append(kwargs)


def _request_principal(scopes=frozenset({"director:swarm"})):
    return VerifiedWorkloadPrincipal(
        issuer="kdo-director",
        audience="kdo-director-api",
        subject="agent:director-test",
        agent_id="director-test",
        workspace_id="workspace-test",
        environment="production",
        session_id="session-test",
        scopes=scopes,
        token_id="token-123",
        confirmation_thumbprint="thumbprint-123",
        issued_at=100,
        expires_at=200,
    )


def _request_grant(scopes=frozenset({"director:swarm"})):
    return WorkloadGrant(
        workspace_id="workspace-test",
        agent_id="director-test",
        session_id="session-test",
        environment="production",
        key_thumbprint="thumbprint-123",
        agent_status="active",
        session_status="active",
        granted_scopes=scopes,
    )


def test_request_authenticator_requires_current_exact_workspace_grant_and_dpop():
    principal = _request_principal()
    dpop = _DpopVerifier()
    auth = DirectorWorkloadRequestAuthenticator(
        token_verifier=_TokenVerifier(principal),
        grant_resolver=_GrantResolver(_request_grant()),
        dpop_verifier=dpop,
    )

    result = auth.verify_request(
        access_token="access-token",
        proof="proof",
        method="POST",
        target_uri="https://gateway.example/api/v1/commands/director.mission.runtime.swarm.assess",
        workspace_id="workspace-test",
    )

    assert result == principal
    assert len(dpop.calls) == 1
    assert dpop.calls[0]["method"] == "POST"
    assert dpop.calls[0]["principal"] == principal


def test_request_authenticator_rejects_workspace_or_grant_scope_mismatch_before_dpop():
    principal = _request_principal()
    dpop = _DpopVerifier()
    auth = DirectorWorkloadRequestAuthenticator(
        token_verifier=_TokenVerifier(principal),
        grant_resolver=_GrantResolver(_request_grant(frozenset({"director:read"}))),
        dpop_verifier=dpop,
    )

    with pytest.raises(WorkloadIdentityError):
        auth.verify_request(
            access_token="access-token",
            proof="proof",
            method="POST",
            target_uri="https://gateway.example/api/v1/commands/director.mission.runtime.swarm.assess",
            workspace_id="workspace-test",
        )
    assert dpop.calls == []

    auth = DirectorWorkloadRequestAuthenticator(
        token_verifier=_TokenVerifier(principal),
        grant_resolver=_GrantResolver(_request_grant()),
        dpop_verifier=dpop,
    )
    with pytest.raises(WorkloadIdentityError):
        auth.verify_request(
            access_token="access-token",
            proof="proof",
            method="POST",
            target_uri="https://gateway.example/api/v1/commands/director.mission.runtime.swarm.assess",
            workspace_id="another-workspace",
        )
    assert dpop.calls == []
