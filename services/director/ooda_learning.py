"""OODA learning from verified outcomes.

Only verified, independent cycles become learning signals. A signal may create
a policy proposal, but the proposal requires explicit human review, approval and
activation. Learning and proposals never mutate policy or grant authority.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence


OODA_SCHEMA = "kdo.ooda-cycle.v1"
PROPOSAL_SCHEMA = "kdo.policy-proposal.v1"
PROPOSAL_STATES = frozenset(
    {"PROPOSED", "APPROVED", "REJECTED", "ACTIVE", "ROLLED_BACK"}
)
OUTCOME_VALUES = {"success": 1.0, "partial": 0.5, "failure": 0.0}


class OODALearningError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any, name: str, *, limit: int = 256) -> str:
    value = str(value or "").strip()
    if not value:
        raise OODALearningError(f"{name}_required")
    if len(value) > limit:
        raise OODALearningError(f"{name}_too_long")
    return value


@dataclass(frozen=True)
class OODACycle:
    cycle_id: str
    workspace_id: str
    mission_id: str
    task_id: str
    capability: str
    observation: str
    orientation: str
    decision: str
    action: str
    outcome: str
    verified: bool
    independent: bool
    evidence_refs: tuple[str, ...]
    recorded_at: str = field(default_factory=_now)
    schema_version: str = OODA_SCHEMA
    verification: Any = None

    def __post_init__(self) -> None:
        for name in (
            "cycle_id",
            "workspace_id",
            "mission_id",
            "task_id",
            "capability",
            "observation",
            "orientation",
            "decision",
            "action",
        ):
            _text(getattr(self, name), f"ooda_{name}")
        if self.outcome not in OUTCOME_VALUES:
            raise OODALearningError("ooda_outcome_invalid")
        if not isinstance(self.verified, bool) or not isinstance(self.independent, bool):
            raise OODALearningError("ooda_verification_flags_invalid")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_refs):
            raise OODALearningError("ooda_evidence_refs_invalid")

    def admissible(self) -> bool:
        return self.verified and self.independent and bool(self.evidence_refs)


@dataclass(frozen=True)
class LearningSignal:
    signal_id: str
    cycle_id: str
    workspace_id: str
    mission_id: str
    task_id: str
    capability: str
    value: float
    evidence_refs: tuple[str, ...]
    recorded_at: str = field(default_factory=_now)
    schema_version: str = "kdo.ooda-learning-signal.v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "signal_id": self.signal_id,
            "cycle_id": self.cycle_id,
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "capability": self.capability,
            "value": self.value,
            "evidence_refs": list(self.evidence_refs),
            "recorded_at": self.recorded_at,
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class PolicyProposal:
    proposal_id: str
    workspace_id: str
    signal_id: str
    change: str
    status: str
    reviewed_by: str | None = None
    review_reason: str | None = None
    rollback_to: str | None = None
    schema_version: str = PROPOSAL_SCHEMA

    def __post_init__(self) -> None:
        _text(self.proposal_id, "proposal_id")
        _text(self.workspace_id, "proposal_workspace_id")
        _text(self.signal_id, "proposal_signal_id")
        _text(self.change, "proposal_change", limit=2000)
        if self.status not in PROPOSAL_STATES:
            raise OODALearningError("proposal_status_invalid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "proposal_id": self.proposal_id,
            "workspace_id": self.workspace_id,
            "signal_id": self.signal_id,
            "change": self.change,
            "status": self.status,
            "reviewed_by": self.reviewed_by,
            "review_reason": self.review_reason,
            "rollback_to": self.rollback_to,
            "execution_authority_granted": False,
        }


class OODALearner:
    def __init__(self, *, verification_authority: Any = None, evidence_registry: Any = None) -> None:
        self.verification_authority = verification_authority
        self.evidence_registry = evidence_registry
        self._signals: dict[str, LearningSignal] = {}
        self._by_cycle: dict[str, str] = {}
        self._proposals: dict[str, PolicyProposal] = {}
        self._quarantine: list[dict[str, Any]] = []

    def _has_trusted_evidence(self, cycle: OODACycle) -> bool:
        from services.director.evidence_verification import VerificationRecord

        verification = cycle.verification
        if not isinstance(verification, VerificationRecord):
            return False
        if self.verification_authority is None or self.evidence_registry is None:
            return False
        if (
            verification.result != "PASS"
            or verification.independent is not True
            or not verification.producer_id
            or verification.verifier_id == verification.producer_id
            or verification.workspace_id != cycle.workspace_id
            or verification.mission_id != cycle.mission_id
            or verification.task_id != cycle.task_id
            or not set(cycle.evidence_refs).issubset(set(verification.evidence_refs))
            or not self.verification_authority.is_issued(verification)
        ):
            return False
        try:
            self.evidence_registry.validate_refs(
                tuple(cycle.evidence_refs),
                workspace_id=cycle.workspace_id,
                mission_id=cycle.mission_id,
                task_id=cycle.task_id,
                checked_evidence_hashes=tuple(verification.checked_evidence_hashes),
            )
        except Exception:
            return False
        return True

    def ingest(self, cycle: OODACycle) -> LearningSignal | None:
        if not cycle.admissible() or not self._has_trusted_evidence(cycle):
            self._quarantine.append(
                {
                    "cycle_id": cycle.cycle_id,
                    "reason": "unverified_or_non_independent",
                }
            )
            return None
        existing = self._by_cycle.get(cycle.cycle_id)
        if existing:
            return self._signals[existing]
        signal = LearningSignal(
            signal_id="signal:" + hashlib.sha256(cycle.cycle_id.encode()).hexdigest()[:32],
            cycle_id=cycle.cycle_id,
            workspace_id=cycle.workspace_id,
            mission_id=cycle.mission_id,
            task_id=cycle.task_id,
            capability=cycle.capability,
            value=OUTCOME_VALUES[cycle.outcome],
            evidence_refs=cycle.evidence_refs,
        )
        self._signals[signal.signal_id] = signal
        self._by_cycle[cycle.cycle_id] = signal.signal_id
        return signal

    def restore_signals(
        self, records: Sequence[Mapping[str, Any]]
    ) -> None:
        """Restore durable OODA signals without manufacturing new observations."""
        for raw in records or ():
            if not isinstance(raw, Mapping):
                continue
            try:
                signal = LearningSignal(
                    signal_id=str(raw.get("signal_id") or ""),
                    cycle_id=str(raw.get("cycle_id") or ""),
                    workspace_id=str(raw.get("workspace_id") or ""),
                    mission_id=str(raw.get("mission_id") or ""),
                    task_id=str(raw.get("task_id") or ""),
                    capability=str(raw.get("capability") or ""),
                    value=float(raw.get("value")),
                    evidence_refs=tuple(
                        str(value) for value in (raw.get("evidence_refs") or ())
                    ),
                    recorded_at=str(raw.get("recorded_at") or _now()),
                    schema_version=str(
                        raw.get("schema_version") or "kdo.ooda-learning-signal.v1"
                    ),
                )
            except Exception as exc:
                raise OODALearningError("persisted_ooda_signal_invalid") from exc
            if not 0.0 <= signal.value <= 1.0:
                raise OODALearningError("persisted_ooda_signal_value_invalid")
            existing_id = self._by_cycle.get(signal.cycle_id)
            if existing_id and existing_id != signal.signal_id:
                raise OODALearningError("persisted_ooda_cycle_identity_conflict")
            self._signals[signal.signal_id] = signal
            self._by_cycle[signal.cycle_id] = signal.signal_id

    def signals_for(self, workspace_id: str) -> tuple[LearningSignal, ...]:
        return tuple(
            signal
            for signal in self._signals.values()
            if signal.workspace_id == str(workspace_id)
        )

    @property
    def quarantine(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._quarantine)

    def propose(
        self,
        *,
        signal_id: str,
        change: str,
        rollback_to: str | None = None,
    ) -> PolicyProposal:
        signal = self._signals.get(str(signal_id))
        if signal is None:
            raise OODALearningError("proposal_signal_not_found")
        proposal = PolicyProposal(
            proposal_id="proposal:" + hashlib.sha256(
                f"{signal.signal_id}:{change}".encode()
            ).hexdigest()[:32],
            workspace_id=signal.workspace_id,
            signal_id=signal.signal_id,
            change=_text(change, "proposal_change", limit=2000),
            status="PROPOSED",
            rollback_to=str(rollback_to).strip() if rollback_to else None,
        )
        self._proposals[proposal.proposal_id] = proposal
        return proposal

    def review(
        self,
        *,
        proposal_id: str,
        reviewer: str,
        approve: bool,
        reason: str,
    ) -> PolicyProposal:
        proposal = self._proposal(proposal_id)
        if proposal.status != "PROPOSED":
            raise OODALearningError("proposal_not_reviewable")
        updated = replace(
            proposal,
            status="APPROVED" if approve else "REJECTED",
            reviewed_by=_text(reviewer, "proposal_reviewer"),
            review_reason=_text(reason, "proposal_review_reason", limit=1000),
        )
        self._proposals[proposal_id] = updated
        return updated

    def activate(self, *, proposal_id: str, activated_by: str) -> PolicyProposal:
        proposal = self._proposal(proposal_id)
        if proposal.status != "APPROVED":
            raise OODALearningError("proposal_not_approved")
        _text(activated_by, "proposal_activated_by")
        updated = replace(proposal, status="ACTIVE")
        self._proposals[proposal_id] = updated
        return updated

    def rollback(
        self, *, proposal_id: str, rolled_back_by: str, reason: str
    ) -> PolicyProposal:
        proposal = self._proposal(proposal_id)
        if proposal.status != "ACTIVE":
            raise OODALearningError("proposal_not_active")
        _text(rolled_back_by, "proposal_rolled_back_by")
        updated = replace(
            proposal,
            status="ROLLED_BACK",
            review_reason=_text(reason, "proposal_rollback_reason", limit=1000),
        )
        self._proposals[proposal_id] = updated
        return updated

    def proposal(self, proposal_id: str) -> PolicyProposal | None:
        return self._proposals.get(str(proposal_id))

    def _proposal(self, proposal_id: str) -> PolicyProposal:
        proposal = self._proposals.get(str(proposal_id))
        if proposal is None:
            raise OODALearningError("proposal_not_found")
        return proposal


__all__ = [
    "LearningSignal",
    "OODACycle",
    "OODALearner",
    "OODALearningError",
    "PolicyProposal",
    "PROPOSAL_STATES",
]
