"""Director deliberation: risk classification for governance decisions.

Classification is deterministic and action-based. Free text is *not* used to
raise the tier: a caption that says "delete negative thoughts" must never turn
a publish into a critical action. A caller-declared risk may raise the tier but
never lower it below the action-derived floor, so declaring ``trivial`` for a
destructive action cannot buy autonomous approval.

The tiers exist to select lenses and to enforce the invariant that high and
critical work can never be autonomously approved.
"""

from __future__ import annotations

from typing import Any, Dict

from .models import GovernanceProposal, RiskLevel

CRITICAL_ACTIONS = frozenset({
    "delete",
    "delete_brand",
    "delete_client_data",
    "drop_database",
    "reset_database",
    "purge",
    "revoke_access",
    "rotate_secret",
    "transfer_funds",
    "send_legal_notice",
})

HIGH_ACTIONS = frozenset({"publish"})

MEDIUM_ACTIONS = frozenset({
    "increase_similar_content",
    "reduce_underperforming_content",
    "reduce_content_risk",
    "run_experiment",
    "change_posting_time",
    "change_content_type",
    "schedule_post",
    "queue_post",
    "draft_post",
    "update_brand",
    "enroll_brand",
})

# Anything not listed above is LOW: read-only inspection and internal notes.
NON_AUTONOMOUS_RISK = frozenset({RiskLevel.HIGH, RiskLevel.CRITICAL})

_RISK_ORDER = {
    RiskLevel.TRIVIAL: 0,
    RiskLevel.LOW: 1,
    RiskLevel.MEDIUM: 2,
    RiskLevel.HIGH: 3,
    RiskLevel.CRITICAL: 4,
}


def classify_risk(proposal: GovernanceProposal) -> RiskLevel:
    """Return the risk tier for a proposal.

    A caller-declared tier may raise the tier but never lower it: the
    action-derived tier is a floor, so declaring a destructive action
    ``trivial`` cannot unlock autonomous approval.
    """
    derived = _classify_action(str(proposal.action_name or "").strip().lower())
    if proposal.risk_level is None:
        return derived
    declared = RiskLevel.parse(proposal.risk_level)
    if _RISK_ORDER[declared] >= _RISK_ORDER[derived]:
        return declared
    return derived


def _classify_action(action: str) -> RiskLevel:
    if action in CRITICAL_ACTIONS or action.startswith("delete_"):
        return RiskLevel.CRITICAL
    if action in HIGH_ACTIONS:
        return RiskLevel.HIGH
    if action in MEDIUM_ACTIONS:
        return RiskLevel.MEDIUM
    return RiskLevel.LOW


def risk_score(level: RiskLevel) -> float:
    return {
        RiskLevel.TRIVIAL: 0.0,
        RiskLevel.LOW: 0.2,
        RiskLevel.MEDIUM: 0.5,
        RiskLevel.HIGH: 0.8,
        RiskLevel.CRITICAL: 1.0,
    }.get(level, 0.5)


def risk_metadata(proposal: GovernanceProposal) -> Dict[str, Any]:
    level = classify_risk(proposal)
    return {"risk_level": level.value, "risk_score": risk_score(level)}


__all__ = ["NON_AUTONOMOUS_RISK", "classify_risk", "risk_metadata", "risk_score"]
