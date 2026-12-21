"""Native KDO verification engine boundary.

This module belongs to the verifier runtime, not Director orchestration. Its
signing key is injected by the verifier's secret provider and is never loaded
from Director environment/configuration or returned to callers. The engine
persists each signed result before returning it.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import inspect
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, Sequence

from ..director.evidence_verification import (
    EvidenceRecord,
    VerificationRecord,
    build_verification_record,
    sign_verification_record,
)
from .verified_outcomes import (
    OUTCOME_RESULTS,
    AttributionResolution,
    project_verified_outcome,
)


class VerificationEngineError(RuntimeError):
    """A verification attempt could not safely complete."""


@dataclass(frozen=True)
class VerificationTask:
    workspace_id: str
    mission_id: str
    task_id: str
    producer_id: str
    objective: str

    def __post_init__(self) -> None:
        for field_name in (
            "workspace_id", "mission_id", "task_id", "producer_id", "objective"
        ):
            if not str(getattr(self, field_name) or "").strip():
                raise ValueError(f"verification_task_{field_name}_required")


@dataclass(frozen=True)
class VerificationAssessment:
    result: str
    reason: str
    method: str


class TaskEvidenceSource(Protocol):
    async def load_task_evidence(
        self, *, workspace_id: str, mission_id: str, task_id: str
    ) -> Sequence[EvidenceRecord]: ...


class IndependentReviewer(Protocol):
    async def review(
        self, task: VerificationTask, evidence: Sequence[EvidenceRecord]
    ) -> VerificationAssessment: ...


class VerificationRecordStore(Protocol):
    async def persist(self, record: VerificationRecord) -> None: ...


class AttributionResolver(Protocol):
    def resolve(self, record: VerificationRecord) -> AttributionResolution: ...


class VerifiedOutcomeWriter(Protocol):
    def persist(self, outcome: Any) -> None: ...


class NativeKdoVerificationEngine:
    """Independent signer/reviewer boundary hosted inside the KDO platform.

    The service must run under its own workload identity and secret boundary.
    Director receives only the public key and persisted signed records. The
    verifier's private key is supplied directly by its secret provider at
    composition time; this class deliberately has no environment-key fallback.

    ``verified_outcome_writer`` and ``attribution_resolver`` are optional. When
    both are supplied the engine also projects a signed, durable verified
    outcome for a PASS/FAIL result whose attribution resolves unambiguously
    inside the verifier trust boundary. A projection failure never fails the
    signed verification: the projection is derived and advisory.
    """

    MAX_EVIDENCE_RECORDS = 100

    def __init__(
        self,
        *,
        verifier_id: str,
        private_signing_key: Any,
        evidence_source: TaskEvidenceSource,
        reviewer: IndependentReviewer,
        record_store: VerificationRecordStore,
        verified_outcome_writer: VerifiedOutcomeWriter | None = None,
        attribution_resolver: AttributionResolver | None = None,
    ) -> None:
        identity = str(verifier_id or "").strip()
        if not identity:
            raise ValueError("verification_engine_verifier_id_required")
        if private_signing_key is None:
            raise ValueError("verification_engine_private_key_required")
        for dependency, label in (
            (evidence_source, "evidence_source"),
            (reviewer, "reviewer"),
            (record_store, "record_store"),
        ):
            if dependency is None:
                raise ValueError(f"verification_engine_{label}_required")
        self._verifier_id = identity
        self.__private_signing_key = private_signing_key
        self._evidence_source = evidence_source
        self._reviewer = reviewer
        self._record_store = record_store
        self._verified_outcome_writer = verified_outcome_writer
        self._attribution_resolver = attribution_resolver

    @property
    def verifier_id(self) -> str:
        return self._verifier_id

    async def verify_task(
        self, *, task: VerificationTask, verification_id: str
    ) -> VerificationRecord:
        """Review canonical task evidence, sign, persist, then return the record."""
        if not isinstance(task, VerificationTask):
            raise VerificationEngineError("verification_task_contract_invalid")
        if self._verifier_id == task.producer_id:
            raise VerificationEngineError("verification_engine_not_independent_of_producer")
        identifier = str(verification_id or "").strip()
        if not identifier:
            raise VerificationEngineError("verification_id_required")

        try:
            evidence_result = self._evidence_source.load_task_evidence(
                workspace_id=task.workspace_id,
                mission_id=task.mission_id,
                task_id=task.task_id,
            )
            if inspect.isawaitable(evidence_result):
                evidence_result = await evidence_result
            evidence = tuple(evidence_result)
        except Exception as exc:
            raise VerificationEngineError("verification_evidence_source_unavailable") from exc

        if not evidence:
            raise VerificationEngineError("verification_evidence_unavailable")
        if len(evidence) > self.MAX_EVIDENCE_RECORDS:
            raise VerificationEngineError("verification_evidence_limit_exceeded")

        seen: set[str] = set()
        for item in evidence:
            if not isinstance(item, EvidenceRecord):
                raise VerificationEngineError("verification_evidence_record_invalid")
            if (
                item.workspace_id != task.workspace_id
                or item.mission_id != task.mission_id
                or item.task_id != task.task_id
            ):
                raise VerificationEngineError("verification_evidence_scope_mismatch")
            if item.trust_class not in {"authoritative", "verified_primary"}:
                raise VerificationEngineError("verification_evidence_not_authoritative")
            if item.evidence_id in seen:
                raise VerificationEngineError("verification_evidence_duplicate")
            seen.add(item.evidence_id)

        try:
            assessment_result = self._reviewer.review(task, evidence)
            if inspect.isawaitable(assessment_result):
                assessment_result = await assessment_result
            assessment = assessment_result
        except Exception as exc:
            raise VerificationEngineError("independent_review_unavailable") from exc
        if not isinstance(assessment, VerificationAssessment):
            raise VerificationEngineError("independent_review_contract_invalid")

        result = str(assessment.result or "").strip().upper()
        if result not in {"PASS", "FAIL", "UNCERTAIN", "INSUFFICIENT_EVIDENCE"}:
            raise VerificationEngineError("independent_review_result_invalid")
        reason = str(assessment.reason or "").strip()[:2000]
        method = str(assessment.method or "").strip()[:200]
        if not reason or not method:
            raise VerificationEngineError("independent_review_reason_and_method_required")

        evidence_refs = tuple(item.evidence_id for item in evidence)
        checked_hashes = tuple(sorted({
            value
            for item in evidence
            for value in (
                "sha256:" + hashlib.sha256(item.evidence_id.encode("utf-8")).hexdigest(),
                item.content_hash,
            )
        }))
        unsigned = build_verification_record(
            verification_id=identifier,
            workspace_id=task.workspace_id,
            mission_id=task.mission_id,
            task_id=task.task_id,
            verifier_id=self._verifier_id,
            producer_id=task.producer_id,
            method=method,
            independent=True,
            evidence_refs=evidence_refs,
            checked_evidence_hashes=checked_hashes,
            result=result,
            reason=reason,
            verified_at=datetime.now(timezone.utc).isoformat(),
        )
        signed = sign_verification_record(
            unsigned, self.__private_signing_key, signer_key_id=self._verifier_id
        )
        try:
            persist_result = self._record_store.persist(signed)
            if inspect.isawaitable(persist_result):
                await persist_result
        except Exception as exc:
            raise VerificationEngineError("verification_record_persistence_failed") from exc
        await self._maybe_project_verified_outcome(signed)
        return signed

    async def _maybe_project_verified_outcome(self, record: VerificationRecord) -> None:
        """Project a durable verified outcome, never failing the signed record."""
        if self._verified_outcome_writer is None or self._attribution_resolver is None:
            return
        if not isinstance(record, VerificationRecord) or record.result not in OUTCOME_RESULTS:
            return
        try:
            resolution = self._attribution_resolver.resolve(record)
            if inspect.isawaitable(resolution):
                resolution = await resolution
            outcome = project_verified_outcome(
                record=record,
                resolution=resolution,
                private_key=self.__private_signing_key,
            )
            if outcome is None:
                return
            persisted = self._verified_outcome_writer.persist(outcome)
            if inspect.isawaitable(persisted):
                await persisted
        except Exception:
            # The projection is derived and advisory. A failure here must never
            # turn an already-persisted signed verification into an error.
            return


__all__ = [
    "AttributionResolver",
    "IndependentReviewer",
    "NativeKdoVerificationEngine",
    "TaskEvidenceSource",
    "VerificationAssessment",
    "VerificationEngineError",
    "VerificationRecordStore",
    "VerificationTask",
    "VerifiedOutcomeWriter",
]
