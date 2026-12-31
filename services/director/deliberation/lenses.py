"""Specialist lenses the Director can consult.

A lens is a named, deterministic check bound to a declared capability. It is
discovered and invoked by the Director; it has no standing authority of its
own. Only the Director decides whether a lens may block, and it only does so
for the risk tiers where the lens declares ``veto_at``.

Adding a perspective is adding a lens, not an engine.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence

from .models import GovernanceProposal, LensVerdict, RiskLevel

_HIGH_RISK = frozenset({RiskLevel.HIGH, RiskLevel.CRITICAL})
_GOVERNED_RISK = frozenset({RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL})


@dataclass(frozen=True)
class Lens:
    name: str
    capability: str
    evaluate: Callable[[GovernanceProposal, RiskLevel], LensVerdict]
    applies_to: frozenset = field(default_factory=lambda: _GOVERNED_RISK)
    veto_at: frozenset = field(default_factory=lambda: _HIGH_RISK)

    def applies(self, risk: RiskLevel) -> bool:
        return risk in self.applies_to

    def may_veto(self, risk: RiskLevel) -> bool:
        return risk in self.veto_at


def _text(proposal: GovernanceProposal) -> str:
    parts = [proposal.description, str((proposal.metadata or {}).get("caption") or "")]
    return " ".join(parts).lower()


def _content_integrity(proposal: GovernanceProposal, risk: RiskLevel) -> LensVerdict:
    text = _text(proposal).strip()
    if not text:
        return LensVerdict(
            lens="content_integrity",
            verdict="block",
            reason="no content to govern",
            capability="kdo.skill.content.integrity",
        )
    return LensVerdict(
        lens="content_integrity",
        verdict="approve",
        reason="content present",
        capability="kdo.skill.content.integrity",
    )


_GUARANTEE_PATTERNS = (
    r"\bguarantee[ds]?\b",
    r"\brisk[- ]free\b",
    r"\bdouble your\b",
    r"\bget rich\b",
    r"\b100% (safe|returns?|profit)\b",
    r"\bmiracle cure\b",
    r"\bcures? (cancer|diabetes|depression)\b",
)


def _claim_safety(proposal: GovernanceProposal, risk: RiskLevel) -> LensVerdict:
    text = _text(proposal)
    for pattern in _GUARANTEE_PATTERNS:
        match = re.search(pattern, text)
        if match:
            return LensVerdict(
                lens="claim_safety",
                verdict="block",
                reason=f"prohibited claim: {match.group(0)}",
                capability="kdo.skill.content.claim_safety",
            )
    return LensVerdict(
        lens="claim_safety",
        verdict="approve",
        reason="no prohibited claim detected",
        capability="kdo.skill.content.claim_safety",
    )


_FAITH_MARKERS = (
    "gospel", "scripture", "bible", "verse", "sermon", "devotional",
    "church", "faith", "jesus", "christ", "psalm", "theolog",
)

_DOCTRINAL_RED_FLAGS = (
    r"\bprosperity gospel\b",
    r"\bgod wants you (rich|wealthy)\b",
    r"\bsow a seed\b.*\b(receive|harvest)\b",
    r"\bguaranteed blessing\b",
    r"\bonly true church\b",
)


def _faith_doctrine(proposal: GovernanceProposal, risk: RiskLevel) -> LensVerdict:
    """Theologian lens: faith content is reviewed before it reaches an audience."""
    text = _text(proposal)
    if not any(marker in text for marker in _FAITH_MARKERS):
        return LensVerdict(
            lens="faith_doctrine",
            verdict="abstain",
            reason="not faith content",
            capability="kdo.skill.content.faith_doctrine",
        )
    for pattern in _DOCTRINAL_RED_FLAGS:
        match = re.search(pattern, text)
        if match:
            return LensVerdict(
                lens="faith_doctrine",
                verdict="block",
                reason=f"doctrinal red flag: {match.group(0)}",
                capability="kdo.skill.content.faith_doctrine",
            )
    return LensVerdict(
        lens="faith_doctrine",
        verdict="warn",
        reason="faith content requires human doctrinal review before publication",
        capability="kdo.skill.content.faith_doctrine",
    )


def _brand_scope(proposal: GovernanceProposal, risk: RiskLevel) -> LensVerdict:
    brand_id = str((proposal.metadata or {}).get("brand_id") or "").strip()
    workspace_id = str(proposal.workspace_id or (proposal.metadata or {}).get("workspace_id") or "").strip()
    missing = [name for name, value in (("brand_id", brand_id), ("workspace_id", workspace_id)) if not value]
    if missing:
        return LensVerdict(
            lens="brand_scope",
            verdict="warn",
            reason=f"missing scope: {', '.join(missing)}",
            capability="kdo.skill.governance.scope",
        )
    return LensVerdict(
        lens="brand_scope",
        verdict="approve",
        reason="brand and workspace scope present",
        capability="kdo.skill.governance.scope",
    )


def _source_grounding(proposal: GovernanceProposal, risk: RiskLevel) -> LensVerdict:
    metadata = proposal.metadata or {}
    evidence = metadata.get("evidence") or metadata.get("sources") or metadata.get("source")
    if not evidence:
        return LensVerdict(
            lens="source_grounding",
            verdict="block",
            reason="critical action without cited evidence",
            capability="kdo.skill.research.grounding",
        )
    return LensVerdict(
        lens="source_grounding",
        verdict="approve",
        reason="evidence supplied",
        capability="kdo.skill.research.grounding",
    )


DEFAULT_LENSES: Sequence[Lens] = (
    Lens(name="content_integrity", capability="kdo.skill.content.integrity", evaluate=_content_integrity),
    Lens(name="claim_safety", capability="kdo.skill.content.claim_safety", evaluate=_claim_safety),
    Lens(name="faith_doctrine", capability="kdo.skill.content.faith_doctrine", evaluate=_faith_doctrine),
    Lens(
        name="brand_scope",
        capability="kdo.skill.governance.scope",
        evaluate=_brand_scope,
        veto_at=frozenset(),
    ),
    Lens(
        name="source_grounding",
        capability="kdo.skill.research.grounding",
        evaluate=_source_grounding,
        applies_to=frozenset({RiskLevel.CRITICAL}),
    ),
)


class LensRegistry:
    """Discoverable specialist perspectives, invoked by the Director."""

    def __init__(self, lenses: Iterable[Lens] = DEFAULT_LENSES) -> None:
        self._lenses: List[Lens] = list(lenses)
        self._by_name: Dict[str, Lens] = {lens.name: lens for lens in self._lenses}

    def names(self) -> List[str]:
        return [lens.name for lens in self._lenses]

    def get(self, name: str) -> Optional[Lens]:
        return self._by_name.get(name)

    def consult(self, proposal: GovernanceProposal, risk: RiskLevel) -> List[LensVerdict]:
        verdicts: List[LensVerdict] = []
        for lens in self._lenses:
            if not lens.applies(risk):
                continue
            verdict = lens.evaluate(proposal, risk)
            if verdict.verdict == "block" and not lens.may_veto(risk):
                verdict = LensVerdict(
                    lens=verdict.lens,
                    verdict="warn",
                    reason=verdict.reason,
                    capability=verdict.capability,
                )
            verdicts.append(verdict)
        return verdicts


__all__ = ["DEFAULT_LENSES", "Lens", "LensRegistry"]
