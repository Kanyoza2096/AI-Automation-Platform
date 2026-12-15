"""Database-backed WP15 connector policy resolution tests."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from services.business_integration_platform import (
    AutonomyMode,
    ConnectionState,
    ConnectorContract,
)
from services.director.connector_governance import (
    ConnectorInvocation,
    DatabaseConnectorPolicyResolver,
)


class _Query:
    def __init__(self, row):
        self.row = row
        self.filters = {}

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def maybe_single(self):
        return self

    def execute(self):
        if self.row and all(self.row.get(key) == value for key, value in self.filters.items()):
            return SimpleNamespace(data=dict(self.row))
        return SimpleNamespace(data=None)


class _DB:
    def __init__(self, connection, certification):
        self.rows = {
            "integration_connections": connection,
            "connector_certification_registry": certification,
        }

    def table(self, name):
        return _Query(self.rows.get(name))


def _contract():
    return ConnectorContract(
        connector_key="facebook",
        provider="meta",
        version="v1",
        capabilities=("publish",),
        outbound_actions=("publish",),
        risk_by_action={"publish": "medium"},
        certified=False,
    )


def _invocation():
    return ConnectorInvocation(
        invocation_id="act-wp15",
        workspace_id="workspace-wp15",
        connector_key="facebook",
        action="publish",
        requested_by="operator-1",
        idempotency_key="wp15-idem",
        payload_hash="sha256:" + ("a" * 64),
        risk="medium",
    )


def _db(*, live=True, state="execution_enabled"):
    connection = {
        "id": "conn-wp15",
        "workspace_id": "workspace-wp15",
        "connector_key": "facebook",
        "state": state,
        "granted_capabilities": ["publish"],
        "autonomy_mode": "execute" if state == "execution_enabled" else "observe",
    }
    certification = {
        "workspace_id": "workspace-wp15",
        "connection_id": "conn-wp15",
        "connector_key": "facebook",
        "connector_version": "v1",
        "registry_state": "active",
        "certification_version": "v1",
        "certification_status": "pass",
        "certification_fingerprint": "a" * 64,
        "live_provider_verified": live,
        "certified_at": datetime.now(timezone.utc).isoformat(),
        "expires_at": None,
        "evidence_ref": "evidence-wp15",
    }
    return _DB(connection, certification)


def test_database_resolver_reads_live_tenant_connection_and_certification():
    resolver = DatabaseConnectorPolicyResolver(
        _db(), contract_catalog={"facebook": _contract()}
    )

    decision = resolver(_invocation())

    assert decision.allowed is True
    assert decision.authorization_granted is True
    assert decision.execution_authority_granted is False


def test_database_resolver_rejects_certification_without_live_provider_proof():
    resolver = DatabaseConnectorPolicyResolver(
        _db(live=False), contract_catalog={"facebook": _contract()}
    )

    decision = resolver(_invocation())

    assert decision.allowed is False


def test_database_resolver_rejects_connection_from_another_workspace():
    db = _db()
    db.rows["integration_connections"]["workspace_id"] = "workspace-other"
    resolver = DatabaseConnectorPolicyResolver(
        db, contract_catalog={"facebook": _contract()}
    )

    decision = resolver(_invocation())

    assert decision.allowed is False
    assert decision.reason == "connector_not_registered_for_workspace"


def test_database_resolver_rejects_unknown_contract_without_database_lookup():
    resolver = DatabaseConnectorPolicyResolver(_db(), contract_catalog={})

    decision = resolver(_invocation())

    assert decision.allowed is False
    assert decision.reason == "connector_contract_not_configured"
