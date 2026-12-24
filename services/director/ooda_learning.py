"""OODA learning from verified outcomes.

Only verified, independent cycles become learning signals. A signal may create
a policy proposal, but the proposal requires explicit human review, approval and
activation. Learning and proposals never mutate policy or grant authority.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Mapping


OODA_SCHEMA = "kdo.ooda-cycle.v1"
PROPOSAL_SCHEMA = "kdo.policy-proposal.v1"
LEARNING_GRADE_SCHEMA = "kdo.director.learning-grade.v1"
PROPOSAL_STATES = frozenset(
    {"PROPOSED", "APPROVED", "REJECTED", "ACTIVE", "ROLLED_BACK"}
)
OUTCOME_VALUES = {"success": 1.0, "partial": 0.5, "failure": 0.0}

# Cheap, deterministic checks over an engine contribution. They describe how
# usable the artifact is as a learning input; they never describe correctness.
CONTRIBUTION_CRITICAL_CHECKS = ("summary_present", "capability_bound")


def contribution_learning_checks(
    contribution: Any,
) -> tuple[dict[str, bool], tuple[str, ...]]:
    summary = str(getattr(contribution, "summary", "") or "").strip()
    evidence = tuple(getattr(contribution, "evidence", ()) or ())
    findings = tuple(getattr(contribution, "findings", ()) or ())
    recommendations = tuple(getattr(contribution, "recommendations", ()) or ())
    status = str(getattr(contribution, "status", "") or "").strip()
    capability = str(getattr(contribution, "capability", "") or "").strip()
    checks = {
        "summary_present": bool(summary),
        "bounded_summary": 0 < len(summary) <= 4000,
        "evidence_present": bool(evidence),
        "findings_present": bool(findings),
        "recommendations_present": bool(recommendations),
        "status_reported": bool(status),
        "capability_bound": bool(capability),
    }
    return checks, CONTRIBUTION_CRITICAL_CHECKS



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
    verification_id: str = ""
    verifier_id: str = ""
    producer_id: str = ""
    verification_record: Mapping[str, Any] = field(default_factory=dict)
    recorded_at: str = field(default_factory=_now)
    schema_version: str = "kdo.director.ooda-learning-signal.v1"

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
            "verification_id": self.verification_id,
            "verifier_id": self.verifier_id,
            "producer_id": self.producer_id,
            "verification_record": dict(self.verification_record),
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
    activated_by: str | None = None
    rolled_back_by: str | None = None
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
            "activated_by": self.activated_by,
            "rolled_back_by": self.rolled_back_by,
            "rollback_to": self.rollback_to,
            "execution_authority_granted": False,
        }


class OODALearner:
    def __init__(
        self,
        *,
        verification_authority: Any = None,
        evidence_registry: Any = None,
        store: Any = None,
        on_grade: Any = None,
    ) -> None:
        self.verification_authority = verification_authority
        self.evidence_registry = evidence_registry
        self.store = store
        self.on_grade = on_grade
        self._signals: dict[str, LearningSignal] = {}
        self._by_cycle: dict[str, str] = {}
        self._proposals: dict[str, PolicyProposal] = {}
        self._quarantine: list[dict[str, Any]] = []

    @staticmethod
    def _signal_from_dict(value: Mapping[str, Any]) -> LearningSignal:
        return LearningSignal(
            signal_id=str(value.get("signal_id") or ""),
            cycle_id=str(value.get("cycle_id") or ""),
            workspace_id=str(value.get("workspace_id") or ""),
            mission_id=str(value.get("mission_id") or ""),
            task_id=str(value.get("task_id") or ""),
            capability=str(value.get("capability") or ""),
            value=float(value.get("value")),
            evidence_refs=tuple(str(item) for item in value.get("evidence_refs") or ()),
            verification_id=str(value.get("verification_id") or ""),
            verifier_id=str(value.get("verifier_id") or ""),
            producer_id=str(value.get("producer_id") or ""),
            verification_record=dict(value.get("verification_record") or {}),
            recorded_at=str(value.get("recorded_at") or _now()),
            schema_version=str(value.get("schema_version") or "kdo.director.ooda-learning-signal.v1"),
        )

    @staticmethod
    def _proposal_from_dict(value: Mapping[str, Any]) -> PolicyProposal:
        return PolicyProposal(
            proposal_id=str(value.get("proposal_id") or ""),
            workspace_id=str(value.get("workspace_id") or ""),
            signal_id=str(value.get("signal_id") or ""),
            change=str(value.get("change") or ""),
            status=str(value.get("status") or ""),
            reviewed_by=str(value.get("reviewed_by")) if value.get("reviewed_by") is not None else None,
            review_reason=str(value.get("review_reason")) if value.get("review_reason") is not None else None,
            activated_by=str(value.get("activated_by")) if value.get("activated_by") is not None else None,
            rolled_back_by=str(value.get("rolled_back_by")) if value.get("rolled_back_by") is not None else None,
            rollback_to=str(value.get("rollback_to")) if value.get("rollback_to") is not None else None,
            schema_version=str(value.get("schema_version") or PROPOSAL_SCHEMA),
        )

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
        verification = cycle.verification
        signal = LearningSignal(
            signal_id="signal:" + hashlib.sha256(cycle.cycle_id.encode()).hexdigest()[:32],
            cycle_id=cycle.cycle_id,
            workspace_id=cycle.workspace_id,
            mission_id=cycle.mission_id,
            task_id=cycle.task_id,
            capability=cycle.capability,
            value=OUTCOME_VALUES[cycle.outcome],
            evidence_refs=cycle.evidence_refs,
            verification_id=str(getattr(verification, "verification_id", "") or ""),
            verifier_id=str(getattr(verification, "verifier_id", "") or ""),
            producer_id=str(getattr(verification, "producer_id", "") or ""),
            verification_record=verification.to_dict(),
        )
        if self.store is not None:
            try:
                signal = self._signal_from_dict(self.store.record_signal(signal.to_dict()))
            except Exception as exc:
                raise OODALearningError("ooda_signal_persistence_unavailable") from exc
        self._signals[signal.signal_id] = signal
        self._by_cycle[cycle.cycle_id] = signal.signal_id
        return signal

    def signals_for(self, workspace_id: str) -> tuple[LearningSignal, ...]:
        if self.store is not None:
            try:
                persisted = self.store.list_signals(str(workspace_id), limit=100)
                signals = tuple(self._signal_from_dict(item) for item in persisted)
            except Exception as exc:
                raise OODALearningError("ooda_signal_read_unavailable") from exc
            for signal in signals:
                self._signals[signal.signal_id] = signal
                self._by_cycle[signal.cycle_id] = signal.signal_id
            return signals
        return tuple(
            signal
            for signal in self._signals.values()
            if signal.workspace_id == str(workspace_id)
        )

    def record_grade(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        task_id: str,
        cycle_id: str,
        checks: Mapping[str, bool],
        critical: tuple[str, ...] = (),
        source: str = "task_completion",
        raw_confidence: Any = None,
        capability: str = "",
    ) -> dict[str, Any]:
        """Grade a task outcome and persist it as advisory learning evidence.

        A grade is never verification: ``verification_status`` is fixed at
        ``not_verified`` and ``grants_publish_authority`` is always false.
        """
        from .cognition.learning_signals import grade_learning_signal, signals_from_checks

        workspace = str(workspace_id or "").strip()
        if not workspace:
            raise OODALearningError("grade_workspace_required")
        signals = signals_from_checks(checks, critical=critical)
        label = grade_learning_signal(
            mission_id=str(mission_id), task_id=str(task_id), signals=signals
        )
        payload = self._grade_payload(
            label,
            workspace_id=workspace,
            cycle_id=str(cycle_id),
            source=source,
            raw_confidence=raw_confidence,
            capability=capability,
        )
        if self.store is not None and hasattr(self.store, "record_learning_grade"):
            try:
                self.store.record_learning_grade(payload)
            except Exception as exc:
                raise OODALearningError("ooda_grade_write_unavailable") from exc
        if callable(self.on_grade):
            try:
                self.on_grade(payload)
            except Exception:
                pass
        return payload

    def grades_for(self, workspace_id: str) -> tuple[dict[str, Any], ...]:
        if self.store is not None and hasattr(self.store, "list_learning_grades"):
            try:
                return tuple(
                    self.store.list_learning_grades(str(workspace_id), limit=100)
                )
            except Exception as exc:
                raise OODALearningError("ooda_grade_read_unavailable") from exc
        return ()

    @staticmethod
    def _grade_payload(
        label: Any,
        *,
        workspace_id: str,
        cycle_id: str,
        source: str,
        raw_confidence: Any = None,
        capability: str = "",
    ) -> dict[str, Any]:
        digest = hashlib.sha256(
            f"{workspace_id}:{cycle_id}".encode("utf-8")
        ).hexdigest()[:32]
        return {
            "schema_version": LEARNING_GRADE_SCHEMA,
            "grade_id": f"grade:{digest}",
            "cycle_id": cycle_id,
            "workspace_id": workspace_id,
            "mission_id": label.mission_id,
            "task_id": label.task_id,
            "capability": str(capability or ""),
            "grade": label.grade,
            "score": float(label.score),
            "executed_signals": int(label.executed_signals),
            "checks": [signal.to_operator_view() for signal in label.signals],
            "reason_codes": list(label.reason_codes),
            "raw_confidence": (
                None if raw_confidence is None else float(raw_confidence)
            ),
            "verification_status": label.verification_status,
            "grants_publish_authority": False,
            "usable_for_calibration": bool(label.usable_for_calibration),
            "source": source,
        }


    @property
    def quarantine(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._quarantine)

    def propose(
        self,
        *,
        workspace_id: str,
        signal_id: str,
        change: str,
        rollback_to: str | None = None,
    ) -> PolicyProposal:
        workspace = _text(workspace_id, "proposal_workspace", limit=128)
        signal = self._signals.get(str(signal_id))
        if signal is not None and signal.workspace_id != workspace:
            # The cache spans workspaces; never propose against a foreign signal.
            raise OODALearningError("proposal_signal_not_found")
        if signal is None and self.store is not None:
            try:
                persisted_signal = self.store.get_signal(workspace, str(signal_id))
                signal = (
                    self._signal_from_dict(persisted_signal)
                    if isinstance(persisted_signal, Mapping)
                    else None
                )
            except Exception as exc:
                raise OODALearningError("ooda_signal_read_unavailable") from exc
            if signal is not None:
                if signal.workspace_id != workspace:
                    raise OODALearningError("proposal_signal_not_found")
                self._signals[signal.signal_id] = signal
                self._by_cycle[signal.cycle_id] = signal.signal_id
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
        if self.store is not None:
            try:
                proposal = self._proposal_from_dict(
                    self.store.record_proposal(proposal.to_dict())
                )
            except Exception as exc:
                raise OODALearningError("ooda_proposal_persistence_unavailable") from exc
        self._proposals[proposal.proposal_id] = proposal
        return proposal

    def review(
        self,
        *,
        workspace_id: str,
        proposal_id: str,
        reviewer: str,
        approve: bool,
        reason: str,
    ) -> PolicyProposal:
        workspace = _text(workspace_id, "proposal_workspace", limit=128)
        proposal = self._proposal(workspace, proposal_id)
        reviewer_id = _text(reviewer, "proposal_reviewer")
        review_reason = _text(reason, "proposal_review_reason", limit=1000)
        new_status = "APPROVED" if approve else "REJECTED"
        if proposal.status != "PROPOSED":
            if (
                self.store is not None
                and proposal.status == new_status
                and proposal.reviewed_by == reviewer_id
                and proposal.review_reason == review_reason
            ):
                return proposal
            raise OODALearningError("proposal_not_reviewable")
        if self.store is not None:
            try:
                updated = self._proposal_from_dict(
                    self.store.transition_proposal(
                        workspace_id=workspace,
                        proposal_id=proposal.proposal_id,
                        expected_status="PROPOSED",
                        new_status=new_status,
                        actor_id=reviewer_id,
                        reason=review_reason,
                    )
                )
            except Exception as exc:
                raise OODALearningError("ooda_proposal_transition_unavailable") from exc
        else:
            updated = replace(
                proposal,
                status=new_status,
                reviewed_by=reviewer_id,
                review_reason=review_reason,
            )
        self._proposals[proposal_id] = updated
        return updated

    def activate(self, *, workspace_id: str, proposal_id: str, activated_by: str) -> PolicyProposal:
        workspace = _text(workspace_id, "proposal_workspace", limit=128)
        proposal = self._proposal(workspace, proposal_id)
        actor_id = _text(activated_by, "proposal_activated_by")
        if proposal.status != "APPROVED":
            if self.store is not None and proposal.status == "ACTIVE" and proposal.activated_by == actor_id:
                return proposal
            raise OODALearningError("proposal_not_approved")
        if self.store is not None:
            try:
                updated = self._proposal_from_dict(
                    self.store.transition_proposal(
                        workspace_id=workspace,
                        proposal_id=proposal.proposal_id,
                        expected_status="APPROVED",
                        new_status="ACTIVE",
                        actor_id=actor_id,
                        reason="approved proposal activated",
                    )
                )
            except Exception as exc:
                raise OODALearningError("ooda_proposal_transition_unavailable") from exc
        else:
            updated = replace(proposal, status="ACTIVE")
        self._proposals[proposal_id] = updated
        return updated

    def rollback(
        self, *, workspace_id: str, proposal_id: str, rolled_back_by: str, reason: str
    ) -> PolicyProposal:
        workspace = _text(workspace_id, "proposal_workspace", limit=128)
        proposal = self._proposal(workspace, proposal_id)
        actor_id = _text(rolled_back_by, "proposal_rolled_back_by")
        rollback_reason = _text(reason, "proposal_rollback_reason", limit=1000)
        if proposal.status != "ACTIVE":
            if (
                self.store is not None
                and proposal.status == "ROLLED_BACK"
                and proposal.rolled_back_by == actor_id
                and proposal.review_reason == rollback_reason
            ):
                return proposal
            raise OODALearningError("proposal_not_active")
        if self.store is not None:
            try:
                updated = self._proposal_from_dict(
                    self.store.transition_proposal(
                        workspace_id=workspace,
                        proposal_id=proposal.proposal_id,
                        expected_status="ACTIVE",
                        new_status="ROLLED_BACK",
                        actor_id=actor_id,
                        reason=rollback_reason,
                    )
                )
            except Exception as exc:
                raise OODALearningError("ooda_proposal_transition_unavailable") from exc
        else:
            updated = replace(
                proposal,
                status="ROLLED_BACK",
                review_reason=rollback_reason,
            )
        self._proposals[proposal_id] = updated
        return updated

    def proposal(self, workspace_id: str, proposal_id: str) -> PolicyProposal | None:
        workspace = _text(workspace_id, "proposal_workspace", limit=128)
        proposal = self._proposals.get(str(proposal_id))
        if proposal is not None:
            if proposal.workspace_id != workspace:
                return None
            return proposal
        if self.store is None:
            return None
        try:
            persisted = self.store.get_proposal(workspace, str(proposal_id))
        except Exception as exc:
            raise OODALearningError("ooda_proposal_read_unavailable") from exc
        if not isinstance(persisted, Mapping):
            return None
        proposal = self._proposal_from_dict(persisted)
        if proposal.workspace_id != workspace:
            return None
        self._proposals[proposal.proposal_id] = proposal
        return proposal

    def _proposal(self, workspace_id: str, proposal_id: str) -> PolicyProposal:
        proposal = self.proposal(workspace_id, proposal_id)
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
