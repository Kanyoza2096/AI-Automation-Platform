"""Read-only recovery, failure-classification, and synthesis projection."""
from __future__ import annotations

from collections import Counter
from typing import Any, Mapping

from .failure_policy import RetryPolicy, classify_failure
from .partial_result import PartialResultPolicy, assess_partial_result


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _bounded_counter(values: list[str], *, limit: int = 10) -> dict[str, int]:
    counts = Counter(value for value in values if value)
    return dict(counts.most_common(limit))


def summarize_recovery(
    snapshot: Any,
    *,
    health_classification: str,
    partial_policy: PartialResultPolicy | None = None,
    retry_policy: RetryPolicy | None = None,
) -> dict[str, Any]:
    """Project recovery evidence without retrying, mutating, or authorizing work."""
    retry_policy = retry_policy or RetryPolicy()
    partial = assess_partial_result(
        snapshot,
        health_classification=health_classification,
        policy=partial_policy,
    )
    state = _mapping(getattr(snapshot, "state_snapshot", None))
    task_status = _mapping(state.get("task_status"))
    task_results = _mapping(state.get("task_results"))

    tasks: list[dict[str, Any]] = []
    for task_id in (*partial.failed_task_ids, *partial.blocked_task_ids):
        result = _mapping(task_results.get(task_id))
        reason = _text(result.get("reason") or result.get("error"))
        status = _text(task_status.get(task_id)) or _text(result.get("status"))
        classification = classify_failure(error=reason, status=status)
        tasks.append({
            "task_id": task_id,
            "status": status,
            "reason": reason[:500],
            "failure_category": classification.category,
            "failure_reason_code": classification.reason_code,
            "retryable": classification.retryable,
            "requires_reconciliation": classification.requires_reconciliation,
            "requires_operator_review": classification.requires_operator_review,
            "read_only": True,
            "automatic_retry_permitted": False,
            "execution_authority_granted": False,
        })

    unverified_tasks: list[dict[str, Any]] = []
    for task_id in partial.unverified_task_ids:
        result = _mapping(task_results.get(task_id))
        status = _text(task_status.get(task_id)) or _text(result.get("status"))
        reason = _text(result.get("reason") or result.get("error"))
        if status.lower() == "verified":
            reason_code = "verified_task_missing_result_evidence"
        elif status.lower() == "completed":
            reason_code = "task_verification_pending"
        else:
            reason_code = "task_not_terminal_or_verified"
        unverified_tasks.append({
            "task_id": task_id,
            "status": status,
            "reason": reason[:500] or reason_code,
            "reason_code": reason_code,
            "read_only": True,
            "automatic_retry_permitted": False,
            "execution_authority_granted": False,
        })

    return {
        "authority": "none",
        "side_effect_class": "advisory_only",
        "partial_result": partial.to_dict(),
        "synthesis": {
            "permitted": partial.synthesis_permitted,
            "confidence_limit": partial.confidence_limit,
            "completeness_ratio": partial.completeness_ratio,
            "limits": list(partial.synthesis_limits),
        },
        "tasks": tasks,
        "unverified_tasks": unverified_tasks,
        "failure_categories": _bounded_counter(
            [item["failure_category"] for item in tasks]
        ),
        "retry_policy": {
            "max_attempts": retry_policy.max_attempts,
            "base_backoff_seconds": retry_policy.base_backoff_seconds,
            "max_backoff_seconds": retry_policy.max_backoff_seconds,
            "max_elapsed_seconds": retry_policy.max_elapsed_seconds,
            "max_cost_usd": retry_policy.max_cost_usd,
            "retryable_categories": sorted(retry_policy.retryable_categories),
            "automatic_retry_permitted": False,
        },
        "read_only": True,
        "automatic_retry_permitted": False,
        "execution_authority_granted": False,
    }
