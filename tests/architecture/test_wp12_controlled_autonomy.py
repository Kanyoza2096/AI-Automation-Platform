"""WP-12 controlled autonomy tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.director.controlled_autonomy import (
    AutonomyPolicy,
    AutonomyRequest,
    ControlledAutonomy,
)
from services.director.governance_policy import GovernanceAuthority, GovernanceRequest


NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def policy(**overrides):
    values = {
        "workspace_id": "ws-a",
        "level": "L2",
        "policy_version": "v1",
        "risk_ceiling": "medium",
        "expires_at": NOW + timedelta(hours=1),
    }
    values.update(overrides)
    return AutonomyPolicy(**values)


def request(**overrides):
    values = {
        "request_id": "req-1",
        "workspace_id": "ws-a",
        "mission_id": "mission-a",
        "task_id": "task-a",
        "action": "internal_write",
        "risk": "low",
        "requested_by": "requester",
        "evidence_refs": ("evidence:1",),
    }
    values.update(overrides)
    return AutonomyRequest(**values)


def subject(level="L2", ceiling="medium", **overrides):
    governance = GovernanceAuthority()
    controller = ControlledAutonomy(governance=governance)
    controller.configure(
        policy(level=level, risk_ceiling=ceiling, **overrides),
        allowed_actions=("internal_write", "external.publish"),
    )
    return controller, governance


def approvals(governance, request_value, actors=("approver-1", "approver-2")):
    governance_request = GovernanceRequest(
        request_id=request_value.request_id,
        workspace_id=request_value.workspace_id,
        action=request_value.action,
        requested_by=request_value.requested_by,
        evidence_refs=request_value.evidence_refs,
        risk=request_value.risk,
    )
    return tuple(
        governance.approve(
            request=governance_request,
            approved_by=actor,
            reason="approved",
            now=NOW,
        )
        for actor in actors
    )


def test_low_risk_is_allowed_within_policy_without_authority():
    controller, _ = subject()
    decision = controller.decide(request(), now=NOW)

    assert decision.allowed is True
    assert decision.reason == "autonomy_policy_allows_bounded_risk"
    assert decision.requires_decision_gate is True
    assert decision.to_dict()["execution_authority_granted"] is False


def test_level_zero_denies_execution():
    controller, _ = subject(level="L0")
    decision = controller.decide(request(), now=NOW)

    assert decision.allowed is False
    assert decision.reason == "autonomy_level_zero_denies_execution"


def test_high_risk_requires_independent_approvals():
    controller, governance = subject(level="L3", ceiling="high")
    high = request(risk="high")
    denied = controller.decide(high, now=NOW)
    allowed = controller.decide(high, approvals=approvals(governance, high), now=NOW)

    assert denied.allowed is False
    assert denied.reason == "governance_insufficient_approvals"
    assert allowed.allowed is True
    assert allowed.approvals == ("approver-1", "approver-2")
    assert allowed.to_dict()["execution_authority_granted"] is False


def test_risk_above_policy_ceiling_is_denied():
    controller, _ = subject(level="L4", ceiling="medium")
    decision = controller.decide(request(risk="high"), now=NOW)

    assert decision.allowed is False
    assert decision.reason == "autonomy_risk_exceeds_policy"


def test_expired_policy_fails_closed():
    controller, _ = subject(expires_at=NOW - timedelta(seconds=1))
    decision = controller.decide(request(), now=NOW)

    assert decision.allowed is False
    assert decision.reason == "autonomy_policy_expired"


def test_revoked_policy_fails_closed():
    controller, _ = subject()
    controller.revoke("ws-a", reason="operator revoked")
    decision = controller.decide(request(), now=NOW)

    assert decision.allowed is False
    assert decision.reason == "autonomy_revoked"
    assert controller.audit[-1]["event"] == "autonomy.decision"


def test_missing_policy_fails_closed():
    controller, _ = subject()
    decision = controller.decide(request(workspace_id="ws-b"), now=NOW)

    assert decision.allowed is False
    assert decision.reason == "autonomy_policy_missing"


def test_policy_configuration_requires_valid_governance_policy():
    controller, _ = subject()
    assert controller.decide(request(), now=NOW).allowed is True
    with pytest.raises(Exception):
        controller.configure(policy(workspace_id="ws-b"), allowed_actions=())


def test_high_risk_rejects_approvals_issued_by_another_authority():
    controller, _ = subject(level="L3", ceiling="high")
    other_authority = GovernanceAuthority()
    high = request(risk="high")
    forged = approvals(other_authority, high)

    decision = controller.decide(high, approvals=forged, now=NOW)

    assert decision.allowed is False
    assert decision.reason == "governance_insufficient_approvals"
