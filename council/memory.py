"""Outcome memory for the Democracy Engine."""

from __future__ import annotations

from collections import deque
from typing import List, Optional

from council.models import DecisionState, OutcomeRecord


class OutcomeMemory:
    """Stores real-world outcomes for learning."""
    
    def __init__(self, max_entries: int = 1000):
        self._records: deque = deque(maxlen=max_entries)
    
    def record(
        self,
        proposal_id: str,
        decision: DecisionState,
        actual_outcome: str,
        success_metric: float = 0.5,
        notes: str = "",
        *,
        verified: bool = False,
        outcome_kind: str = "operator_observation",
        workspace_id: Optional[str] = None,
        evidence_refs=(),
        provenance=None,
    ) -> None:
        """Store an observation; verification must come from the server verifier."""
        refs = tuple(str(ref).strip() for ref in (evidence_refs or ()) if str(ref).strip())
        trusted_provenance = dict(provenance or {})
        trusted = bool(
            verified is True
            and bool(str(workspace_id or "").strip())
            and outcome_kind == "business_outcome"
            and refs
            and trusted_provenance.get("verified_by") == "server_business_outcome_verifier"
            and trusted_provenance.get("verifier") == "business_outcome_verification_service"
            and all(str(trusted_provenance.get(key) or "").strip() for key in (
                "objective_id", "metric", "measurement_id", "provider", "measured_at"
            ))
        )
        self._records.append(OutcomeRecord(
            proposal_id=proposal_id,
            decision=decision,
            actual_outcome=actual_outcome,
            success_metric=success_metric,
            notes=notes,
            verified=trusted,
            outcome_kind=outcome_kind if trusted else "operator_observation",
            workspace_id=str(workspace_id).strip() if workspace_id else None,
            evidence_refs=refs if trusted else (),
            provenance=trusted_provenance if trusted else {},
        ))
    
    def get_recent(self, limit: int = 50) -> List[OutcomeRecord]:
        """Get recent outcomes."""
        return list(self._records)[-limit:]
    
    @property
    def size(self) -> int:
        return len(self._records)