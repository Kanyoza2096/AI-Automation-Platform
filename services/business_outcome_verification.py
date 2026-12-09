"""Trusted business-outcome verification.

The provider adapter is a server-wired integration, never request data. It must
fetch a measurement from its authoritative provider and return the complete
lineage envelope. This module validates that envelope against a persisted
workspace-scoped objective contract and governed decision before issuing the
internal capability consumed by outcome_feedback.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Protocol

from core.business_outcome_capability import _issue_business_outcome_verification


class BusinessOutcomeVerificationError(PermissionError):
    pass


class AuthoritativeMeasurementProvider(Protocol):
    async def fetch_measurement(
        self, *, workspace_id: str, decision_id: str, objective_id: str,
        metric: str, since: datetime,
    ) -> Mapping[str, Any]: ...


def _first(result: Any) -> Mapping[str, Any] | None:
    data = getattr(result, "data", None)
    if isinstance(data, list):
        return data[0] if data else None
    return data if isinstance(data, Mapping) else None


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise BusinessOutcomeVerificationError("measurement_timestamp_missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BusinessOutcomeVerificationError("measurement_timestamp_invalid") from exc
    if parsed.tzinfo is None:
        raise BusinessOutcomeVerificationError("measurement_timestamp_must_be_timezone_aware")
    return parsed.astimezone(timezone.utc)


async def verify_and_record_business_outcome(
    *,
    db: Any,
    provider: AuthoritativeMeasurementProvider,
    workspace_id: str,
    decision_id: str,
    objective_id: str,
) -> dict[str, Any]:
    """Fetch, validate and persist a measured business outcome.

    `provider` must be injected by trusted server composition. Never construct
    it from an HTTP request, event payload, or user-provided evidence object.
    """
    ws = str(workspace_id or "").strip()
    dec_id = str(decision_id or "").strip()
    obj_id = str(objective_id or "").strip()
    if not ws or ws in {"default", "platform"} or not dec_id or not obj_id:
        raise BusinessOutcomeVerificationError("tenant_decision_and_objective_required")
    if db is None or provider is None:
        raise BusinessOutcomeVerificationError("authoritative_measurement_source_unavailable")

    from core.decision_gate import decision_gate
    decision = decision_gate.get(dec_id)
    if decision is None or str(getattr(decision, "workspace_id", "")) != ws:
        raise BusinessOutcomeVerificationError("governed_decision_workspace_mismatch")
    decision_metadata = getattr(decision, "metadata", {}) or {}
    bound_objective = str(decision_metadata.get("objective_id") or "").strip()
    if bound_objective != obj_id:
        raise BusinessOutcomeVerificationError("decision_objective_binding_mismatch")

    contract = _first(
        db.table("business_outcome_measurement_contracts")
        .select("*")
        .eq("workspace_id", ws)
        .eq("objective_id", obj_id)
        .eq("enabled", True)
        .limit(1)
        .execute()
    )
    if contract is None:
        raise BusinessOutcomeVerificationError("active_measurement_contract_not_found")
    metric = str(contract.get("metric") or "").strip()
    comparator = str(contract.get("comparator") or "").strip()
    if not metric or comparator not in {"gte", "lte", "eq"}:
        raise BusinessOutcomeVerificationError("measurement_contract_invalid")
    try:
        target = float(contract.get("target_value"))
        max_age = int(contract.get("measurement_window_seconds"))
    except (TypeError, ValueError) as exc:
        raise BusinessOutcomeVerificationError("measurement_contract_invalid") from exc
    if max_age <= 0:
        raise BusinessOutcomeVerificationError("measurement_window_invalid")

    now = datetime.now(timezone.utc)
    measured = await provider.fetch_measurement(
        workspace_id=ws, decision_id=dec_id, objective_id=obj_id,
        metric=metric, since=now - timedelta(seconds=max_age),
    )
    if not isinstance(measured, Mapping):
        raise BusinessOutcomeVerificationError("authoritative_measurement_missing")
    expected = {
        "workspace_id": ws, "decision_id": dec_id,
        "objective_id": obj_id, "metric": metric,
    }
    for key, value in expected.items():
        if str(measured.get(key) or "") != value:
            raise BusinessOutcomeVerificationError(f"measurement_{key}_mismatch")
    measurement_id = str(measured.get("measurement_id") or "").strip()
    provider_name = str(measured.get("provider") or "").strip()
    evidence_ref = str(measured.get("evidence_ref") or "").strip()
    if not measurement_id or not provider_name or not evidence_ref:
        raise BusinessOutcomeVerificationError("measurement_provenance_incomplete")
    try:
        value = float(measured.get("value"))
    except (TypeError, ValueError) as exc:
        raise BusinessOutcomeVerificationError("measurement_value_invalid") from exc
    if not (value == value and abs(value) != float("inf")):
        raise BusinessOutcomeVerificationError("measurement_value_invalid")
    measured_at = _parse_timestamp(measured.get("measured_at"))
    age = (now - measured_at).total_seconds()
    if age < -60 or age > max_age:
        raise BusinessOutcomeVerificationError("measurement_outside_freshness_window")

    success = value >= target if comparator == "gte" else value <= target if comparator == "lte" else value == target
    if comparator == "gte":
        score = min(1.0, max(0.0, value / target)) if target > 0 else (1.0 if success else 0.0)
    elif comparator == "lte":
        score = 1.0 if success else max(0.0, min(1.0, target / value)) if value > 0 and target >= 0 else 0.0
    else:
        score = 1.0 if success else 0.0
    outcome = "success" if success else "failure"

    capability = _issue_business_outcome_verification(
        workspace_id=ws, decision_id=dec_id, objective_id=obj_id,
        metric=metric, measured_value=value, target_value=target,
        measurement_id=measurement_id, provider=provider_name,
        measured_at=measured_at.isoformat(), outcome=outcome,
        score=score, evidence_ref=evidence_ref,
    )
    from core.outcome_feedback import record_action_outcome
    return await record_action_outcome(
        outcome=outcome, decision_id=dec_id, workspace_id=ws,
        score=score, source="trusted_business_outcome_verifier",
        verified=True, outcome_kind="business_outcome",
        evidence_refs=(evidence_ref,),
        business_verification=capability,
        metadata={
            "objective_id": obj_id,
            "metric": metric,
            "measured_value": value,
            "target_value": target,
            "measurement_scope": str(measured.get("measurement_scope") or "provider_defined"),
        },
    )
