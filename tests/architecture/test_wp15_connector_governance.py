"""WP-13 connector governance tests."""
from __future__ import annotations

import hashlib

import pytest

from services.business_integration_platform import (
    AutonomyMode,
    ConnectionState,
    ConnectorContract,
    IntegrationConnection,
)
from services.director.connector_governance import (
    ConnectorGovernance,
    ConnectorGovernanceError,
    ConnectorInvocation,
)


def _contract(**overrides):
    values = {
        "connector_key": "facebook",
        "provider": "facebook",
        "version": "1.0.0",
        "capabilities": ("publish", "lookup", "delete"),
        "outbound_actions": ("publish", "delete"),
        "risk_by_action": {"publish": "medium", "delete": "high"},
        "certified": True,
    }
    values.update(overrides)
    return ConnectorContract(**values)


def _connection(**overrides):
    values = {
        "workspace_id": "ws-1",
        "connector_key": "facebook",
        "state": ConnectionState.EXECUTION_ENABLED,
        "granted_capabilities": ("publish", "lookup", "delete"),
        "autonomy_mode": AutonomyMode.EXECUTE,
        "connection_id": "conn-1",
    }
    values.update(overrides)
    return IntegrationConnection(**values)


def _invocation(**overrides):
    values = {
        "invocation_id": "inv-1",
        "workspace_id": "ws-1",
        "connector_key": "facebook",
        "action": "publish",
        "requested_by": "operator-1",
        "idempotency_key": "idem-1",
        "payload_hash": "sha256:" + hashlib.sha256(b"payload").hexdigest(),
        "risk": "medium",
    }
    values.update(overrides)
    return ConnectorInvocation(**values)


def _governance():
    governance = ConnectorGovernance()
    governance.register(_contract(), _connection())
    return governance


def test_unknown_connector_is_denied():
    governance = ConnectorGovernance()

    decision = governance.authorize(_invocation())

    assert decision.allowed is False
    assert decision.reason == "connector_unknown"


def test_wrong_workspace_is_denied():
    governance = _governance()

    decision = governance.authorize(_invocation(workspace_id="ws-2"))

    assert decision.allowed is False
    assert decision.reason == "connector_not_registered_for_workspace"


def test_undeclared_action_and_ungranted_capability_are_denied():
    governance = _governance()

    undeclared = governance.authorize(_invocation(action="edit"))
    restricted = ConnectorGovernance()
    restricted.register(
        _contract(),
        _connection(granted_capabilities=("lookup",)),
    )
    ungranted = restricted.authorize(
        _invocation(
            invocation_id="inv-2",
            idempotency_key="idem-2",
        )
    )

    assert undeclared.reason == "connector_action_not_declared"
    assert ungranted.reason == "connector_capability_not_granted"


def test_high_risk_action_requires_approval():
    governance = _governance()
    denied = governance.authorize(_invocation(action="delete"))
    allowed = governance.authorize(
        _invocation(
            invocation_id="inv-2",
            action="delete",
            idempotency_key="idem-2",
            approval_ids=("approval-1",),
        )
    )

    assert denied.allowed is False
    assert denied.requires_approval is True
    assert allowed.allowed is True
    assert allowed.to_dict()["execution_authority_granted"] is False


def test_uncertified_execution_is_denied():
    governance = ConnectorGovernance()

    with pytest.raises(ConnectorGovernanceError, match="connector_execution_requires_certification"):
        governance.register(_contract(certified=False), _connection())


def test_suspended_connection_is_denied():
    governance = ConnectorGovernance()
    governance.register(
        _contract(),
        _connection(state=ConnectionState.SUSPENDED, autonomy_mode=AutonomyMode.OBSERVE),
    )

    decision = governance.authorize(_invocation())

    assert decision.allowed is False
    assert decision.reason == "connector_connection_not_usable"


def test_idempotent_replay_is_reported():
    governance = _governance()
    first = governance.authorize(_invocation())
    second = governance.authorize(_invocation())

    assert first.allowed is True
    assert second.allowed is True
    assert second.reason == "connector_idempotent_replay"


def test_uncertain_outcome_requires_reconciliation():
    governance = _governance()
    decision = governance.record_outcome(_invocation(), status="uncertain")

    assert decision.requires_reconciliation is True
    assert decision.to_dict()["execution_authority_granted"] is False


def test_revoke_blocks_future_actions():
    governance = _governance()
    governance.revoke("ws-1", "facebook")

    decision = governance.authorize(_invocation())

    assert decision.allowed is False
    assert decision.reason == "connector_connection_not_usable"


def test_workspace_rebinding_is_denied():
    governance = ConnectorGovernance()
    governance.register(_contract(), _connection())

    with pytest.raises(ConnectorGovernanceError, match="connector_workspace_rebinding_denied"):
        governance.register(
            _contract(),
            _connection(connection_id="conn-2"),
        )
