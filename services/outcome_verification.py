"""Server-only verification of durable Action Kernel execution receipts.

This verifier proves that a governed provider action completed. It does not
verify a business KPI, customer conversion, objective success, or engagement
outcome. Those require a separate business-outcome observation and verifier.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any, Mapping

from core.outcome_feedback import record_action_outcome
from services.receipt_protocol import canonical_action_type


class OutcomeVerificationError(PermissionError):
    pass


@dataclass(frozen=True)
class TrustedOutcomeVerification:
    """Server-issued verification record, never accepted from a mapping."""

    outcome: str
    decision_id: str
    correlation_id: str
    intent_id: str
    execution_id: str
    evidence_refs: tuple[str, ...]
    provider_object_id: str
    score: float | None = None
    reason: str = "server_execution_receipt_verifier"
    outcome_kind: str = "execution_receipt"
    business_outcome_verified: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _first(result: Any) -> Mapping[str, Any] | None:
    data = getattr(result, "data", None)
    if isinstance(data, list):
        return data[0] if data else None
    return data if isinstance(data, Mapping) else None


def _mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, Mapping) else {}
    return {}


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise OutcomeVerificationError(reason)


async def verify_and_record_outcome(
    *,
    db: Any,
    workspace_id: str,
    intent_id: str,
    outcome: str | None = None,
    score: float | None = None,
    decision_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    # The database path below accepts successful receipts only. The result is
    # therefore derived from ledger truth, never from caller-selected labels.
    if outcome not in (None, "success"):
        raise OutcomeVerificationError("caller_outcome_mismatch")
    if score is not None:
        raise OutcomeVerificationError("execution_receipt_cannot_set_business_score")
    if db is None:
        raise OutcomeVerificationError("durable_outbox_unavailable")
    if not str(workspace_id or "").strip() or not str(intent_id or "").strip():
        raise OutcomeVerificationError("workspace_and_intent_required")

    outbox = _first(
        db.table("action_outbox")
        .select("*")
        .eq("intent_id", intent_id)
        .eq("workspace_id", workspace_id)
        .limit(1)
        .execute()
    )
    _require(outbox is not None, "outbox_receipt_not_found")
    _require(
        str(outbox.get("status") or "") in {"succeeded", "completed"},
        "outbox_not_terminal_success",
    )
    outbox_decision = str(outbox.get("decision_id") or "").strip()
    outbox_correlation = str(outbox.get("correlation_id") or "").strip()
    _require(bool(outbox_decision), "outbox_decision_lineage_missing")
    _require(bool(outbox_correlation), "outbox_correlation_lineage_missing")
    if decision_id is not None:
        _require(str(decision_id) == outbox_decision, "decision_lineage_mismatch")
    if correlation_id is not None:
        _require(str(correlation_id) == outbox_correlation, "correlation_lineage_mismatch")

    execution_id = str(outbox.get("execution_id") or "").strip()
    action_type = str(outbox.get("action_type") or "").strip()
    idempotency_key = str(outbox.get("idempotency_key") or "").strip()
    _require(bool(execution_id), "execution_receipt_not_found")
    _require(bool(action_type), "outbox_action_type_missing")
    _require(bool(idempotency_key), "outbox_idempotency_key_missing")
    canonical_outbox_action = canonical_action_type(action_type)

    ledger = _first(
        db.table("external_execution_ledger")
        .select("*")
        .eq("execution_id", execution_id)
        .limit(1)
        .execute()
    )
    _require(ledger is not None, "execution_ledger_receipt_not_found")
    _require(
        str(ledger.get("status") or "") in {"succeeded", "completed"},
        "execution_ledger_not_terminal_success",
    )
    _require(
        str(ledger.get("workspace_id") or "") == str(workspace_id),
        "ledger_workspace_mismatch",
    )
    _require(
        str(ledger.get("execution_id") or "") == execution_id,
        "ledger_execution_mismatch",
    )
    # The kernel records action.<action_type> while the outbox stores the bare
    # action type. Bind through the canonical unprefixed identity, exactly.
    _require(
        bool(canonical_outbox_action)
        and canonical_action_type(ledger.get("action")) == canonical_outbox_action,
        "ledger_action_mismatch",
    )
    # Exact, non-empty idempotency equality. Never fall back to the outbox key
    # when the ledger row omits its own key: that would certify an unbound row.
    ledger_idempotency_key = str(ledger.get("idempotency_key") or "").strip()
    _require(bool(ledger_idempotency_key), "ledger_idempotency_missing")
    _require(ledger_idempotency_key == idempotency_key, "ledger_idempotency_mismatch")

    provider_object_id = str(ledger.get("provider_object_id") or "").strip()
    _require(bool(provider_object_id), "provider_object_id_missing")

    evidence = _mapping(ledger.get("evidence"))
    _require(bool(evidence), "ledger_evidence_missing")
    # Required lineage. Missing keys fail closed; legacy evidence without the
    # full server-written lineage is explicitly unverified, never guessed.
    _require(
        str(evidence.get("intent_id") or "") == intent_id,
        "ledger_intent_lineage_mismatch",
    )
    _require(
        str(evidence.get("decision_id") or "") == outbox_decision,
        "ledger_decision_lineage_mismatch",
    )
    _require(
        str(evidence.get("correlation_id") or "") == outbox_correlation,
        "ledger_correlation_lineage_mismatch",
    )
    _require(
        str(evidence.get("status") or "") in {"succeeded", "completed"},
        "provider_receipt_not_successful",
    )
    _require(evidence.get("receipt_verified") is True, "provider_receipt_not_verified")
    _require(evidence.get("replayed") is not True, "replayed_receipt_not_new_success")
    _require(
        bool(str(evidence.get("action_type") or "").strip())
        and canonical_action_type(evidence.get("action_type")) == canonical_outbox_action,
        "ledger_action_type_lineage_mismatch",
    )
    _require(
        str(evidence.get("execution_id") or "") == execution_id,
        "ledger_execution_id_lineage_mismatch",
    )
    _require(
        bool(str(evidence.get("idempotency_key") or "").strip())
        and str(evidence.get("idempotency_key")) == idempotency_key,
        "ledger_idempotency_lineage_mismatch",
    )
    evidence_object_id = str(evidence.get("provider_object_id") or "").strip()
    _require(bool(evidence_object_id), "provider_object_id_lineage_missing")
    _require(
        evidence_object_id == provider_object_id,
        "provider_object_id_mismatch",
    )

    refs = (f"action_outbox:{intent_id}", f"execution_ledger:{execution_id}")
    verified_execution_outcome = "success"
    provenance = {
        "intent_id": intent_id,
        "execution_id": execution_id,
        "action_type": action_type,
        "decision_id": outbox_decision,
        "correlation_id": outbox_correlation,
        "provider_object_id": provider_object_id,
        "verified_by": "server_execution_receipt_verifier",
        "outcome_kind": "execution_receipt",
        "business_outcome_verified": False,
    }
    recorded = await record_action_outcome(
        outcome=verified_execution_outcome,
        decision_id=outbox_decision,
        correlation_id=outbox_correlation,
        workspace_id=workspace_id,
        score=None,
        source="server_execution_receipt_verifier",
        outcome_kind="execution_receipt",
        verified=True,
        evidence_refs=refs,
        provenance=provenance,
        metadata={
            "outcome_kind": "execution_receipt",
            "business_outcome_verified": False,
            "business_outcome_learning_eligible": False,
        },
    )
    recorded["trusted_record"] = TrustedOutcomeVerification(
        outcome=verified_execution_outcome,
        decision_id=outbox_decision,
        correlation_id=outbox_correlation,
        intent_id=intent_id,
        execution_id=execution_id,
        evidence_refs=refs,
        provider_object_id=provider_object_id,
        score=None,
        reason="server_execution_receipt_verifier",
        outcome_kind="execution_receipt",
        business_outcome_verified=False,
    )
    return recorded
