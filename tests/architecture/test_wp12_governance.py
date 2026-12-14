"""WP-11 governance and approval tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.director.governance_policy import (
    GovernanceAuthority,
    GovernanceDenied,
    GovernanceError,
    GovernancePolicy,
    GovernanceRequest,
)


NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def _policy(**overrides):
    values = {
        "workspace_id": "ws-1",
        "policy_version": "1",
        "allowed_actions": ("research.analyze", "content_publish"),
        "approval_mode": "single",
        "required_approvers": 1,
        "external_actions_require_dual": True,
        "break_glass_allowed": True,
    }
    values.update(overrides)
    return GovernancePolicy(**values)


def _request(**overrides):
    values = {
        "request_id": "request-1",
        "workspace_id": "ws-1",
        "action": "research.analyze",
        "requested_by": "requester",
        "evidence_refs": ("source:plan",),
        "risk": "low",
    }
    values.update(overrides)
    return GovernanceRequest(**values)


def test_policy_requires_actions_and_dual_mode_consistency():
    with pytest.raises(GovernanceError, match="governance_allowed_actions_required"):
        _policy(allowed_actions=())
    with pytest.raises(GovernanceError, match="governance_dual_mode_requires_two_approvers"):
        _policy(approval_mode="dual", required_approvers=1)


def test_missing_policy_and_wrong_workspace_are_denied():
    authority = GovernanceAuthority()
    request = _request()

    assert authority.decide(request=request, policy=None).reason == "governance_policy_missing"
    assert authority.decide(
        request=request, policy=_policy(workspace_id="ws-2")
    ).reason == "governance_workspace_mismatch"


def test_disallowed_action_is_denied():
    authority = GovernanceAuthority()

    decision = authority.decide(
        request=_request(action="content_publish"),
        policy=_policy(allowed_actions=("research.analyze",)),
    )

    assert decision.allowed is False
    assert decision.reason == "governance_action_not_allowed"


def test_self_approval_is_denied():
    authority = GovernanceAuthority()

    with pytest.raises(GovernanceDenied, match="governance_self_approval_denied"):
        authority.approve(
            request=_request(),
            approved_by="requester",
            reason="self approval",
            now=NOW,
        )


def test_routine_action_needs_one_distinct_approver():
    authority = GovernanceAuthority()
    request = _request()
    approval = authority.approve(
        request=request, approved_by="approver-1", reason="reviewed", now=NOW
    )

    denied = authority.decide(request=request, policy=_policy(), approvals=(), now=NOW)
    allowed = authority.decide(
        request=request, policy=_policy(), approvals=(approval,), now=NOW
    )

    assert denied.reason == "governance_insufficient_approvals"
    assert allowed.allowed is True
    assert allowed.approvals == ("approver-1",)
    assert allowed.to_dict()["execution_authority_granted"] is False


def test_external_action_requires_two_distinct_approvers():
    authority = GovernanceAuthority()
    request = _request(action="content_publish", risk="high")
    first = authority.approve(
        request=request, approved_by="approver-1", reason="reviewed", now=NOW
    )
    second = authority.approve(
        request=request, approved_by="approver-2", reason="reviewed", now=NOW
    )

    one = authority.decide(request=request, policy=_policy(), approvals=(first,), now=NOW)
    two = authority.decide(
        request=request, policy=_policy(), approvals=(first, second), now=NOW
    )

    assert one.allowed is False
    assert one.required_approvals == 2
    assert two.allowed is True
    assert two.approvals == ("approver-1", "approver-2")


def test_expired_and_wrong_workspace_approvals_do_not_count():
    authority = GovernanceAuthority()
    request = _request()
    expired = authority.approve(
        request=request, approved_by="approver-1", reason="old", now=NOW - timedelta(hours=2)
    )
    wrong_workspace = authority.approve(
        request=_request(workspace_id="ws-2"),
        approved_by="approver-2",
        reason="other tenant",
        now=NOW,
    )

    decision = authority.decide(
        request=request,
        policy=_policy(),
        approvals=(expired, wrong_workspace),
        now=NOW,
    )

    assert decision.allowed is False
    assert decision.approvals == ()


def test_break_glass_requires_policy_permission():
    authority = GovernanceAuthority()
    request = _request(break_glass=True)

    denied = authority.decide(
        request=request,
        policy=_policy(break_glass_allowed=False),
        now=NOW,
    )

    assert denied.allowed is False
    assert denied.reason == "governance_break_glass_not_allowed"


def test_critical_risk_requires_two_approvers():
    authority = GovernanceAuthority()
    request = _request(risk="critical")
    approval = authority.approve(
        request=request, approved_by="approver-1", reason="reviewed", now=NOW
    )

    decision = authority.decide(
        request=request, policy=_policy(), approvals=(approval,), now=NOW
    )

    assert decision.allowed is False
    assert decision.required_approvals == 2


def test_caller_constructed_approval_is_rejected():
    authority = GovernanceAuthority()
    request = _request()
    issued = authority.approve(
        request=request, approved_by="approver-1", reason="reviewed", now=NOW
    )
    forged = type(issued)(
        approval_id="forged-approval",
        request_id=request.request_id,
        workspace_id=request.workspace_id,
        approved_by="attacker",
        approved_at=NOW,
        expires_at=NOW + timedelta(minutes=5),
        reason="forged",
    )

    assert authority.is_issued(forged) is False
    decision = authority.decide(
        request=request, policy=_policy(), approvals=(forged,), now=NOW
    )

    assert decision.allowed is False
    assert decision.reason == "governance_insufficient_approvals"
    assert decision.approvals == ()


def test_approval_from_another_authority_is_rejected():
    issuer = GovernanceAuthority()
    verifier = GovernanceAuthority()
    request = _request()
    approval = issuer.approve(
        request=request, approved_by="approver-1", reason="reviewed", now=NOW
    )

    decision = verifier.decide(
        request=request, policy=_policy(), approvals=(approval,), now=NOW
    )

    assert decision.allowed is False
    assert decision.reason == "governance_insufficient_approvals"


def test_revoked_approval_no_longer_counts():
    authority = GovernanceAuthority()
    request = _request()
    approval = authority.approve(
        request=request, approved_by="approver-1", reason="reviewed", now=NOW
    )
    authority.revoke(approval.approval_id, revoked_by="security", reason="policy change")

    decision = authority.decide(
        request=request, policy=_policy(), approvals=(approval,), now=NOW
    )

    assert decision.allowed is False
    assert decision.reason == "governance_insufficient_approvals"


def test_tampered_approval_is_rejected():
    authority = GovernanceAuthority()
    request = _request()
    issued = authority.approve(
        request=request, approved_by="approver-1", reason="reviewed", now=NOW
    )
    tampered = type(issued)(**{**issued.__dict__, "approved_by": "attacker"})

    assert authority.is_issued(tampered) is False
    decision = authority.decide(
        request=request, policy=_policy(), approvals=(tampered,), now=NOW
    )

    assert decision.allowed is False
    assert decision.reason == "governance_insufficient_approvals"

def test_approval_cannot_be_reused_for_different_action_or_risk():
    authority = GovernanceAuthority()
    low_risk_request = _request(action="research.analyze", risk="low")
    approval = authority.approve(
        request=low_risk_request,
        approved_by="approver-1",
        reason="routine analysis reviewed",
        now=NOW,
    )

    changed_action = _request(action="content_publish", risk="low")
    action_decision = authority.decide(
        request=changed_action,
        policy=_policy(),
        approvals=(approval,),
        now=NOW,
    )
    changed_risk = _request(action="research.analyze", risk="critical")
    risk_decision = authority.decide(
        request=changed_risk,
        policy=_policy(),
        approvals=(approval,),
        now=NOW,
    )

    assert action_decision.allowed is False
    assert action_decision.reason == "governance_insufficient_approvals"
    assert risk_decision.allowed is False
    assert risk_decision.reason == "governance_insufficient_approvals"

