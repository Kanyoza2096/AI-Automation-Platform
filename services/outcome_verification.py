"""Server-only verification of durable action outcomes.

Public callers may report observations, never verification. This module loads
the authoritative Action Outbox row and execution ledger receipt, validates
workspace/action/decision lineage, and only then records a verified outcome.
"""
from __future__ import annotations

from typing import Any, Mapping

from core.outcome_feedback import record_action_outcome


class OutcomeVerificationError(PermissionError):
    pass


def _first(result: Any) -> Mapping[str, Any] | None:
    data = getattr(result, "data", None)
    if isinstance(data, list):
        return data[0] if data else None
    return data if isinstance(data, Mapping) else None


async def verify_and_record_outcome(
    *,
    db: Any,
    workspace_id: str,
    intent_id: str,
    outcome: str,
    score: float | None = None,
    decision_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    if db is None:
        raise OutcomeVerificationError("durable_outbox_unavailable")
    if not workspace_id.strip() or not intent_id.strip():
        raise OutcomeVerificationError("workspace_and_intent_required")

    outbox = _first(
        db.table("action_outbox")
        .select("*")
        .eq("intent_id", intent_id)
        .eq("workspace_id", workspace_id)
        .limit(1)
        .execute()
    )
    if outbox is None:
        raise OutcomeVerificationError("outbox_receipt_not_found")
    if str(outbox.get("status") or "") not in {"succeeded", "completed"}:
        raise OutcomeVerificationError("outbox_not_terminal_success")
    if decision_id and str(outbox.get("decision_id") or "") != decision_id:
        raise OutcomeVerificationError("decision_lineage_mismatch")
    if correlation_id and str(outbox.get("correlation_id") or "") != correlation_id:
        raise OutcomeVerificationError("correlation_lineage_mismatch")

    execution_id = str(outbox.get("execution_id") or "").strip()
    if not execution_id:
        raise OutcomeVerificationError("execution_receipt_not_found")
    ledger = _first(
        db.table("external_execution_ledger")
        .select("*")
        .eq("execution_id", execution_id)
        .limit(1)
        .execute()
    )
    if ledger is None:
        raise OutcomeVerificationError("execution_ledger_receipt_not_found")
    if str(ledger.get("status") or "") not in {"succeeded", "completed"}:
        raise OutcomeVerificationError("execution_ledger_not_terminal_success")

    refs = (f"action_outbox:{intent_id}", f"execution_ledger:{execution_id}")
    return await record_action_outcome(
        outcome=outcome,
        decision_id=decision_id or outbox.get("decision_id"),
        correlation_id=correlation_id or outbox.get("correlation_id"),
        workspace_id=workspace_id,
        score=score,
        source="server_outcome_verifier",
        verified=True,
        evidence_refs=refs,
        provenance={
            "intent_id": intent_id,
            "execution_id": execution_id,
            "action_type": outbox.get("action_type"),
            "verified_by": "server_outcome_verifier",
        },
    )
