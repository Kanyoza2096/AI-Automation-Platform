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
    DecisionGateConnectorApprovalAuthority,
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
        "brand_id": "brand-wp15",
        "social_account_id": "social-wp15",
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
        "brand_id": "brand-wp15",
        "social_account_id": "social-wp15",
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



def test_connector_high_risk_approval_is_revalidated_from_consumed_decision_gate_record():
    from core.decision_gate import DecisionSource

    decision = SimpleNamespace(
        approved=True,
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="workspace-wp15",
        action_name="facebook_delete",
        metadata={
            "consumption_key": "act-wp15",
            "consumed_workspace_id": "workspace-wp15",
            "consumed_action": "facebook_delete",
            "decision_binding": {
                "kind": "director_handoff",
                "action_name": "facebook_delete",
                "workspace_id": "workspace-wp15",
                "director_approval_id": "director-approval-wp15",
                "approved_by": "verified-owner",
            },
        },
    )

    class Gate:
        def get(self, decision_id, *, fresh=False):
            assert fresh is True
            return decision if decision_id == "decision-wp15" else None

    invocation = ConnectorInvocation(
        invocation_id="act-wp15",
        workspace_id="workspace-wp15",
        connector_key="facebook",
        action="delete",
        requested_by="authenticated-operator",
        idempotency_key="wp15-delete",
        payload_hash="sha256:" + ("b" * 64),
        risk="high",
        approval_ids=("decision-wp15",),
        decision_action="facebook_delete",
    )
    authority = DecisionGateConnectorApprovalAuthority(Gate(), invocation)

    approval = authority.get("decision-wp15")

    assert approval is not None
    assert approval.workspace_id == invocation.workspace_id
    assert approval.subject_id == invocation.invocation_id
    assert approval.approved_by == "verified-owner"
    assert approval.decision_gate_verified is True


def test_connector_high_risk_approval_rejects_decision_consumed_for_another_intent():
    from core.decision_gate import DecisionSource

    decision = SimpleNamespace(
        approved=True,
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="workspace-wp15",
        action_name="facebook_delete",
        metadata={
            "consumption_key": "another-intent",
            "consumed_workspace_id": "workspace-wp15",
            "consumed_action": "facebook_delete",
            "decision_binding": {
                "kind": "director_handoff",
                "action_name": "facebook_delete",
                "workspace_id": "workspace-wp15",
                "director_approval_id": "director-approval-wp15",
                "approved_by": "verified-owner",
            },
        },
    )

    class Gate:
        def get(self, _decision_id, *, fresh=False):
            return decision

    invocation = ConnectorInvocation(
        invocation_id="act-wp15",
        workspace_id="workspace-wp15",
        connector_key="facebook",
        action="delete",
        requested_by="authenticated-operator",
        idempotency_key="wp15-delete",
        payload_hash="sha256:" + ("b" * 64),
        risk="high",
        approval_ids=("decision-wp15",),
        decision_action="facebook_delete",
    )

    assert DecisionGateConnectorApprovalAuthority(Gate(), invocation).get("decision-wp15") is None



def test_database_resolver_uses_consumed_decision_gate_approval_for_high_risk_action():
    from core.decision_gate import DecisionSource

    db = _db()
    db.rows["integration_connections"]["granted_capabilities"] = ["delete"]
    db.rows["connector_certification_registry"]["connector_version"] = "v1"
    contract = ConnectorContract(
        connector_key="facebook",
        provider="meta",
        version="v1",
        capabilities=("delete",),
        outbound_actions=("delete",),
        risk_by_action={"delete": "high"},
        certified=False,
    )
    decision = SimpleNamespace(
        approved=True,
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="workspace-wp15",
        action_name="facebook_delete",
        metadata={
            "consumption_key": "act-delete",
            "consumed_workspace_id": "workspace-wp15",
            "consumed_action": "facebook_delete",
            "decision_binding": {
                "kind": "director_handoff",
                "action_name": "facebook_delete",
                "workspace_id": "workspace-wp15",
                "director_approval_id": "director-approval-wp15",
                "approved_by": "verified-owner",
            },
        },
    )

    class Gate:
        def get(self, decision_id, *, fresh=False):
            assert fresh is True
            return decision if decision_id == "decision-delete" else None

    invocation = ConnectorInvocation(
        invocation_id="act-delete",
        workspace_id="workspace-wp15",
        connector_key="facebook",
        action="delete",
        requested_by="authenticated-operator",
        idempotency_key="delete-idem",
        payload_hash="sha256:" + ("c" * 64),
        risk="high",
        approval_ids=("decision-delete",),
        decision_action="facebook_delete",
    )
    resolver = DatabaseConnectorPolicyResolver(
        db, contract_catalog={"facebook": contract}, decision_gate=Gate()
    )

    result = resolver(invocation)

    assert result.allowed is True
    assert result.execution_authority_granted is False



def test_database_resolver_binds_invocation_to_exact_social_account():
    resolver = DatabaseConnectorPolicyResolver(
        _db(), contract_catalog={"facebook": _contract()}
    )
    invocation = ConnectorInvocation(
        invocation_id="act-resource",
        workspace_id="workspace-wp15",
        connector_key="facebook",
        action="publish",
        requested_by="operator-1",
        idempotency_key="resource-idem",
        payload_hash="sha256:" + ("d" * 64),
        risk="medium",
        resource_id="social-wp15",
    )

    assert resolver(invocation).allowed is True

    wrong_resource = ConnectorInvocation(
        invocation_id="act-resource-other",
        workspace_id="workspace-wp15",
        connector_key="facebook",
        action="publish",
        requested_by="operator-1",
        idempotency_key="resource-idem-other",
        payload_hash="sha256:" + ("e" * 64),
        risk="medium",
        resource_id="social-other",
    )
    decision = resolver(wrong_resource)
    assert decision.allowed is False
    assert decision.reason == "connector_resource_binding_mismatch"



def test_database_resolver_rejects_certification_bound_to_another_resource():
    db = _db()
    db.rows["connector_certification_registry"]["social_account_id"] = "social-other"
    resolver = DatabaseConnectorPolicyResolver(
        db, contract_catalog={"facebook": _contract()}
    )
    invocation = ConnectorInvocation(
        invocation_id="act-cert-resource",
        workspace_id="workspace-wp15",
        connector_key="facebook",
        action="publish",
        requested_by="operator-1",
        idempotency_key="cert-resource-idem",
        payload_hash="sha256:" + ("f" * 64),
        risk="medium",
        resource_id="social-wp15",
    )

    decision = resolver(invocation)

    assert decision.allowed is False
    assert decision.reason == "connector_certification_resource_binding_mismatch"
