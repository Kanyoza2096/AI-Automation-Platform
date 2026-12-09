"""Unforgeable-in-process capability for verified business outcomes.

Only the business-outcome verifier should issue this capability. API payloads,
provenance dictionaries, and event-bus messages are never capabilities.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

_ISSUER_SEAL = object()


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
    return BusinessOutcomeVerification(_seal=_ISSUER_SEAL, **values)
