from datetime import datetime, timezone, timedelta

import pytest

from core.decision_gate import DecisionGate
from core.organism_state import OrganismState
from organism.cognitive import CognitiveDecisionPlane
from organism.goals import Goal, GoalPriority
from services.director.deliberation import (
    GovernanceDecision,
    GovernanceResult,
    RiskLevel,
)


class ApprovingGovernance:
    def decide(self, proposal):
        return GovernanceResult(
            decision=GovernanceDecision.APPROVED,
            risk_level=proposal.risk_level or RiskLevel.MEDIUM,
            reason="governance approved",
            proposal_id=proposal.id,
            workspace_id=proposal.workspace_id,
        )


class RejectingGovernance(ApprovingGovernance):
    def decide(self, proposal):
        return GovernanceResult(
            decision=GovernanceDecision.REJECTED,
            risk_level=proposal.risk_level or RiskLevel.MEDIUM,
            reason="governance rejected",
            proposal_id=proposal.id,
            workspace_id=proposal.workspace_id,
        )


def state(**kwargs):
    return OrganismState(workspace_id="ws-1", **kwargs)


def goal(authority="execute"):
    return Goal(
        workspace_id="ws-1",
        title="Grow engagement",
        success_condition="engagement improves",
        priority=GoalPriority.HIGH,
        authority=authority,
        deadline=datetime.now(timezone.utc) + timedelta(days=1),
    )


@pytest.mark.asyncio
async def test_approved_governance_action_returns_advisory_evidence_only():
    gate = DecisionGate()
    plane = CognitiveDecisionPlane(governance=ApprovingGovernance(), decision_gate=gate)
    result = await plane.evaluate(state=state(), goal=goal(), action_name="schedule_content")
    assert result.executable is False
    assert result.decision_id is None
    assert result.metadata["advisory_only"] is True
    assert result.metadata["decision_authority"] == "director"
    assert gate._decisions == {}


@pytest.mark.asyncio
async def test_suggest_goal_cannot_authorize_execution():
    plane = CognitiveDecisionPlane(governance=ApprovingGovernance())
    result = await plane.evaluate(state=state(), goal=goal("suggest"), action_name="schedule_content")
    assert result.decision == GovernanceDecision.BLOCKED
    assert result.blocked is True
    assert result.decision_id is None


@pytest.mark.asyncio
async def test_forbidden_action_is_blocked_before_governance():
    class ExplodingGovernance:
        def decide(self, proposal):
            raise AssertionError("Governance must not receive forbidden actions")
    plane = CognitiveDecisionPlane(governance=ExplodingGovernance())
    result = await plane.evaluate(state=state(), goal=goal(), action_name="disable_security_controls")
    assert result.decision == GovernanceDecision.BLOCKED
    assert "forbidden" in result.reason


@pytest.mark.asyncio
async def test_quarantined_state_cannot_execute():
    plane = CognitiveDecisionPlane(governance=ApprovingGovernance())
    result = await plane.evaluate(
        state=state(security_posture=0.2), goal=goal(), action_name="schedule_content"
    )
    assert result.decision == GovernanceDecision.BLOCKED
    assert result.decision_id is None


@pytest.mark.asyncio
async def test_human_required_action_escalates_without_gate_authorization():
    gate = DecisionGate()
    plane = CognitiveDecisionPlane(governance=ApprovingGovernance(), decision_gate=gate)
    result = await plane.evaluate(state=state(), goal=goal(), action_name="change_billing")
    assert result.decision == GovernanceDecision.ESCALATED
    assert result.requires_human_approval is True
    assert result.decision_id is None


@pytest.mark.asyncio
async def test_governance_rejection_never_issues_gate_decision():
    gate = DecisionGate()
    plane = CognitiveDecisionPlane(governance=RejectingGovernance(), decision_gate=gate)
    result = await plane.evaluate(state=state(), goal=goal(), action_name="schedule_content")
    assert result.decision == GovernanceDecision.REJECTED
    assert result.decision_id is None
