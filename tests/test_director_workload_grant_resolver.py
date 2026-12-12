from __future__ import annotations

from datetime import datetime, timezone
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.director_workload_grant_resolver import PostgresDirectorWorkloadGrantResolver
from core.director_workload_identity import public_jwk_thumbprint
from services.v71_1_agent_identity import AgentIdentity, AgentStatus
from services.v71_2_agent_capability_permissions import AgentCapabilityPermission, PermissionEffect


NOW = 1_800_000_000


def _jwk():
    key = Ed25519PrivateKey.generate().public_key()
    raw = key.public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
    import base64
    return {"kty": "OKP", "crv": "Ed25519", "x": base64.urlsafe_b64encode(raw).rstrip(b"=").decode()}


def _identity(status=AgentStatus.ACTIVE):
    identity = AgentIdentity(
        agent_id="agent-a", workspace_id="workspace-a", name="Director",
        purpose="Governed Director", agent_class="director", status=status,
        declared_capabilities=("director:read", "director:dispatch"),
        metadata={},
    )
    return AgentIdentity(**{**identity.__dict__, "identity_fingerprint": identity.fingerprint()})


def _permission(pid, capability, effect=PermissionEffect.ALLOW, scope=None):
    item = AgentCapabilityPermission(
        permission_id=pid, workspace_id="workspace-a", agent_id="agent-a",
        capability=capability, effect=effect, scope={"environment": "staging"} if scope is None else scope,
    )
    return AgentCapabilityPermission(**{**item.__dict__, "permission_fingerprint": item.fingerprint()})


class FakeRepository:
    def __init__(self, state=None, error=None):
        self.state = state or {}
        self.error = error
        self.calls = []

    def get_workload_grant_records(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.state


@pytest.fixture
def valid_state():
    jwk = _jwk()
    thumbprint = public_jwk_thumbprint(jwk)
    return {
        "identity": {
            "workspace_id": "workspace-a", "agent_id": "agent-a", "name": "Director",
            "purpose": "Governed Director", "agent_class": "director", "version": "1",
            "status": "active", "declared_capabilities": ["director:read", "director:dispatch"],
            "metadata": {}, "identity_fingerprint": _identity().identity_fingerprint,
        },
        "key": {
            "workspace_id": "workspace-a", "agent_id": "agent-a", "key_id": "key-a",
            "key_thumbprint": thumbprint, "public_jwk": jwk, "status": "active",
            "valid_from": datetime.fromtimestamp(NOW - 10, tz=timezone.utc),
            "expires_at": datetime.fromtimestamp(NOW + 600, tz=timezone.utc),
        },
        "sessions": [{
            "workspace_id": "workspace-a", "agent_id": "agent-a", "session_id": "session-a",
            "key_thumbprint": thumbprint, "environment": "staging", "status": "active",
            "valid_from": datetime.fromtimestamp(NOW - 10, tz=timezone.utc),
            "expires_at": datetime.fromtimestamp(NOW + 300, tz=timezone.utc),
        }],
        "permissions": [
            {
                "permission_id": p.permission_id, "workspace_id": p.workspace_id,
                "agent_id": p.agent_id, "capability": p.capability, "effect": p.effect.value,
                "scope_json": dict(p.scope), "version": p.version,
                "permission_fingerprint": p.permission_fingerprint,
            }
            for p in (_permission("read", "director:read"), _permission("dispatch", "director:dispatch"))
        ],
    }


def _resolver(state, error=None):
    repo = FakeRepository(state, error)
    return PostgresDirectorWorkloadGrantResolver(repo, clock=lambda: NOW), repo


def test_non_expiring_registered_key_resolves_until_revoked(valid_state):
    valid_state["key"]["expires_at"] = None
    resolver, _ = _resolver(valid_state)
    grant = resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    )
    assert grant is not None
    assert grant.granted_scopes == frozenset({"director:read", "director:dispatch"})


def test_resolves_only_current_v71_permissions_for_exact_workspace_agent_and_key(valid_state):
    thumbprint = valid_state["key"]["key_thumbprint"]
    resolver, repo = _resolver(valid_state)
    grant = resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a", key_thumbprint=thumbprint
    )
    assert grant is not None
    assert grant.workspace_id == "workspace-a"
    assert grant.agent_id == "agent-a"
    assert grant.session_id == "session-a"
    assert grant.environment == "staging"
    assert grant.granted_scopes == frozenset({"director:read", "director:dispatch"})
    assert repo.calls == [{
        "workspace_id": "workspace-a", "agent_id": "agent-a", "key_thumbprint": thumbprint
    }]


