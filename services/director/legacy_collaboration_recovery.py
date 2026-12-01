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
    attempt_receipts: list[Mapping[str, Any]] | None = None,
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

    def _attempt_marker_requires_hold(value: Any) -> bool:
        # Persisted JSON can be malformed or contain a non-string marker.
        # Never let unhashable values escape assessment or be treated as proof.
        if value is None:
            return False
        if not isinstance(value, str):
            return True
        if value in {"dispatching", "outcome_unknown"}:
            return True
        return value not in {"prepared", "result_persisted"}

    def _exchange_unresolved(exchange: Any) -> bool:
        if not isinstance(exchange, Mapping):
            return True
        status = exchange.get("status")
        if not isinstance(status, str):
            return True
        if status not in {
            "question_pending", "awaiting_response", "answered",
            "unavailable", "failed", "outcome_unknown",
        }:
            return True
        if status in {"question_pending", "awaiting_response", "failed", "outcome_unknown"}:
            return True
        return any(
            _attempt_marker_requires_hold(exchange.get(key))
            for key in ("question_attempt_status", "answer_attempt_status")
        )

    def _consultation_unresolved(item: Any) -> bool:
        if not isinstance(item, Mapping):
            return True
        status = item.get("status")
        if not isinstance(status, str):
            return True
        if status not in {
            "completed", "unavailable", "partial",
            "running", "failed", "outcome_unknown",
        }:
            return True
        if status in {"running", "failed", "outcome_unknown"}:
            return True
        if _attempt_marker_requires_hold(item.get("attempt_status")):
            return True
        for key in ("follow_up_questions", "follow_up_responses"):
            exchanges = item.get(key)
            if exchanges is None:
                continue
            if not isinstance(exchanges, list):
                return True
            if any(_exchange_unresolved(exchange) for exchange in exchanges):
                return True
        return False

    def _stage_attempt_requires_hold(value: Any) -> bool:
        if value is None:
            return False
        if (
            not isinstance(value, Mapping)
            or "status" not in value
            or value.get("status") is None
        ):
            return True
        return _attempt_marker_requires_hold(value.get("status"))

    unresolved_attempt = any(_consultation_unresolved(item) for item in consultation_rows)
    unresolved_stage = any(
        _stage_attempt_requires_hold(summary.get(key))
        for key in ("comparison_attempt", "recommendation_attempt", "synthesis_attempt")
    )
    unresolved_attempt = unresolved_attempt or unresolved_stage

    def _persisted_marker(marker: Any, expected_id: Any = None) -> bool:
        if not isinstance(marker, Mapping):
            return False
        attempt_id = marker.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id.strip():
            return False
        if marker.get("status") != "result_persisted":
            return False
        return expected_id is None or attempt_id == expected_id

    def _persisted_consultation(item: Any) -> bool:
        if not isinstance(item, Mapping):
            return False
        attempt_id = item.get("attempt_id")
        if (
            item.get("status") != "completed"
            or item.get("attempt_status") != "result_persisted"
            or not isinstance(attempt_id, str)
            or not attempt_id
        ):
            return False
        for key in ("follow_up_questions", "follow_up_responses"):
            exchanges = item.get(key) or []
            if not isinstance(exchanges, list):
                return False
            for exchange in exchanges:
                if not isinstance(exchange, Mapping) or exchange.get("status") != "answered":
                    return False
                question_id = exchange.get("question_attempt_id")
                answer_id = exchange.get("answer_attempt_id")
                if (
                    not isinstance(question_id, str) or not question_id
                    or exchange.get("question_attempt_status") != "result_persisted"
                    or not isinstance(answer_id, str) or not answer_id
                    or exchange.get("answer_attempt_status") != "result_persisted"
                ):
                    return False
        return True

    def _durable_attempt_receipts_match(
        required_attempt_ids: list[str],
        expected_request_ids: Mapping[str, Any],
    ) -> bool:
        # Progress JSON and correlation IDs are not provider receipts. Require
        # the separate receipt ledger, exact workspace/run scope, a successful
        # persisted gateway result, and matching provider request identifiers.
        if not isinstance(attempt_receipts, list) or not attempt_receipts:
            return False
        indexed = {}
        for receipt in attempt_receipts:
            if not isinstance(receipt, Mapping):
                return False
            if str(receipt.get("workspace_id") or "") != workspace_id:
                return False
            if str(receipt.get("run_id") or "") != run_id:
                return False
            attempt_id = receipt.get("attempt_id")
            if not isinstance(attempt_id, str) or not attempt_id:
                return False
            if receipt.get("state") != "result_persisted":
                return False
            payload = receipt.get("result_payload")
            if not isinstance(payload, Mapping) or payload.get("ok") is not True:
                return False
            if not isinstance(receipt.get("result_fingerprint"), str):
                return False
            indexed[attempt_id] = receipt
        if not required_attempt_ids or not set(required_attempt_ids).issubset(indexed):
            return False
        for attempt_id, expected_request_id in expected_request_ids.items():
            receipt = indexed.get(attempt_id)
            if receipt is None:
                return False
            actual_request_id = receipt.get("provider_request_id")
            if actual_request_id != expected_request_id:
                return False
        return True

    # A running row can be finalized after restart only when every provider
    # result and every structured stage is durably present in the scoped
    # attempt ledger. Progress markers and correlation IDs alone are not proof.
    if status == "running" and not unresolved_attempt:
        requested = run.get("requested_engines")
        final_synthesis = summary.get("final_synthesis")
        all_consultations_persisted = (
            isinstance(requested, list)
            and bool(requested)
            and len(consultation_rows) == len(requested)
            and all(_persisted_consultation(item) for item in consultation_rows)
            and {item.get("engine") for item in consultation_rows if isinstance(item, Mapping)} == set(requested)
        )
        comparison_marker = summary.get("comparison_attempt")
        recommendation_marker = summary.get("recommendation_attempt")
        synthesis_marker = summary.get("synthesis_attempt")

        def _stage_correlation_matches(marker: Any, stage_result: Any) -> bool:
            if not isinstance(marker, Mapping) or not isinstance(stage_result, Mapping):
                return False
            attempt_id = marker.get("attempt_id")
            correlation_id = stage_result.get("gateway_correlation_id")
            if not isinstance(attempt_id, str) or (
                correlation_id is not None and not isinstance(correlation_id, str)
            ):
                return False
            if stage_result.get("recovery_attempt_status") not in {
                "not_attempted", "result_persisted"
            }:
                return False
            diagnostics = stage_result.get("diagnostics")
            if diagnostics is None:
                return True
            return (
                isinstance(diagnostics, Mapping)
                and diagnostics.get("request_id") == correlation_id
            )

        comparison_persisted = (
            _persisted_marker(comparison_marker)
            and isinstance(comparison, Mapping)
            and _stage_correlation_matches(comparison_marker, comparison)
            and comparison.get("status") in {"available", "unavailable"}
        )
        recommendation_persisted = (
            _persisted_marker(recommendation_marker)
            and isinstance(recommendation, Mapping)
            and _stage_correlation_matches(recommendation_marker, recommendation)
            and recommendation.get("status") in {"available", "unavailable"}
        )
        synthesis_persisted = (
            _persisted_marker(synthesis_marker)
            and isinstance(final_synthesis, Mapping)
            and isinstance(final_synthesis.get("text"), str)
            and bool(final_synthesis.get("text", "").strip())
            and (
                final_synthesis.get("gateway_correlation_id") is None
                or isinstance(final_synthesis.get("gateway_correlation_id"), str)
            )
            and bool(str(final_synthesis.get("provider") or "").strip())
            and bool(str(final_synthesis.get("model") or "").strip())
        )
        required_attempt_ids = []
        expected_request_ids = {}
        for item in consultation_rows:
            if not isinstance(item, Mapping):
                continue
            attempt_id = item.get("attempt_id")
            if isinstance(attempt_id, str):
                required_attempt_ids.append(attempt_id)
                expected_request_ids[attempt_id] = item.get("gateway_correlation_id")
            for key in ("follow_up_questions", "follow_up_responses"):
                exchanges = item.get(key) or []
                if not isinstance(exchanges, list):
                    continue
                for exchange in exchanges:
                    if not isinstance(exchange, Mapping):
                        continue
                    for attempt_key, correlation_key in (
                        ("question_attempt_id", "question_correlation_id"),
                        ("answer_attempt_id", "answer_correlation_id"),
                    ):
                        followup_id = exchange.get(attempt_key)
                        if isinstance(followup_id, str):
                            required_attempt_ids.append(followup_id)
                            expected_request_ids[followup_id] = exchange.get(correlation_key)
        for marker, stage_result, recovery_stage in (
            (comparison_marker, comparison, "evidence_comparison"),
            (recommendation_marker, recommendation, "director_recommendation"),
            (synthesis_marker, final_synthesis, None),
        ):
            if isinstance(marker, Mapping) and isinstance(marker.get("attempt_id"), str):
                stage_attempt_id = marker["attempt_id"]
                required_attempt_ids.append(stage_attempt_id)
                provider_request_id = (
                    stage_result.get("gateway_correlation_id")
                    if isinstance(stage_result, Mapping)
                    else None
                )
                if recovery_stage and isinstance(stage_result, Mapping) and stage_result.get("recovery_attempt_status") == "result_persisted":
                    recovery_attempt_id = f"{run_id}:{recovery_stage}:recovery"
                    required_attempt_ids.append(recovery_attempt_id)
                    expected_request_ids[stage_attempt_id] = None
                    expected_request_ids[recovery_attempt_id] = provider_request_id
                else:
                    expected_request_ids[stage_attempt_id] = provider_request_id
        receipts_prove_results = _durable_attempt_receipts_match(
            required_attempt_ids, expected_request_ids
        )

        if (
            all_consultations_persisted
            and comparison_persisted
            and recommendation_persisted
            and synthesis_persisted
            and receipts_prove_results
        ):
            all_completed = all(
                item.get("status") == "completed"
                and not bool((item.get("sources") or {}).get("partial"))
                for item in consultation_rows
            )
            terminal_status = (
                "completed"
                if all_completed
                and comparison.get("status") == "available"
                and recommendation.get("status") == "available"
                else "partial"
            )
            return {
                **base,
                "classification": "recoverable_completed" if terminal_status == "completed" else "recoverable_partial",
                "recovery_action": "finalize_persisted_result",
                "terminal_status": terminal_status,
                "reason_code": "all_attempt_results_and_final_synthesis_are_durably_persisted",
            }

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
