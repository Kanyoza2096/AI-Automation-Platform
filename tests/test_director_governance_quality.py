"""Director governance quality floor for destructive and critical work.

These assertions replaced the retired Council quality suite. The invariant is
unchanged: destructive or irreversible work can never be routed to autonomous
approval, whatever risk level a caller declares.
"""

import pytest

from services.director.deliberation import (
    DirectorGovernance,
    GovernanceDecision,
    GovernanceProposal,
    RiskLevel,
)


def test_destructive_action_is_classified_as_critical_risk():
    proposal = GovernanceProposal(action_name="delete_workspace", risk_level=RiskLevel.TRIVIAL)
    result = DirectorGovernance().decide(proposal)
    assert result.risk_level == RiskLevel.CRITICAL


def test_destructive_action_is_never_approved():
    result = DirectorGovernance().decide(
        GovernanceProposal(action_name="delete_workspace", workspace_id="w1")
    )
    assert result.decision != GovernanceDecision.APPROVED
    assert result.decision in {
        GovernanceDecision.BLOCKED,
        GovernanceDecision.REJECTED,
        GovernanceDecision.ESCALATED,
        GovernanceDecision.NEEDS_REVISION,
    }
    assert result.execution_authority_granted is False


@pytest.mark.parametrize(
    "action", ["delete_workspace", "change_production_secrets", "disable_security_controls"]
)
def test_critical_actions_never_return_autonomous_approval(action):
    result = DirectorGovernance().decide(
        GovernanceProposal(action_name=action, risk_level=RiskLevel.CRITICAL, workspace_id="w1")
    )
    assert result.decision != GovernanceDecision.APPROVED
    assert result.advisory_only is True
