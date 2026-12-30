"""Director governance decision types.

The Director is the single reasoning and governance authority in KDO. These
types describe a governance *decision*; they never grant execution authority.
Anything that acts on the world still has to cross the governed Action Kernel
or its own durable execution ledger.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional


class RiskLevel(str, Enum):
    TRIVIAL = "trivial"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @classmethod
    def parse(cls, value: Any, default: Optional["RiskLevel"] = None) -> "RiskLevel":
        fallback = default or cls.MEDIUM
        if isinstance(value, cls):
            return value
        try:
            return cls(str(value or "").strip().lower())
        except ValueError:
            return fallback


class GovernanceDecision(str, Enum):
    APPROVED = "approved"
    APPROVED_WITH_WARNINGS = "approved_with_warnings"
    BLOCKED = "blocked"
    REJECTED = "rejected"
    NEEDS_REVISION = "needs_revision"
    ESCALATED = "escalated"
    UNAVAILABLE = "unavailable"


@dataclass
class GovernanceProposal:
    """A unit of work the Director must form a governance opinion about."""

    action_name: str
    source_engine: str = "unknown"
    proposal_type: str = "general"
    description: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    action_params: Dict[str, Any] = field(default_factory=dict)
    workspace_id: str = ""
    risk_level: Optional[RiskLevel] = None
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        self.action_name = str(self.action_name or "").strip()
        if self.risk_level is not None:
            self.risk_level = RiskLevel.parse(self.risk_level)


@dataclass(frozen=True)
class LensVerdict:
    """One specialist perspective the Director consulted.

    A lens is an advisory check the Director invokes, not an independent
    authority: only a lens the Director delegates veto authority to can block.
    """

    lens: str
    verdict: str  # approve | warn | block | abstain
    reason: str
    capability: str = ""
    veto: bool = False


@dataclass
class GovernanceResult:
    decision: GovernanceDecision
    risk_level: RiskLevel
    reason: str
    lenses: List[LensVerdict] = field(default_factory=list)
    reason_codes: List[str] = field(default_factory=list)
    proposal_id: str = ""
    workspace_id: str = ""
    decided_by: str = "director"
    advisory_only: bool = True
    execution_authority_granted: bool = False

    @property
    def is_approved(self) -> bool:
        return self.decision in (
            GovernanceDecision.APPROVED,
            GovernanceDecision.APPROVED_WITH_WARNINGS,
        )

    @property
    def is_blocked(self) -> bool:
        return self.decision in (
            GovernanceDecision.BLOCKED,
            GovernanceDecision.REJECTED,
        )

    @property
    def needs_escalation(self) -> bool:
        return self.decision in (
            GovernanceDecision.ESCALATED,
            GovernanceDecision.NEEDS_REVISION,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "decision": self.decision.value,
            "risk_level": self.risk_level.value,
            "reason": self.reason,
            "reason_codes": list(self.reason_codes),
            "lenses": [
                {
                    "lens": v.lens,
                    "verdict": v.verdict,
                    "reason": v.reason,
                    "capability": v.capability,
                    "veto": v.veto,
                }
                for v in self.lenses
            ],
            "proposal_id": self.proposal_id,
            "workspace_id": self.workspace_id,
            "decided_by": self.decided_by,
            "advisory_only": self.advisory_only,
            "execution_authority_granted": self.execution_authority_granted,
        }


__all__ = [
    "GovernanceDecision",
    "GovernanceProposal",
    "GovernanceResult",
    "LensVerdict",
    "RiskLevel",
]
