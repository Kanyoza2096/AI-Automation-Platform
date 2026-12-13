"""Deterministic review-depth policy for Director-managed missions.

Director may propose a workforce, but review depth is derived from bounded,
observable mission facts rather than model output. This module is pure: it does
not spawn agents, invoke engines, or grant authority.
"""
from __future__ import annotations

import hashlib
import json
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


REVIEW_VERDICT_PASSED = "passed"
REVIEW_VERDICT_CHALLENGED = "challenged"
_REVIEW_VERDICTS = {REVIEW_VERDICT_PASSED, REVIEW_VERDICT_CHALLENGED}


def _bounded_texts(value: Any, *, count: int, width: int) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [
        str(item).strip()[:width]
        for item in list(value)[:count]
        if str(item).strip()
    ]


def task_result_review_digest(result: Mapping[str, Any] | None) -> str:
    """Stable digest of the canonical task result a reviewer evaluated."""
    result = result if isinstance(result, Mapping) else {}
    bounded = {
        "summary": str(result.get("summary") or "")[:4000],
        "findings": _bounded_texts(result.get("findings"), count=8, width=500),
        "evidence_refs": _bounded_texts(result.get("evidence_refs"), count=8, width=500),
        "confidence": result.get("confidence")
        if _finite(result.get("confidence"))
        else None,
    }
    encoded = json.dumps(
        bounded, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def normalize_review_result(value: Any) -> dict[str, Any]:
    """Bound a review adapter's structured result without trusting its semantics."""
    if not isinstance(value, Mapping):
        return {}
    verdict = str(value.get("verdict") or "").strip().lower()[:16]
    reason_codes = _bounded_texts(value.get("reason_codes"), count=8, width=120)
    findings = _bounded_texts(value.get("findings"), count=8, width=1000)
    evidence_refs = _bounded_texts(value.get("evidence_refs"), count=8, width=500)
    criteria: list[dict[str, Any]] = []
    raw_criteria = value.get("criteria")
    if isinstance(raw_criteria, (list, tuple)):
        for item in list(raw_criteria)[:20]:
            if not isinstance(item, Mapping):
                continue
            criterion = str(item.get("criterion") or "").strip()[:500]
            if not criterion:
                continue
            criteria.append({
                "criterion": criterion,
                "met": item.get("met") is True,
                "evidence_refs": _bounded_texts(
                    item.get("evidence_refs"), count=5, width=500
                ),
            })
    digest = str(value.get("reviewed_result_digest") or "").strip().lower()[:64]
    round_value = value.get("review_round")
    review_round = (
        round_value
        if isinstance(round_value, int)
        and not isinstance(round_value, bool)
        and 1 <= round_value <= 100
        else None
    )
    normalized: dict[str, Any] = {}
    if verdict:
        normalized["verdict"] = verdict
    if reason_codes:
        normalized["reason_codes"] = reason_codes
    if findings:
        normalized["findings"] = findings
    if evidence_refs:
        normalized["evidence_refs"] = evidence_refs
    if criteria:
        normalized["criteria"] = criteria
    if digest:
        normalized["reviewed_result_digest"] = digest
    if review_round is not None:
        normalized["review_round"] = review_round
    return normalized


def derive_machine_review(
    value: Any,
    *,
    expected_result_digest: str,
    expected_review_round: int,
    acceptance_criteria: Sequence[str],
    required_evidence_count: int,
    contribution_evidence_refs: Sequence[str],
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate a review result and derive an actionable verdict.

    A passing verdict is never inferred from empty findings or confidence. It
    requires an explicit ``passed`` verdict, criterion-level coverage with
    evidence, and the policy's evidence floor.
    """
    normalized = normalize_review_result(value)
    if not normalized:
        return None, "review_result_missing"
    verdict = normalized.get("verdict")
    if verdict not in _REVIEW_VERDICTS:
        return None, "review_result_verdict_invalid"
    if normalized.get("review_round") != expected_review_round:
        return None, "review_result_round_mismatch"
    if normalized.get("reviewed_result_digest") != expected_result_digest:
        return None, "review_result_stale"
    reason_codes = normalized.get("reason_codes") or []
    findings = normalized.get("findings") or []
    evidence_refs = normalized.get("evidence_refs") or []
    if not reason_codes:
        return None, "review_result_reason_codes_required"
    if not evidence_refs:
        return None, "review_result_evidence_missing"
    available_refs = {
        str(ref).strip() for ref in contribution_evidence_refs if str(ref).strip()
    }
    if any(ref not in available_refs for ref in evidence_refs):
        return None, "review_result_evidence_unresolved"
    if verdict == REVIEW_VERDICT_CHALLENGED:
        if not findings:
            return None, "review_result_findings_required"
        return {
            "verdict": verdict,
            "reason_codes": reason_codes,
            "findings": findings,
            "evidence_refs": evidence_refs,
            "criteria": normalized.get("criteria") or [],
            "reviewed_result_digest": expected_result_digest,
            "review_round": expected_review_round,
        }, None

    if findings:
        return None, "review_result_passed_with_findings"
    if len(evidence_refs) < max(1, int(required_evidence_count)):
        return None, "review_result_required_evidence_missing"
    criteria = normalized.get("criteria") or []
    criteria_by_text = {
        str(item.get("criterion") or "").strip(): item for item in criteria
    }
    for criterion in acceptance_criteria:
        item = criteria_by_text.get(str(criterion).strip())
        if item is None or item.get("met") is not True:
            return None, "review_result_criteria_unsatisfied"
        refs = item.get("evidence_refs") or []
        if not refs or any(ref not in available_refs for ref in refs):
            return None, "review_result_criteria_evidence_unresolved"
    return {
        "verdict": verdict,
        "reason_codes": reason_codes,
        "findings": findings,
        "evidence_refs": evidence_refs,
        "criteria": criteria,
        "reviewed_result_digest": expected_result_digest,
        "review_round": expected_review_round,
    }, None