@pytest.mark.parametrize("field,value", [
    ("status", "revoked"),
    ("expires_at", datetime.fromtimestamp(NOW - 1, tz=timezone.utc)),
    ("valid_from", datetime.fromtimestamp(NOW + 1, tz=timezone.utc)),
])
def test_rejects_revoked_expired_or_not_yet_valid_key(valid_state, field, value):
    valid_state["key"][field] = value
    if field == "status":
        valid_state["key"]["revoked_at"] = datetime.fromtimestamp(NOW, tz=timezone.utc)
    resolver, _ = _resolver(valid_state)
    assert resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    ) is None


@pytest.mark.parametrize("field,value", [
    ("status", "revoked"),
    ("expires_at", datetime.fromtimestamp(NOW - 1, tz=timezone.utc)),
    ("valid_from", datetime.fromtimestamp(NOW + 1, tz=timezone.utc)),
])
def test_rejects_revoked_expired_or_not_yet_valid_session(valid_state, field, value):
    valid_state["sessions"][0][field] = value
    resolver, _ = _resolver(valid_state)
    assert resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    ) is None


@pytest.mark.parametrize("status", ["proposed", "suspended", "retired"])
def test_rejects_non_active_agent(valid_state, status):
    identity = _identity(AgentStatus(status))
    valid_state["identity"]["status"] = status
    valid_state["identity"]["identity_fingerprint"] = identity.identity_fingerprint
    resolver, _ = _resolver(valid_state)
    assert resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    ) is None


def test_rejects_identity_fingerprint_tampering(valid_state):
    valid_state["identity"]["name"] = "Changed"
    resolver, _ = _resolver(valid_state)
    assert resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    ) is None


def test_rejects_key_thumbprint_or_workspace_mismatch(valid_state):
    resolver, _ = _resolver(valid_state)
    assert resolver.resolve_active_grant(
        workspace_id="workspace-b", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    ) is None
    assert resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a", key_thumbprint="wrong",
    ) is None


def test_explicit_deny_overrides_allow(valid_state):
    deny = _permission("deny-read", "director:read", PermissionEffect.DENY, {"environment": "staging"})
    valid_state["permissions"].append({
        "permission_id": deny.permission_id, "workspace_id": deny.workspace_id,
        "agent_id": deny.agent_id, "capability": deny.capability, "effect": deny.effect.value,
        "scope_json": dict(deny.scope), "version": deny.version,
        "permission_fingerprint": deny.permission_fingerprint,
    })
    resolver, _ = _resolver(valid_state)
    grant = resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    )
    assert grant.granted_scopes == frozenset({"director:dispatch"})


def test_requires_explicit_environment_scoped_allow(valid_state):
    allow = _permission("read-global", "director:read", scope={})
    valid_state["permissions"][0]["permission_id"] = allow.permission_id
    valid_state["permissions"][0]["scope_json"] = {}
    valid_state["permissions"][0]["permission_fingerprint"] = allow.permission_fingerprint
    resolver, _ = _resolver(valid_state)
    grant = resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    )
    assert grant.granted_scopes == frozenset({"director:dispatch"})


def test_declared_capability_without_permission_does_not_grant_scope(valid_state):
    valid_state["permissions"] = []
    resolver, _ = _resolver(valid_state)
    grant = resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    )
    assert grant.granted_scopes == frozenset()


def test_ambiguous_multiple_active_sessions_fail_closed(valid_state):
    valid_state["sessions"].append(dict(valid_state["sessions"][0], session_id="session-b"))
    resolver, _ = _resolver(valid_state)
    assert resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    ) is None


def test_registry_unavailable_raises_instead_of_using_cached_or_memory_state(valid_state):
    resolver, _ = _resolver(valid_state, error=RuntimeError("database offline"))
    with pytest.raises(RuntimeError, match="grant resolution unavailable"):
        resolver.resolve_active_grant(
            workspace_id="workspace-a", agent_id="agent-a",
            key_thumbprint=valid_state["key"]["key_thumbprint"],
        )


def test_permission_fingerprint_tampering_fails_closed(valid_state):
    valid_state["permissions"][0]["scope_json"] = {"environment": "production"}
    resolver, _ = _resolver(valid_state)
    assert resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    ) is None

# Grant tests intentionally require live, environment-scoped V71.2 ALLOW records.



