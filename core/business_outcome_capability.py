"""Unforgeable-in-process capability for verified business outcomes.

Only the business-outcome verifier should issue this capability. API payloads,
provenance dictionaries, and event-bus messages are never capabilities.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

_ISSUER_SEAL = object()
_ISSUED_CAPABILITIES: dict[tuple[str, str, str], "BusinessOutcomeVerification"] = {}


@dataclass(frozen=True, init=False)
class BusinessOutcomeVerification:
    workspace_id: str
    decision_id: str
    objective_id: str
    metric: str
    measured_value: float
    target_value: float
    measurement_id: str
    provider: str
    measured_at: str
    outcome: str
    score: float
    evidence_ref: str
    _seal: Any

    def __init__(
        self, *, _seal: Any, workspace_id: str, decision_id: str,
        objective_id: str, metric: str, measured_value: float,
        target_value: float, measurement_id: str, provider: str,
        measured_at: str, outcome: str, score: float, evidence_ref: str,
    ) -> None:
        if _seal is not _ISSUER_SEAL:
            raise PermissionError("Business outcome verification is verifier-issued only")
        for name, value in locals().copy().items():
            if name not in {"self", "_seal"}:
                object.__setattr__(self, name, value)
        object.__setattr__(self, "_seal", _seal)

    def is_valid_for(self, *, workspace_id: str, decision_id: str) -> bool:
        return (
            self._seal is _ISSUER_SEAL
            and self.workspace_id == workspace_id
            and self.decision_id == decision_id
        )

    def provenance(self) -> dict[str, str]:
        return {
            "verifier": "business_outcome_verification_service",
            "verified_by": "server_business_outcome_verifier",
            "objective_id": self.objective_id,
            "metric": self.metric,
            "measurement_id": self.measurement_id,
            "provider": self.provider,
            "measured_at": self.measured_at,
        }


def _issue_business_outcome_verification(**values: Any) -> BusinessOutcomeVerification:
    """Private issuer; call only after provider and objective validation."""
    capability = BusinessOutcomeVerification(_seal=_ISSUER_SEAL, **values)
    key = (capability.workspace_id, capability.decision_id, capability.measurement_id)
    _ISSUED_CAPABILITIES[key] = capability
    if len(_ISSUED_CAPABILITIES) > 4096:
        _ISSUED_CAPABILITIES.pop(next(iter(_ISSUED_CAPABILITIES)))
    return capability


def is_registered_business_outcome_event(payload: Any) -> bool:
    """Validate an in-process event against a capability issued by this process."""
    if not isinstance(payload, dict):
        return False
    provenance = payload.get("provenance")
    if not isinstance(provenance, dict):
        return False
    key = (
        str(payload.get("workspace_id") or ""),
        str(payload.get("decision_id") or ""),
        str(provenance.get("measurement_id") or ""),
    )
    capability = _ISSUED_CAPABILITIES.get(key)
    if capability is None:
        return False
    return (
        payload.get("outcome") == capability.outcome
        and payload.get("score") == capability.score
        and payload.get("outcome_kind") == "business_outcome"
        and payload.get("business_outcome_verified") is True
        and payload.get("verified_outcome") is True
        and payload.get("evidence_refs") == [capability.evidence_ref]
        and provenance == capability.provenance()
    )
