"""Director deliberation authority.

The Director forms one governance decision per proposal by classifying risk and
consulting the specialist lenses that risk tier makes mandatory. It is the only
component that decides; lenses advise, and nothing here executes.

Governance is not execution authority: every result reports
``execution_authority_granted=False``. Acting still requires the governed
Action Kernel or a durable execution ledger owned by the acting subsystem.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List, Optional

from .lenses import LensRegistry
from .models import (
    GovernanceDecision,
    GovernanceProposal,
    GovernanceResult,
    RiskLevel,
)
from .risk import NON_AUTONOMOUS_RISK, classify_risk

logger = logging.getLogger("kanyoza.director.deliberation")


class DirectorGovernance:
    """Risk-tiered governance decisions, owned by the Director."""

    def __init__(self, registry: Optional[LensRegistry] = None) -> None:
        self._registry = registry or LensRegistry()
        self._decisions = 0
        self._blocked = 0
        self._escalated = 0

    # ── discovery ──────────────────────────────────────────────────────
    @property
    def members(self) -> List[str]:
        """Names of the specialist lenses the Director can consult."""
        return self._registry.names()

    def available(self) -> bool:
        return bool(self._registry.names())

    def get_status(self) -> Dict[str, Any]:
        return {
            "authority": "director",
            "available": self.available(),
            "lenses": self.members,
            "decisions": self._decisions,
            "blocked": self._blocked,
            "escalated": self._escalated,
            "execution_authority_granted": False,
        }

    # ── decision ───────────────────────────────────────────────────────
    def decide(self, proposal: GovernanceProposal) -> GovernanceResult:
        if not proposal.action_name:
            raise ValueError("concrete action_name is required for Director deliberation")

        risk = classify_risk(proposal)
        self._decisions += 1

        try:
            verdicts = self._registry.consult(proposal, risk)
        except Exception as exc:  # a lens failure is never implicit consent
            logger.warning("Director lens evaluation failed: %s", exc)
            return self._apply_safety_boundary(proposal, self._result(
                proposal,
                risk,
                GovernanceDecision.UNAVAILABLE,
                "governance lens evaluation failed",
                [],
                ["governance_lens_error"],
            ))

        blocks = [v for v in verdicts if v.verdict == "block"]
        warns = [v for v in verdicts if v.verdict == "warn"]

        if blocks:
            self._blocked += 1
            first = blocks[0]
            return self._apply_safety_boundary(proposal, self._result(
                proposal,
                risk,
                GovernanceDecision.BLOCKED,
                first.reason,
                verdicts,
                [f"lens_block:{v.lens}" for v in blocks],
            ))

        if warns:
            return self._apply_safety_boundary(proposal, self._result(
                proposal,
                risk,
                GovernanceDecision.APPROVED_WITH_WARNINGS,
                warns[0].reason,
                verdicts,
                [f"lens_warn:{v.lens}" for v in warns],
            ))

        return self._apply_safety_boundary(proposal, self._result(
            proposal,
            risk,
            GovernanceDecision.APPROVED,
            "no blocking lens",
            verdicts,
            [],
        ))

    def _apply_safety_boundary(
        self, proposal: GovernanceProposal, result: GovernanceResult
    ) -> GovernanceResult:
        """High and critical work can never be autonomously approved.

        Preserved from the retired governance governance-safety boundary: a
        recommendation plane must not turn a destructive or irreversible
        action into an autonomous approval, whatever the lenses said.
        """
        if result.risk_level not in NON_AUTONOMOUS_RISK or not result.is_approved:
            return result
        result.decision = GovernanceDecision.ESCALATED
        result.reason = (
            f"Governance safety boundary: {result.risk_level.value} action cannot be "
            "autonomously approved; human review required."
        )
        result.reason_codes = list(result.reason_codes) + ["safety_boundary_human_review"]
        return result

    async def deliberate(self, proposal: GovernanceProposal) -> GovernanceResult:
        return self.decide(proposal)

    def record_outcome(self, *args: Any, **kwargs: Any) -> None:
        """Outcome feedback is recorded by the Director's own learning stores."""
        return None

    def _result(
        self,
        proposal: GovernanceProposal,
        risk: RiskLevel,
        decision: GovernanceDecision,
        reason: str,
        verdicts: Iterable,
        reason_codes: List[str],
    ) -> GovernanceResult:
        return GovernanceResult(
            decision=decision,
            risk_level=risk,
            reason=reason,
            lenses=list(verdicts),
            reason_codes=reason_codes,
            proposal_id=proposal.id,
            workspace_id=str(proposal.workspace_id or ""),
        )


_default_governance: Optional[DirectorGovernance] = None


def get_director_governance() -> DirectorGovernance:
    global _default_governance
    if _default_governance is None:
        _default_governance = DirectorGovernance()
    return _default_governance


async def deliberate_action(
    action_name: str,
    source_engine: str,
    description: str,
    proposal_type: str = "general",
    metadata: Optional[Dict[str, Any]] = None,
    action_params: Optional[Dict[str, Any]] = None,
    workspace_id: str = "",
    risk_level: Any = None,
) -> GovernanceResult:
    """Ask the Director for a governance decision without executing anything."""
    normalized = str(action_name or "").strip()
    if not normalized or normalized.lower() == "unknown":
        raise ValueError("concrete action_name is required for Director deliberation")

    proposal = GovernanceProposal(
        action_name=normalized,
        source_engine=source_engine,
        description=description,
        proposal_type=proposal_type,
        metadata=dict(metadata or {}),
        action_params=dict(action_params or {}),
        workspace_id=workspace_id or str((metadata or {}).get("workspace_id") or ""),
        risk_level=risk_level,
    )
    return get_director_governance().decide(proposal)


__all__ = [
    "DirectorGovernance",
    "deliberate_action",
    "get_director_governance",
]
