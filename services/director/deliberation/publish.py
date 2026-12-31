"""Director governance at the publish boundary.

This replaces the governance deliberation step that used to sit in front of the
canonical publish pipeline. It preserves the old contract exactly:

* a low-risk or explicitly authorised source is ``skipped``;
* a governance decision that cannot be formed is ``unavailable`` and the
  pipeline fails closed when governance was required;
* a blocking decision is reported as ``veto``/``needs_revision`` and remains
  advisory evidence, because the DecisionGate / Action Kernel is the publish
  authority, not the deliberation step.

The Director does not publish here and never mints a decision record.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from .authority import get_director_governance
from .models import GovernanceDecision, GovernanceProposal
from .risk import classify_risk

logger = logging.getLogger("kanyoza.director.deliberation.publish")

GOVERNANCE_REQUIRED_RISK_LEVELS = frozenset({"medium", "high", "critical"})

_BLOCKING = frozenset({GovernanceDecision.BLOCKED, GovernanceDecision.REJECTED})
_ESCALATING = frozenset({GovernanceDecision.ESCALATED, GovernanceDecision.NEEDS_REVISION})


def governance_required_for(risk_level: Any, explicit_require: bool) -> bool:
    if explicit_require:
        return True
    return str(getattr(risk_level, "value", risk_level) or "").strip().lower() in GOVERNANCE_REQUIRED_RISK_LEVELS


def _description(content: Any) -> str:
    if not isinstance(content, dict):
        return ""
    return str(
        content.get("caption")
        or content.get("text")
        or content.get("body")
        or content.get("topic")
        or ""
    )[:1337]


async def deliberate_publish(
    workspace_id: str,
    content: Any,
    *,
    require: bool,
    risk_level: Any = None,
) -> Dict[str, Any]:
    if not require:
        return {
            "status": "skipped",
            "reason": "low_risk_or_authorized_source",
            "mode": "optional",
        }

    try:
        governance = get_director_governance()
        if not governance.available():
            return {"status": "unavailable", "error_code": "director_governance_unavailable"}

        metadata: Dict[str, Any] = {"workspace_id": workspace_id}
        if isinstance(content, dict):
            for key in ("brand_id", "platform", "source", "topic", "caption", "has_cta", "engagement_ratio"):
                if key in content and content[key] is not None:
                    metadata[key] = content[key]

        proposal = GovernanceProposal(
            action_name="publish",
            source_engine="canonical_pipeline",
            proposal_type="publish",
            description=_description(content) or "publish content",
            metadata=metadata,
            workspace_id=workspace_id,
            risk_level=risk_level,
        )
        result = governance.decide(proposal)
    except Exception as exc:
        logger.warning("director deliberation failed: %s", exc)
        return {"status": "unavailable", "error_code": "director_governance_error", "reason": str(exc)[:200]}

    payload = {
        "decision": result.decision.value,
        "risk_level": result.risk_level.value,
        "reason": result.reason,
        "reason_codes": list(result.reason_codes),
        "lenses": [v.lens for v in result.lenses],
        "decided_by": result.decided_by,
    }

    if result.decision in _BLOCKING:
        return {"status": "veto", **payload}
    if result.decision in _ESCALATING:
        return {"status": "needs_revision", **payload}
    if result.decision == GovernanceDecision.UNAVAILABLE:
        return {"status": "unavailable", "error_code": "director_governance_unavailable", **payload}

    return {
        "status": "ok",
        "decision": result.decision.value,
        "decision_id": None,
        "advisory_only": True,
        "governance_verdict": "approved",
        "votes": [{"member": v.lens, "vote": v.verdict, "reason": v.reason} for v in result.lenses],
        "reason": result.reason,
        "risk_level": result.risk_level.value,
        "decided_by": result.decided_by,
    }


__all__ = [
    "GOVERNANCE_REQUIRED_RISK_LEVELS",
    "classify_risk",
    "deliberate_publish",
    "governance_required_for",
]
