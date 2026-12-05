"""Read-only failure classification and bounded retry policy assessment.

This module classifies durable failure evidence and computes whether an
operator may consider a retry. It never retries, mutates state, or grants
execution authority. Every result is advisory.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from typing import Any


TRANSIENT = "transient"
PERMANENT = "permanent"
POLICY = "policy"
TIMEOUT = "timeout"
PROVIDER = "provider"
DEPENDENCY = "dependency"
UNCERTAIN = "uncertain"

CATEGORIES = frozenset({
    TRANSIENT, PERMANENT, POLICY, TIMEOUT, PROVIDER, DEPENDENCY, UNCERTAIN,
})

_STRUCTURED_CODES = {
    "NETWORK_TIMEOUT": TIMEOUT,
    "TIMEOUT": TIMEOUT,
    "DEADLINE_EXCEEDED": TIMEOUT,
    "RATE_LIMITED": PROVIDER,
    "PROVIDER_UNAVAILABLE": PROVIDER,
    "PROVIDER_ERROR": PROVIDER,
    "MODEL_ERROR": PROVIDER,
    "UPSTREAM_ERROR": PROVIDER,
    "CONNECTION_REFUSED": TRANSIENT,
    "SERVICE_UNAVAILABLE": TRANSIENT,
    "NETWORK_ERROR": TRANSIENT,
    "VALIDATION_FAILED": PERMANENT,
    "AUTH_REVOKED": PERMANENT,
    "TARGET_NOT_FOUND": PERMANENT,
    "PERMISSION_DENIED": POLICY,
    "POLICY_DENIED": POLICY,
    "APPROVAL_REQUIRED": POLICY,
    "GOVERNANCE_BLOCKED": POLICY,
    "DEPENDENCY_FAILED": DEPENDENCY,
    "DEPENDENCY_UNAVAILABLE": DEPENDENCY,
    "UNKNOWN": UNCERTAIN,
}

_RETRYABLE = frozenset({TRANSIENT, TIMEOUT, PROVIDER, DEPENDENCY})
_RECONCILIATION_REQUIRED = frozenset({TIMEOUT, PROVIDER, UNCERTAIN})


def _category_for_code(value: str) -> str | None:
    normalized = value.strip().upper()
    if not normalized:
        return None
    if normalized in _STRUCTURED_CODES:
        return _STRUCTURED_CODES[normalized]
    if "TIMEOUT" in normalized or "DEADLINE" in normalized:
        return TIMEOUT
    if any(
        token in normalized
        for token in (
            "POLICY", "APPROVAL", "GOVERNANCE", "PERMISSION",
            "FORBIDDEN", "ACCESS_DENIED", "UNAUTHORIZED",
        )
    ):
        return POLICY
    if any(
        token in normalized
        for token in ("PROVIDER", "MODEL", "UPSTREAM", "RATE_LIMIT")
    ):
        return PROVIDER
    if "DEPENDENCY" in normalized:
        return DEPENDENCY
    if any(
        token in normalized
        for token in ("PERMANENT", "VALIDATION", "AUTH", "NOT_FOUND")
    ):
        return PERMANENT
    if any(
        token in normalized
        for token in ("TRANSIENT", "NETWORK", "CONNECTION", "UNAVAILABLE")
    ):
        return TRANSIENT
    return None


def _category_for_text(value: str) -> str:
    lowered = value.lower()
    if any(token in lowered for token in ("timeout", "timed out", "deadline exceeded")):
        return TIMEOUT
    if any(
        token in lowered
        for token in (
            "policy", "approval required", "governance", "forbidden",
            "permission", "access denied", "unauthorized",
        )
    ):
        return POLICY
    if any(
        token in lowered
        for token in ("provider", "model", "upstream", "rate limit", "quota")
    ):
        return PROVIDER
    if any(token in lowered for token in ("dependency", "prerequisite")):
        return DEPENDENCY
    if any(
        token in lowered
        for token in (
            "permanent", "validation", "invalid", "auth", "unauthorized",
            "not found",
        )
    ):
        return PERMANENT
    if any(
        token in lowered
        for token in (
            "transient", "network", "connection", "unavailable", "503",
            "temporarily",
        )
    ):
        return TRANSIENT
    return UNCERTAIN


@dataclass(frozen=True)
class FailureClassification:
    category: str
    reason_code: str
    retryable: bool
    requires_reconciliation: bool
    requires_operator_review: bool
    read_only: bool = True
    automatic_retry_permitted: bool = False
    execution_authority_granted: bool = False

    def __post_init__(self) -> None:
        if self.category not in CATEGORIES:
            raise ValueError("failure_category_invalid")
        if not isinstance(self.retryable, bool) or self.retryable != (self.category in _RETRYABLE):
            raise ValueError("failure_retryability_inconsistent")
        if (
            not isinstance(self.requires_reconciliation, bool)
            or self.requires_reconciliation != (self.category in _RECONCILIATION_REQUIRED)
        ):
            raise ValueError("failure_reconciliation_requirement_inconsistent")
        if self.requires_operator_review is not True:
            raise ValueError("failure_operator_review_required")

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "reason_code": self.reason_code,
            "retryable": bool(self.retryable),
            "requires_reconciliation": bool(self.requires_reconciliation),
            "requires_operator_review": bool(self.requires_operator_review),
            "read_only": True,
            "automatic_retry_permitted": False,
            "execution_authority_granted": False,
        }


def classify_failure(
    *,
    error: str | None = None,
    reason_code: str | None = None,
    status: str | None = None,
    dependency_failed: bool = False,
) -> FailureClassification:
    """Classify one failure without mutating state or authorizing a retry."""
    code = str(reason_code or "").strip()
    text = str(error or "").strip()
    category: str | None = None
    if dependency_failed:
        category = DEPENDENCY
        code = code or "dependency_failed"
    if category is None and code:
        category = _category_for_code(code)
    if category is None and text:
        category = _category_for_text(text)
    if category is None:
        normalized_status = str(status or "").strip().lower()
        if normalized_status == "blocked":
            category = DEPENDENCY
            code = code or "task_blocked"
        elif normalized_status == "cancelled":
            category = POLICY
            code = code or "task_cancelled"
        else:
            category = UNCERTAIN
            code = code or "failure_evidence_insufficient"
    code = code or f"{category}_failure"
    return FailureClassification(
        category=category,
        reason_code=code[:128],
        retryable=category in _RETRYABLE,
        requires_reconciliation=category in _RECONCILIATION_REQUIRED,
        requires_operator_review=True,
    )


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_backoff_seconds: float = 5.0
    max_backoff_seconds: float = 60.0
    max_elapsed_seconds: float = 300.0
    max_cost_usd: float | None = None
    retryable_categories: frozenset[str] = _RETRYABLE

    def __post_init__(self) -> None:
        if (
            isinstance(self.max_attempts, bool)
            or not isinstance(self.max_attempts, int)
            or not 1 <= self.max_attempts <= 10
        ):
            raise ValueError("max_attempts_must_be_between_1_and_10")
        for name in (
            "base_backoff_seconds",
            "max_backoff_seconds",
            "max_elapsed_seconds",
        ):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) < 0
            ):
                raise ValueError(f"{name}_must_be_finite_non_negative")
        if float(self.max_backoff_seconds) < float(self.base_backoff_seconds):
            raise ValueError(
                "max_backoff_seconds_must_be_at_least_base_backoff_seconds"
            )
        if float(self.max_elapsed_seconds) <= 0:
            raise ValueError("max_elapsed_seconds_must_be_positive")
        if self.max_cost_usd is not None and (
            isinstance(self.max_cost_usd, bool)
            or not isinstance(self.max_cost_usd, (int, float))
            or not math.isfinite(float(self.max_cost_usd))
            or float(self.max_cost_usd) < 0
        ):
            raise ValueError("max_cost_usd_must_be_finite_non_negative")
        categories = frozenset(
            str(item).strip().lower()
            for item in self.retryable_categories
            if str(item).strip()
        )
        if not categories or not categories.issubset(CATEGORIES):
            raise ValueError("retryable_categories_invalid")
        object.__setattr__(self, "retryable_categories", categories)


@dataclass(frozen=True)
class RetryAssessment:
    retry_permitted: bool
    failure_category: str
    reason_codes: tuple[str, ...]
    attempts_used: int
    attempts_remaining: int
    next_backoff_seconds: float | None
    elapsed_seconds: float
    budget_cost_used_usd: float
    requires_reconciliation: bool
    requires_operator_review: bool
    read_only: bool = True
    automatic_retry_permitted: bool = False
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "retry_permitted": bool(self.retry_permitted),
            "failure_category": self.failure_category,
            "reason_codes": list(self.reason_codes),
            "attempts_used": int(self.attempts_used),
            "attempts_remaining": int(self.attempts_remaining),
            "next_backoff_seconds": (
                float(self.next_backoff_seconds)
                if self.next_backoff_seconds is not None
                else None
            ),
            "elapsed_seconds": float(self.elapsed_seconds),
            "budget_cost_used_usd": float(self.budget_cost_used_usd),
            "requires_reconciliation": bool(self.requires_reconciliation),
            "requires_operator_review": bool(self.requires_operator_review),
            "read_only": True,
            "automatic_retry_permitted": False,
            "execution_authority_granted": False,
        }


def assess_retry(
    *,
    classification: FailureClassification,
    policy: RetryPolicy | None = None,
    attempts_used: int,
    first_attempt_at: datetime,
    now: datetime,
    cost_used_usd: float = 0.0,
    reconciled: bool = False,
) -> RetryAssessment:
    """Return bounded retry guidance for an operator; never retry automatically."""
    if not isinstance(classification, FailureClassification):
        raise ValueError("failure_classification_invalid")
    policy = policy or RetryPolicy()
    if (
        isinstance(attempts_used, bool)
        or not isinstance(attempts_used, int)
        or attempts_used < 0
    ):
        raise ValueError("attempts_used_must_be_non_negative_integer")
    if (
        isinstance(cost_used_usd, bool)
        or not isinstance(cost_used_usd, (int, float))
        or not math.isfinite(float(cost_used_usd))
        or float(cost_used_usd) < 0
    ):
        raise ValueError("cost_used_usd_must_be_finite_non_negative")
    if not isinstance(first_attempt_at, datetime) or not isinstance(now, datetime):
        raise ValueError("retry_timestamps_invalid")
    if first_attempt_at.tzinfo is None or now.tzinfo is None:
        raise ValueError("retry_timestamps_must_be_timezone_aware")
    elapsed_seconds = max(
        0.0,
        (now.astimezone(timezone.utc) - first_attempt_at.astimezone(timezone.utc))
        .total_seconds(),
    )

    reasons: list[str] = []
    permitted = True
    if classification.category not in policy.retryable_categories:
        permitted = False
        reasons.append("failure_category_not_retryable")
    if classification.requires_reconciliation and not reconciled:
        permitted = False
        reasons.append("reconciliation_required_before_retry")
    if attempts_used >= policy.max_attempts:
        permitted = False
        reasons.append("retry_attempt_limit_exceeded")
    if elapsed_seconds >= float(policy.max_elapsed_seconds):
        permitted = False
        reasons.append("retry_elapsed_limit_exceeded")
    if (
        policy.max_cost_usd is not None
        and float(cost_used_usd) >= float(policy.max_cost_usd)
    ):
        permitted = False
        reasons.append("retry_budget_exhausted")

    next_backoff_seconds = None
    if permitted:
        exponent = max(0, attempts_used - 1)
        next_backoff_seconds = min(
            float(policy.max_backoff_seconds),
            float(policy.base_backoff_seconds) * (2 ** exponent),
        )
        reasons.append("retry_permitted_within_bounds")

    return RetryAssessment(
        retry_permitted=permitted,
        failure_category=classification.category,
        reason_codes=tuple(dict.fromkeys(reasons)),
        attempts_used=attempts_used,
        attempts_remaining=max(0, policy.max_attempts - attempts_used),
        next_backoff_seconds=next_backoff_seconds,
        elapsed_seconds=elapsed_seconds,
        budget_cost_used_usd=float(cost_used_usd),
        requires_reconciliation=classification.requires_reconciliation,
        requires_operator_review=True,
    )
