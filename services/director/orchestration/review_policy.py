"""Deterministic review-depth policy for Director-managed missions.

Director may propose a workforce, but review depth is derived from bounded,
observable mission facts rather than model output. This module is pure: it does
not spawn agents, invoke engines, or grant authority.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence


REVIEW_DEPTH_NONE = "none"
REVIEW_DEPTH_INDEPENDENT = "independent"
REVIEW_DEPTH_BLOCKED = "blocked"

_REVIEW_DEPTHS = {REVIEW_DEPTH_NONE, REVIEW_DEPTH_INDEPENDENT, REVIEW_DEPTH_BLOCKED}
_RISK_WEIGHTS = {"low": 0.0, "medium": 0.15, "high": 0.30, "critical": 0.45}
_RISK_LEVELS = set(_RISK_WEIGHTS)
_MAX_REVISION_ROUNDS = 3


def _finite(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


@dataclass(frozen=True)
class ReviewPolicy:
    depth: str
    require_independent_reviewer: bool
    require_acceptance_evidence: bool
    max_revision_rounds: int
    required_evidence_count: int
    complexity_score: float
    risk_level: str
    rationale: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "depth": self.depth,
            "require_independent_reviewer": self.require_independent_reviewer,
            "require_acceptance_evidence": self.require_acceptance_evidence,
            "max_revision_rounds": self.max_revision_rounds,
            "required_evidence_count": self.required_evidence_count,
            "complexity_score": self.complexity_score,
            "risk_level": self.risk_level,
            "rationale": list(self.rationale),
        }


def derive_review_policy(
    *,
    complexity_score: float | None = None,
    risk_level: str = "low",
    uncertainty: float = 0.0,
    task_count: int = 1,
    dependency_count: int = 0,
    budget_exhausted: bool = False,
    explicit_required: bool = False,
) -> ReviewPolicy:
    """Derive the smallest review depth that still satisfies the risk posture.

    High or critical risk, explicit policy, or an effective complexity score at
    or above 0.6 requires an independent reviewer. When review is required but
    the mission budget cannot fund it, the policy is ``blocked`` so callers fail
    closed instead of silently accepting un-reviewed work.
    """
    if complexity_score is not None and (
        not _finite(complexity_score) or not 0.0 <= float(complexity_score) <= 1.0
    ):
        raise ValueError("review_complexity_score_out_of_range")
    if not _finite(uncertainty) or not 0.0 <= float(uncertainty) <= 1.0:
        raise ValueError("review_uncertainty_out_of_range")
    if isinstance(task_count, bool) or not isinstance(task_count, int) or task_count < 1:
        raise ValueError("review_task_count_invalid")
    if (
        isinstance(dependency_count, bool)
        or not isinstance(dependency_count, int)
        or dependency_count < 0
    ):
        raise ValueError("review_dependency_count_invalid")
    if not isinstance(budget_exhausted, bool) or not isinstance(explicit_required, bool):
        raise ValueError("review_policy_flags_invalid")
    normalized_risk = str(risk_level or "low").strip().lower()
    if normalized_risk not in _RISK_LEVELS:
        raise ValueError("review_risk_level_invalid")

    base_complexity = (
        float(complexity_score)
        if complexity_score is not None
        else min(1.0, 0.20 + 0.08 * (task_count - 1) + 0.04 * min(dependency_count, 5))
    )
    effective = min(
        1.0,
        base_complexity + _RISK_WEIGHTS[normalized_risk] + 0.20 * float(uncertainty),
    )
    rationale = [
        f"complexity_base:{base_complexity:.2f}",
        f"risk:{normalized_risk}",
        f"effective_complexity:{effective:.2f}",
    ]
    independent = (
        explicit_required
        or normalized_risk in {"high", "critical"}
        or effective >= 0.60
    )
    if explicit_required:
        rationale.append("explicit_review_policy")
    if normalized_risk in {"high", "critical"}:
        rationale.append("risk_requires_independent_review")
    if effective >= 0.60:
        rationale.append("complexity_requires_independent_review")

    if not independent:
        rationale.append("minimal_review_depth")
        return ReviewPolicy(
            depth=REVIEW_DEPTH_NONE,
            require_independent_reviewer=False,
            require_acceptance_evidence=False,
            max_revision_rounds=0,
            required_evidence_count=1,
            complexity_score=effective,
            risk_level=normalized_risk,
            rationale=tuple(rationale),
        )

    if budget_exhausted:
        rationale.append("review_budget_insufficient")
        return ReviewPolicy(
            depth=REVIEW_DEPTH_BLOCKED,
            require_independent_reviewer=True,
            require_acceptance_evidence=True,
            max_revision_rounds=0,
            required_evidence_count=0,
            complexity_score=effective,
            risk_level=normalized_risk,
            rationale=tuple(rationale),
        )

    max_revision_rounds = 2 if effective >= 0.80 else 1
    required_evidence_count = 2 if normalized_risk == "critical" else 1
    rationale.append(f"max_revision_rounds:{max_revision_rounds}")
    return ReviewPolicy(
        depth=REVIEW_DEPTH_INDEPENDENT,
        require_independent_reviewer=True,
        require_acceptance_evidence=True,
        max_revision_rounds=max_revision_rounds,
        required_evidence_count=required_evidence_count,
        complexity_score=effective,
        risk_level=normalized_risk,
        rationale=tuple(rationale),
    )


def normalize_review_policy(value: Any) -> ReviewPolicy:
    """Validate a persisted review policy; unknown shapes fail closed."""
    if not isinstance(value, Mapping):
        raise ValueError("review_policy_invalid")
    depth = str(value.get("depth") or "").strip().lower()
    if depth not in _REVIEW_DEPTHS:
        raise ValueError("review_policy_depth_invalid")
    require_independent = value.get("require_independent_reviewer")
    require_acceptance = value.get("require_acceptance_evidence")
    if not isinstance(require_independent, bool) or not isinstance(require_acceptance, bool):
        raise ValueError("review_policy_flags_invalid")
    max_rounds = value.get("max_revision_rounds")
    evidence_count = value.get("required_evidence_count")
    if (
        isinstance(max_rounds, bool)
        or not isinstance(max_rounds, int)
        or not 0 <= max_rounds <= _MAX_REVISION_ROUNDS
    ):
        raise ValueError("review_policy_revision_limit_invalid")
    if (
        isinstance(evidence_count, bool)
        or not isinstance(evidence_count, int)
        or not 0 <= evidence_count <= 5
    ):
        raise ValueError("review_policy_evidence_count_invalid")
    complexity = value.get("complexity_score")
    if not _finite(complexity) or not 0.0 <= float(complexity) <= 1.0:
        raise ValueError("review_policy_complexity_invalid")
    risk = str(value.get("risk_level") or "").strip().lower()
    if risk not in _RISK_LEVELS:
        raise ValueError("review_policy_risk_invalid")
    rationale_raw = value.get("rationale") or []
    if not isinstance(rationale_raw, Sequence) or isinstance(rationale_raw, (str, bytes)):
        raise ValueError("review_policy_rationale_invalid")
    rationale = [str(item).strip()[:160] for item in rationale_raw[:10] if str(item).strip()]
    if depth == REVIEW_DEPTH_NONE and require_independent:
        raise ValueError("review_policy_depth_conflict")
    if depth in {REVIEW_DEPTH_INDEPENDENT, REVIEW_DEPTH_BLOCKED} and not require_independent:
        raise ValueError("review_policy_depth_conflict")
    if depth == REVIEW_DEPTH_BLOCKED and max_rounds != 0:
        raise ValueError("review_policy_blocked_cannot_revise")
    return ReviewPolicy(
        depth=depth,
        require_independent_reviewer=require_independent,
        require_acceptance_evidence=require_acceptance,
        max_revision_rounds=max_rounds,
        required_evidence_count=evidence_count,
        complexity_score=float(complexity),
        risk_level=risk,
        rationale=tuple(rationale),
    )


def acceptance_criteria_from_task_payload(payload: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Read bounded acceptance criteria from a canonical task payload."""
    payload = payload if isinstance(payload, Mapping) else {}
    raw = payload.get("success_criteria")
    if raw is None:
        raw = payload.get("acceptance_criteria")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return ()
    criteria: list[str] = []
    for item in raw[:20]:
        if isinstance(item, Mapping):
            item = item.get("criterion") or item.get("description")
        text = str(item or "").strip()
        if text and text[:500] not in criteria:
            criteria.append(text[:500])
    return tuple(criteria)
