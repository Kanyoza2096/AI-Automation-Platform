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
from services.director.admission import AdmissionAuthority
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


def _governance(*, authority=None):
    governance = ConnectorGovernance(approval_authority=authority)
    governance.register(_contract(), _connection())
    return governance


def _approval(authority, invocation, **overrides):
    values = {
        "scope": "sensitive_action",
        "workspace_id": invocation.workspace_id,
        "subject_id": invocation.invocation_id,
        "requested_by": invocation.requested_by,
        "approved_by": "approver-1",
        "reason": "high-risk action reviewed",
    }
    values.update(overrides)
    return authority.approve(**values)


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
    authority = AdmissionAuthority()
    governance = _governance(authority=authority)
    denied = governance.authorize(_invocation(action="delete", risk="high"))
    request = _invocation(
        invocation_id="inv-2",
        action="delete",
        idempotency_keyrisk="high",
        idempotency_keyidempotency_key="idem-2",
    )
    approval = _approval(authority, request)
    allowed = governance.authorize(
        _invocation(
            invocation_id="inv-2",
            action="delete",
            idempotency_keyrisk="high",
            idempotency_keyidempotency_key="idem-2",
            approval_ids=(approval.approval_id,),
        )
    )

    assert denied.allowed is False
    assert denied.requires_approval is True
    assert allowed.allowed is True
    assert allowed.authorization_granted is True
    assert allowed.to_dict()["execution_authority_granted"] is False


def test_high_risk_action_rejects_forged_approval():
    governance = _governance(authority=AdmissionAuthority())

    decision = governance.authorize(
        _invocation(
            invocation_id="inv-2",
            action="delete",
            idempotency_keyrisk="high",
            idempotency_keyidempotency_key="idem-2",
            approval_ids=("forged-approval",),
        )
    )

    assert decision.allowed is False
    assert decision.reason == "connector_approval_invalid"


def test_high_risk_action_fails_closed_without_approval_authority():
    governance = _governance()

    decision = governance.authorize(
        _invocation(
            invocation_id="inv-2",
            action="delete",
            idempotency_keyrisk="high",
            idempotency_keyidempotency_key="idem-2",
            approval_ids=("approval-1",),
        )
    )

    assert decision.allowed is False
    assert decision.reason == "connector_approval_authority_unavailable"


def test_revoked_or_expired_approval_is_rejected():
    authority = AdmissionAuthority()
    governance = _governance(authority=authority)
    request = _invocation(
        invocation_id="inv-2",
        action="delete",
        idempotency_keyrisk="high",
        idempotency_keyidempotency_key="idem-2",
    )
    approval = _approval(authority, request, ttl_seconds=60)
    authority.revoke(
        approval_id=approval.approval_id,
        revoked_by="security",
        reason="policy change",
    )

    revoked = governance.authorize(
        _invocation(
            invocation_id="inv-2",
            action="delete",
            idempotency_keyrisk="high",
            idempotency_keyidempotency_key="idem-2",
            approval_ids=(approval.approval_id,),
        )
    )

    assert revoked.allowed is False
    assert revoked.reason == "connector_approval_invalid"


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
    assert first.authorization_granted is True
    assert second.allowed is False
    assert second.reason == "connector_idempotent_replay"
    assert second.replayed is True
    assert second.safe_to_replay is True
    assert second.authorization_granted is False
    assert second.to_dict()["execution_authority_granted"] is False


def test_idempotency_key_reuse_with_different_payload_is_rejected():
    governance = _governance()
    governance.authorize(_invocation())

    conflict = governance.authorize(
        _invocation(
            invocation_id="inv-2",
            payload_hash="sha256:" + hashlib.sha256(b"other").hexdigest(),
        )
    )

    assert conflict.allowed is False
    assert conflict.reason == "connector_idempotency_conflict"


def test_replay_after_revocation_is_not_safe():
    governance = _governance()
    governance.authorize(_invocation())
    governance.revoke("ws-1", "facebook")

    replay = governance.authorize(_invocation())

    assert replay.allowed is False
    assert replay.replayed is True
    assert replay.safe_to_replay is False
    assert replay.reason == "connector_replay_authorization_invalid"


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


def test_high_risk_action_rejects_approval_without_explicit_scope():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    class FakeAuthority:
        def get(self, approval_id):
            return SimpleNamespace(
                workspace_id="ws-1",
                subject_id="inv-2",
                approved_by="approver-1",
                revoked_at=None,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )

    governance = _governance(authority=FakeAuthority())
    decision = governance.authorize(
        _invocation(
            invocation_id="inv-2",
            action="delete",
            idempotency_keyrisk="high",
            idempotency_keyidempotency_key="idem-2",
            approval_ids=("approval-1",),
        )
    )

    assert decision.allowed is False
    assert decision.reason == "connector_approval_invalid"

def test_observe_only_connection_cannot_authorize_outbound_action():
    governance = ConnectorGovernance()
    governance.register(
        _contract(),
        _connection(
            state=ConnectionState.OBSERVE_ONLY,
            autonomy_mode=AutonomyMode.OBSERVE,
        ),
    )

    decision = governance.authorize(_invocation())

    assert decision.allowed is False
    assert decision.reason == "connector_execution_not_enabled"


def test_uncertified_connector_cannot_authorize_even_if_action_is_granted():
    governance = ConnectorGovernance()
    governance.register(
        _contract(certified=False),
        _connection(
            state=ConnectionState.OBSERVE_ONLY,
            autonomy_mode=AutonomyMode.OBSERVE,
        ),
    )

    decision = governance.authorize(_invocation())

    assert decision.allowed is False
    assert decision.reason == "connector_execution_not_enabled"


def test_missing_action_risk_classification_cannot_fall_back_to_caller_risk():
    governance = ConnectorGovernance()
    governance.register(
        _contract(risk_by_action={}),
        _connection(),
    )

    decision = governance.authorize(_invocation(risk="low"))

    assert decision.allowed is False
    assert decision.reason == "connector_action_risk_not_declared"



def test_caller_risk_must_match_registered_connector_policy():
    governance = _governance()
    decision = governance.authorize(_invocation(risk="critical"))
    assert decision.allowed is False
    assert decision.reason == "connector_risk_mismatch"

