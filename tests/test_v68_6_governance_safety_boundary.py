"""The governance safety boundary survived the Council retirement.

High and critical work can never be autonomously approved. The boundary now
lives in the Director governance plane; these tests pin it there so a future
refactor cannot quietly reintroduce autonomous approval of destructive work.
"""

import pytest

from services.director.deliberation import (
    DirectorGovernance,
    GovernanceDecision,
    GovernanceProposal,
    RiskLevel,
)


class _PermissiveLenses:
    """Lens registry that never blocks, so only the boundary can stop approval."""

    def names(self):
        return ["permissive"]

    def consult(self, proposal, risk):
        return []


class _ApprovingAuthority(DirectorGovernance):
    """Authority whose lenses always approve, so only the boundary can block."""

    def __init__(self):
        super().__init__(registry=_PermissiveLenses())


def test_critical_approval_is_escalated_for_human_review():
    authority = _ApprovingAuthority()
    result = authority.decide(
        GovernanceProposal(action_name="delete_workspace", risk_level=RiskLevel.CRITICAL)
    )
    assert result.decision == GovernanceDecision.ESCALATED
    assert "safety_boundary_human_review" in result.reason_codes
    assert "human review" in result.reason
    assert result.execution_authority_granted is False


def test_high_risk_approval_is_escalated_for_human_review():
    authority = _ApprovingAuthority()
    result = authority.decide(
        GovernanceProposal(action_name="publish_content", risk_level=RiskLevel.HIGH)
    )
    assert result.decision == GovernanceDecision.ESCALATED
    assert "safety_boundary_human_review" in result.reason_codes


def test_medium_approval_is_unchanged():
    authority = _ApprovingAuthority()
    result = authority.decide(
        GovernanceProposal(action_name="crm_schedule_followup", risk_level=RiskLevel.MEDIUM)
    )
    assert result.decision == GovernanceDecision.APPROVED


@pytest.mark.parametrize("risk", [RiskLevel.HIGH, RiskLevel.CRITICAL])
def test_governance_never_returns_approved_for_destructive_risk(risk):
    result = DirectorGovernance().decide(
        GovernanceProposal(action_name="dangerous_action", risk_level=risk, workspace_id="w")
    )
    assert result.decision != GovernanceDecision.APPROVED
    assert result.execution_authority_granted is False
