"""Read-only recovery assessment for legacy Director collaboration rows.

This module deliberately does not resume provider work. Legacy rows do not
carry authoritative per-provider idempotency receipts, so an interrupted or
ambiguous run must remain held rather than being replayed.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def assess_legacy_collaboration_run(
    run: Mapping[str, Any],
    *,
    workspace_id: str,
) -> dict[str, Any]:
    """Classify one persisted run without mutation, time-based guesses, or replay.

    The caller must fetch the row with a workspace_id predicate. The explicit
    check here is defense in depth; it is not a substitute for scoped querying.
    """
    run_workspace = str(run.get("workspace_id") or "")
    run_id = str(run.get("id") or "")
    base = {
        "run_id": run_id or None,
        "workspace_id": workspace_id,
        "safe_to_replay": False,
        "authority": "none",
        "read_only": True,
    }

    if not workspace_id or not run_workspace or run_workspace != workspace_id:
        return {
            **base,
            "classification": "scope_unverified",
            "recovery_action": "hold",
            "reason_code": "workspace_scope_missing_or_mismatched",
        }

    status = str(run.get("status") or "").strip().lower()
    completed_at = run.get("completed_at")
    synthesis = run.get("synthesis")
    consultations = run.get("consultations")
    summary = run.get("evidence_summary")
    summary = summary if isinstance(summary, Mapping) else {}
    comparison = summary.get("comparison")
    recommendation = summary.get("recommendation")

    # A persisted terminal partial result is useful evidence, but is not a
    # reason to replay missing contributors.
    consultation_rows = consultations if isinstance(consultations, list) else []
    def _exchange_unresolved(exchange: Any) -> bool:
        if not isinstance(exchange, Mapping):
            return False
        if exchange.get("status") == "outcome_unknown":
            return True
        return any(
            exchange.get(key) in {"dispatching", "outcome_unknown"}
            for key in ("question_attempt_status", "answer_attempt_status")
        )

    unresolved_attempt = any(
        isinstance(item, Mapping)
        and (
            item.get("status") == "outcome_unknown"
            or item.get("attempt_status") in {"dispatching", "outcome_unknown"}
            or any(_exchange_unresolved(exchange) for key in ("follow_up_questions", "follow_up_responses")
                   for exchange in (item.get(key) if isinstance(item.get(key), list) else []))
        )
        for item in consultation_rows
    )
    unresolved_stage = any(
        isinstance(summary.get(key), Mapping)
        and summary[key].get("status") in {"dispatching", "outcome_unknown"}
        for key in ("comparison_attempt", "recommendation_attempt", "synthesis_attempt")
    )
    unresolved_attempt = unresolved_attempt or unresolved_stage

    if status == "partial" and completed_at and isinstance(synthesis, str) and not unresolved_attempt:
        return {
            **base,
            "classification": "terminal_partial",
            "recovery_action": "retain_partial_result",
            "reason_code": "persisted_partial_result_is_terminal",
        }

    # Only accept completed when all durable synthesis artifacts exist and
    # the row's own status agrees with its persisted structured stages.
    if status == "completed" and completed_at and isinstance(synthesis, str):
        if unresolved_attempt:
            return {
                **base,
                "classification": "evidence_inconsistent",
                "recovery_action": "hold",
                "reason_code": "completed_status_contains_unresolved_attempt",
            }
        consultation_rows = consultations if isinstance(consultations, list) else []
        all_completed = bool(consultation_rows) and all(
            isinstance(item, Mapping) and item.get("status") == "completed"
            for item in consultation_rows
        )
        structured_stages_available = (
            isinstance(comparison, Mapping)
            and comparison.get("status") == "available"
            and isinstance(recommendation, Mapping)
            and recommendation.get("status") == "available"
        )
        if all_completed and structured_stages_available:
            return {
                **base,
                "classification": "terminal_completed",
                "recovery_action": "retain_completed_result",
                "reason_code": "persisted_terminal_artifacts_agree",
            }
        return {
            **base,
            "classification": "evidence_inconsistent",
            "recovery_action": "hold",
            "reason_code": ("completed_status_contains_unresolved_attempt" if unresolved_attempt else "completed_status_missing_required_persisted_artifacts"),
        }

    # "running", old "failed", and explicit "outcome_unknown" are all
    # ambiguous: the legacy route may have dispatched provider work before
    # the process failed. No age/lease heuristic can prove otherwise.
    return {
        **base,
        "classification": "outcome_unknown",
        "recovery_action": "hold_for_authoritative_reconciliation",
        "reason_code": (
            "interrupted_or_legacy_failed_run_without_authoritative_receipt"
            if status in {"running", "failed", "outcome_unknown"}
            else "unrecognized_or_incomplete_persisted_run_state"
        ),
    }