def test_resolver_grants_advisory_swarm_only_with_explicit_declared_allow_permission(valid_state):
    state = json.loads(json.dumps(valid_state, default=str))
    identity = AgentIdentity(
        agent_id="agent-a",
        workspace_id="workspace-a",
        name="Director",
        purpose="Governed Director",
        agent_class="director",
        status=AgentStatus.ACTIVE,
        declared_capabilities=("director:read", "director:dispatch", "director:swarm"),
        metadata={},
    )
    identity = AgentIdentity(**{
        **identity.__dict__,
        "identity_fingerprint": identity.fingerprint(),
    })
    state["identity"]["declared_capabilities"] = list(identity.declared_capabilities)
    state["identity"]["identity_fingerprint"] = identity.identity_fingerprint
    permission = _permission("swarm", "director:swarm", PermissionEffect.ALLOW)
    state["permissions"].append({
        "permission_id": permission.permission_id,
        "workspace_id": permission.workspace_id,
        "agent_id": permission.agent_id,
        "capability": permission.capability,
        "effect": permission.effect.value,
        "scope_json": dict(permission.scope),
        "version": permission.version,
        "permission_fingerprint": permission.permission_fingerprint,
    })
    resolver, _ = _resolver(state)
    grant = resolver.resolve_active_grant(
        workspace_id="workspace-a",
        agent_id="agent-a",
        key_thumbprint=state["key"]["key_thumbprint"],
    )
    assert grant is not None
    assert "director:swarm" in grant.granted_scopes


def test_engineering_worker_resolves_only_its_build_capability(valid_state):
    identity = AgentIdentity(
        agent_id="agent-a", workspace_id="workspace-a", name="Engineering Worker",
        purpose="Dedicated build worker", agent_class="engineering_worker",
        status=AgentStatus.ACTIVE, declared_capabilities=("engineering:execute_build",),
        metadata={"worker_id": "kdo-engineering-worker-primary-01"},
    )
    identity = AgentIdentity(**{
        **identity.__dict__, "identity_fingerprint": identity.fingerprint()
    })
    valid_state["identity"].update({
        "name": identity.name, "purpose": identity.purpose,
        "agent_class": identity.agent_class,
        "declared_capabilities": ["engineering:execute_build"],
        "metadata": dict(identity.metadata),
        "identity_fingerprint": identity.identity_fingerprint,
    })
    permission = _permission("build", "engineering:execute_build")
    valid_state["permissions"] = [{
        "permission_id": permission.permission_id, "workspace_id": permission.workspace_id,
        "agent_id": permission.agent_id, "capability": permission.capability,
        "effect": permission.effect.value, "scope_json": dict(permission.scope),
        "version": permission.version, "permission_fingerprint": permission.permission_fingerprint,
    }]
    resolver, _ = _resolver(valid_state)
    grant = resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    )
    assert grant is not None
    assert grant.granted_scopes == frozenset({"engineering:execute_build"})


def test_engineering_worker_rejects_director_capability(valid_state):
    identity = AgentIdentity(
        agent_id="agent-a", workspace_id="workspace-a", name="Engineering Worker",
        purpose="Dedicated build worker", agent_class="engineering_worker",
        status=AgentStatus.ACTIVE, declared_capabilities=("engineering:execute_build",),
        metadata={"worker_id": "kdo-engineering-worker-primary-01"},
    )
    identity = AgentIdentity(**{
        **identity.__dict__, "identity_fingerprint": identity.fingerprint()
    })
    valid_state["identity"].update({
        "name": identity.name, "purpose": identity.purpose,
        "agent_class": identity.agent_class,
        "declared_capabilities": ["engineering:execute_build"],
        "metadata": dict(identity.metadata),
        "identity_fingerprint": identity.identity_fingerprint,
    })
    permission = _permission("director", "director:dispatch")
    valid_state["permissions"] = [{
        "permission_id": permission.permission_id, "workspace_id": permission.workspace_id,
        "agent_id": permission.agent_id, "capability": permission.capability,
        "effect": permission.effect.value, "scope_json": dict(permission.scope),
        "version": permission.version, "permission_fingerprint": permission.permission_fingerprint,
    }]
    resolver, _ = _resolver(valid_state)
    assert resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    ) is None


def test_rejects_key_with_revocation_timestamp_even_if_status_remains_active(valid_state):
    valid_state["key"]["revoked_at"] = datetime.fromtimestamp(NOW, tz=timezone.utc)
    resolver, _ = _resolver(valid_state)
    assert resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    ) is None


def test_rejects_session_with_revocation_timestamp_even_if_status_remains_active(valid_state):
    valid_state["sessions"][0]["revoked_at"] = datetime.fromtimestamp(NOW, tz=timezone.utc)
    resolver, _ = _resolver(valid_state)
    assert resolver.resolve_active_grant(
        workspace_id="workspace-a", agent_id="agent-a",
        key_thumbprint=valid_state["key"]["key_thumbprint"],
    ) is None
