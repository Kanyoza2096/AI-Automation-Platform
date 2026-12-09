"""WP12 — controlled autonomy proof.

Composes the existing autonomy envelope, workforce budgets and human takeover
registries. These components bound activity but never grant execution
authority. Local deterministic tests only.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from core.decision_gate import DecisionGate, DecisionGateError, DecisionSource
from core.request_context import RequestContext
from services.business_autonomy_envelope import (
    AutonomyMode,
    BusinessAutonomyEnvelope,
    EnvelopeState,
    EscalationTrigger,
    RiskBoundary,
    SuccessMetric,
    evaluate_envelope_for_action,
)
from services.v71_1_agent_identity import AgentIdentityRegistry, AgentStatus
from services.v71_6_agent_budgets import AgentBudgetRegistry, BudgetBlock, BudgetStatus
from services.v71_7_human_takeover import (
    HumanTakeoverRegistry,
    TakeoverDisposition,
    TakeoverStatus,
)

WORKSPACE = "ws-wp12"
AGENT = "agent-wp12"


def _identity():
    registry = AgentIdentityRegistry(WORKSPACE)
    registry.register(
        agent_id=AGENT,
        name="WP12 bounded agent",
        purpose="prove controlled autonomy boundaries",
    )
    registry.transition(agent_id=AGENT, status=AgentStatus.ACTIVE)
    return registry


def _envelope(*, mode: AutonomyMode = AutonomyMode.SUGGEST, state: EnvelopeState = EnvelopeState.ACTIVE):
    now = datetime.now(timezone.utc)
    return BusinessAutonomyEnvelope(
        workspace_id=WORKSPACE,
        objective="send one bounded operational notice",
        success_metrics=(SuccessMetric("delivery", ">=", 1.0),),
        allowed_actions=("send_notice",),
        risk_boundary=RiskBoundary(
            max_risk="medium",
            require_approval_for=("high", "critical"),
        ),
        escalation_triggers=(
            EscalationTrigger.HIGH_RISK,
            EscalationTrigger.BUDGET_EXCEEDED,
            EscalationTrigger.REPEATED_FAILURE,
        ),
        mode=mode,
        valid_from=now - timedelta(minutes=1),
        valid_until=now + timedelta(hours=1),
        state=state,
    )


def test_autonomy_envelope_is_declarative_and_never_authoritative():
    envelope = _envelope()

    declared = evaluate_envelope_for_action(
        envelope,
        workspace_id=WORKSPACE,
        action_type="send_notice",
        risk="low",
    )

    assert declared["eligible"] is True
    assert declared["authority"] == "none"
    assert declared["execution_effect"] == "none"
    assert declared["approval_effect"] == "none"
    assert declared["policy_effect"] == "none"
    assert declared["requires_authoritative_recheck"] is True
    assert envelope.authority == "none"
    assert envelope.execution_effect == "none"


def test_undeclared_action_and_high_risk_are_blocked():
    envelope = _envelope()

    undeclared = evaluate_envelope_for_action(
        envelope,
        workspace_id=WORKSPACE,
        action_type="delete_account",
        risk="low",
    )
    assert undeclared["eligible"] is False
    assert "action_not_declared" in undeclared["reasons"]
    assert undeclared["authority"] == "none"

    high_risk = evaluate_envelope_for_action(
        envelope,
        workspace_id=WORKSPACE,
        action_type="send_notice",
        risk="high",
    )
    assert high_risk["eligible"] is False
    assert "risk_exceeds_envelope" in high_risk["reasons"]
    assert "approval_required_by_envelope" in high_risk["reasons"]
    assert high_risk["authority"] == "none"


def test_envelope_eligibility_does_not_replace_decision_gate_authorization():
    envelope = _envelope()
    assert evaluate_envelope_for_action(
        envelope, workspace_id=WORKSPACE, action_type="send_notice", risk="low"
    )["eligible"] is True

    gate = DecisionGate()
    with pytest.raises(DecisionGateError):
        gate.require_for_action(None, action_name="send_notice", workspace_id=WORKSPACE)

    denied = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id=WORKSPACE,
        action_name="send_notice",
        approved=False,
        reason="wp12 denied",
    )
    with pytest.raises(DecisionGateError):
        gate.require_for_action(denied.decision_id, action_name="send_notice", workspace_id=WORKSPACE)

    approved = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id=WORKSPACE,
        action_name="send_notice",
        approved=True,
        reason="wp12 approved",
    )
    assert gate.require_for_action(
        approved.decision_id, action_name="send_notice", workspace_id=WORKSPACE
    ).decision_id == approved.decision_id


def test_expired_envelope_blocks_declared_actions():
    now = datetime.now(timezone.utc)
    expired = replace(
        _envelope(),
        valid_from=now - timedelta(hours=2),
        valid_until=now - timedelta(hours=1),
    )

    result = evaluate_envelope_for_action(
        expired, workspace_id=WORKSPACE, action_type="send_notice", risk="low"
    )
    assert result["eligible"] is False
    assert "envelope_not_active" in result["reasons"]
    assert result["authority"] == "none"


def test_execute_mode_requires_explicit_action_allowlist():
    with pytest.raises(ValueError, match="execute mode requires an explicit non-empty action allowlist"):
        BusinessAutonomyEnvelope(
            workspace_id=WORKSPACE,
            objective="unsafe execute mode",
            success_metrics=(SuccessMetric("delivery", ">=", 1.0),),
            mode=AutonomyMode.EXECUTE,
        )


def test_envelope_suspension_is_a_kill_switch_for_declared_actions():
    active = _envelope()
    assert evaluate_envelope_for_action(
        active, workspace_id=WORKSPACE, action_type="send_notice", risk="low"
    )["eligible"] is True

    suspended = replace(active, state=EnvelopeState.SUSPENDED)

    blocked = evaluate_envelope_for_action(
        suspended, workspace_id=WORKSPACE, action_type="send_notice", risk="low"
    )
    assert blocked["eligible"] is False
    assert "envelope_not_active" in blocked["reasons"]
    assert blocked["authority"] == "none"

    revoked = replace(active, state=EnvelopeState.REVOKED)
    revoked_result = evaluate_envelope_for_action(
        revoked, workspace_id=WORKSPACE, action_type="send_notice", risk="low"
    )
    assert revoked_result["eligible"] is False
    assert "envelope_not_active" in revoked_result["reasons"]


def test_envelope_audit_trail_changes_when_state_changes():
    active = _envelope()
    suspended = replace(active, state=EnvelopeState.SUSPENDED)

    assert active.canonical_dict()["state"] == "active"
    assert suspended.canonical_dict()["state"] == "suspended"
    assert active.fingerprint() != suspended.fingerprint()
    assert active.envelope_id == suspended.envelope_id


def test_budget_exhaustion_blocks_further_actions_without_authority():
    identity = _identity()
    budgets = AgentBudgetRegistry(WORKSPACE, identity)
    budget = budgets.create(
        budget_id="budget-wp12",
        agent_id=AGENT,
        max_actions=2,
        max_cost=1.0,
    )

    assert budgets.check(budget.budget_id, actions=1, cost=0.4).allowed is True

    used = budgets.record_usage(budget.budget_id, actions=2, cost=0.6)
    assert used.used_actions == 2
    assert used.used_cost == 0.6
    assert used.status == BudgetStatus.EXHAUSTED
    assert used.budget_fingerprint == used.fingerprint()

    blocked = budgets.check(budget.budget_id, actions=1)
    assert blocked.allowed is False
    assert BudgetBlock.EXHAUSTED.value in blocked.reasons
    assert blocked.authority_granted is False


def test_budget_registry_rejects_cross_workspace_tenant():
    identity = _identity()
    with pytest.raises(ValueError, match=BudgetBlock.TENANT_MISMATCH.value):
        AgentBudgetRegistry("ws-other", identity)


def test_human_takeover_escalates_and_keeps_advisory_audit_trail():
    identity = _identity()
    takeovers = HumanTakeoverRegistry(WORKSPACE, identity)

    case = takeovers.create(
        case_id="takeover-wp12",
        agent_id=AGENT,
        reason="high-risk notice requires human judgment",
        trigger=EscalationTrigger.HIGH_RISK.value,
        context={"mission_id": "mission-wp12", "task_id": "task-wp12"},
    )
    assert case.status == TakeoverStatus.REQUESTED
    assert case.workspace_id == WORKSPACE
    assert case.context["mission_id"] == "mission-wp12"
    assert case.case_fingerprint == case.fingerprint()

    principal = RequestContext(
        principal_id="operator-wp12",
        workspace_id=WORKSPACE,
        role="operator",
        principal_type="human",
        auth_method="supabase_jwt",
    )
    claimed = takeovers.claim(case.case_id, principal=principal)
    assert claimed.status == TakeoverStatus.CLAIMED
    assert claimed.claimed_by == "operator-wp12"

    resolved = takeovers.resolve(
        case.case_id,
        principal=principal,
        disposition=TakeoverDisposition.ESCALATE,
        note="escalated to policy review",
    )
    assert resolved.status == TakeoverStatus.RESOLVED
    assert resolved.disposition == TakeoverDisposition.ESCALATE
    assert resolved.human_note == "escalated to policy review"
    assert resolved.case_fingerprint == resolved.fingerprint()

    handoff = takeovers.handoff_context(case.case_id)
    assert handoff["advisory_only"] is True
    assert handoff["authority_granted"] is False
    assert handoff["disposition"] == "escalate"
    assert handoff["context"]["mission_id"] == "mission-wp12"
    assert takeovers.pending(agent_id=AGENT) == ()


def test_takeover_cannot_be_resolved_by_an_unclaimed_human():
    identity = _identity()
    takeovers = HumanTakeoverRegistry(WORKSPACE, identity)
    case = takeovers.create(
        case_id="takeover-unauthorized",
        agent_id=AGENT,
        reason="human judgment",
        trigger=EscalationTrigger.HIGH_RISK.value,
    )

    with pytest.raises(ValueError):
        takeovers.resolve(
            case.case_id,
            principal=RequestContext(
                principal_id="operator-other",
                workspace_id=WORKSPACE,
                role="operator",
                principal_type="human",
                auth_method="supabase_jwt",
            ),
            disposition=TakeoverDisposition.RESUME_TO_GOVERNANCE,
        )

    assert takeovers.get(case.case_id).status == TakeoverStatus.REQUESTED
