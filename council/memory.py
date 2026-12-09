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
        verification=None,
    ) -> None:
        """Store an observation; only a process-issued capability is trusted."""
        from core.business_outcome_capability import BusinessOutcomeVerification
        refs = tuple(str(ref).strip() for ref in (evidence_refs or ()) if str(ref).strip())
        trusted = bool(
            verified is True
            and bool(str(workspace_id or "").strip())
            and outcome_kind == "business_outcome"
            and isinstance(verification, BusinessOutcomeVerification)
            and verification.is_valid_for(workspace_id=str(workspace_id), decision_id=str(proposal_id))
            and refs == (verification.evidence_ref,)
        )
        trusted_provenance = verification.provenance() if trusted else {}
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