"""Evidence and independent-verification contract for advisory task outcomes.

Evidence describes what was observed. Verification describes who checked it,
how, whether that checker was independent of the producer, and what result was
reached. Neither record grants execution authority.

Only a PASS verification with checked evidence may complete a task. UNCERTAIN
and INSUFFICIENT_EVIDENCE are first-class results and never become success.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Mapping


EVIDENCE_SCHEMA = "kdo.evidence-record.v1"
VERIFICATION_SCHEMA = "kdo.verification-record.v1"
VERIFICATION_RESULTS = frozenset(
    {"PASS", "FAIL", "UNCERTAIN", "INSUFFICIENT_EVIDENCE"}
)
TRUST_CLASSES = frozenset(
    {"authoritative", "verified_primary", "secondary", "operator_attested", "unverified"}
)


class EvidenceContractError(ValueError):
    pass


class VerificationContractError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any, field_name: str, *, max_length: int = 1000) -> str:
    value = str(value or "").strip()
    if not value:
        raise EvidenceContractError(f"{field_name}_required")
    if len(value) > max_length:
        raise EvidenceContractError(f"{field_name}_too_long")
    return value


def _sha256(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _canonical_hash(value: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return _sha256(encoded)


@dataclass(frozen=True)
class EvidenceRecord:
    evidence_id: str
    workspace_id: str
    mission_id: str
    task_id: str
    source: str
    source_type: str
    content_hash: str
    observed_at: str
    trust_class: str
    provenance: Mapping[str, Any] = field(default_factory=dict)
    limitations: tuple[str, ...] = ()
    schema_version: str = EVIDENCE_SCHEMA

    def __post_init__(self) -> None:
        if self.schema_version != EVIDENCE_SCHEMA:
            raise EvidenceContractError("unsupported_evidence_schema")
        _text(self.evidence_id, "evidence_id")
        _text(self.workspace_id, "workspace_id")
        _text(self.mission_id, "mission_id")
        _text(self.task_id, "task_id")
        _text(self.source, "evidence_source")
        _text(self.source_type, "evidence_source_type")
        _text(self.observed_at, "evidence_observed_at")
        if not str(self.content_hash or "").startswith("sha256:"):
            raise EvidenceContractError("evidence_content_hash_must_be_sha256")
        if len(self.content_hash) != 71:
            raise EvidenceContractError("evidence_content_hash_must_be_sha256")
        if self.trust_class not in TRUST_CLASSES:
            raise EvidenceContractError("evidence_trust_class_invalid")
        if not isinstance(self.provenance, Mapping):
            raise EvidenceContractError("evidence_provenance_must_be_mapping")
        if not all(isinstance(item, str) and item.strip() for item in self.limitations):
            raise EvidenceContractError("evidence_limitations_must_be_text")

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["limitations"] = list(self.limitations)
        value["provenance"] = dict(self.provenance)
        return value

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "EvidenceRecord":
        if not isinstance(value, Mapping):
            raise EvidenceContractError("evidence_record_must_be_mapping")
        try:
            return cls(
                evidence_id=str(value["evidence_id"]),
                workspace_id=str(value["workspace_id"]),
                mission_id=str(value["mission_id"]),
                task_id=str(value["task_id"]),
                source=str(value["source"]),
                source_type=str(value["source_type"]),
                content_hash=str(value["content_hash"]),
                observed_at=str(value["observed_at"]),
                trust_class=str(value["trust_class"]),
                provenance=dict(value.get("provenance") or {}),
                limitations=tuple(str(item) for item in (value.get("limitations") or ())),
            )
        except KeyError as exc:
            raise EvidenceContractError(f"evidence_field_missing:{exc.args[0]}") from exc


@dataclass(frozen=True)
class VerificationRecord:
    verification_id: str
    workspace_id: str
    mission_id: str
    task_id: str
    verifier_id: str
    producer_id: str
    method: str
    independent: bool
    evidence_refs: tuple[str, ...]
    checked_evidence_hashes: tuple[str, ...]
    result: str
    reason: str
    verified_at: str
    schema_version: str = VERIFICATION_SCHEMA

    def __post_init__(self) -> None:
        if self.schema_version != VERIFICATION_SCHEMA:
            raise VerificationContractError("unsupported_verification_schema")
        _text(self.verification_id, "verification_id")
        _text(self.workspace_id, "verification_workspace_id")
        _text(self.mission_id, "verification_mission_id")
        _text(self.task_id, "verification_task_id")
        _text(self.verifier_id, "verifier_id")
        _text(self.method, "verification_method")
        _text(self.reason, "verification_reason")
        _text(self.verified_at, "verification_timestamp")
        if not isinstance(self.independent, bool):
            raise VerificationContractError("verification_independence_must_be_boolean")
        if self.result not in VERIFICATION_RESULTS:
            raise VerificationContractError("verification_result_invalid")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_refs):
            raise VerificationContractError("verification_evidence_refs_invalid")
        if not all(
            isinstance(item, str) and item.startswith("sha256:") and len(item) == 71
            for item in self.checked_evidence_hashes
        ):
            raise VerificationContractError("verification_evidence_hash_invalid")
        if self.independent and self.producer_id and self.verifier_id == self.producer_id:
            raise VerificationContractError("independent_verifier_matches_producer")
        if self.result in {"PASS", "FAIL"} and not self.evidence_refs:
            raise VerificationContractError("verification_requires_checked_evidence")

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["evidence_refs"] = list(self.evidence_refs)
        value["checked_evidence_hashes"] = list(self.checked_evidence_hashes)
        return value

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "VerificationRecord":
        if not isinstance(value, Mapping):
            raise VerificationContractError("verification_record_must_be_mapping")
        try:
            return cls(
                verification_id=str(value["verification_id"]),
                workspace_id=str(value["workspace_id"]),
                mission_id=str(value["mission_id"]),
                task_id=str(value["task_id"]),
                verifier_id=str(value["verifier_id"]),
                producer_id=str(value.get("producer_id") or ""),
                method=str(value["method"]),
                independent=value["independent"],
                evidence_refs=tuple(str(item) for item in value["evidence_refs"]),
                checked_evidence_hashes=tuple(
                    str(item) for item in value.get("checked_evidence_hashes") or ()
                ),
                result=str(value["result"]).upper(),
                reason=str(value["reason"]),
                verified_at=str(value["verified_at"]),
            )
        except KeyError as exc:
            raise VerificationContractError(
                f"verification_field_missing:{exc.args[0]}"
            ) from exc


def build_evidence_record(
    *,
    evidence_id: str,
    workspace_id: str,
    mission_id: str,
    task_id: str,
    source: str,
    source_type: str,
    content: Any,
    trust_class: str,
    provenance: Mapping[str, Any] | None = None,
    limitations: tuple[str, ...] = (),
    observed_at: str | None = None,
) -> EvidenceRecord:
    if isinstance(content, Mapping):
        content_hash = _canonical_hash(content)
    else:
        content_hash = _sha256(str(content))
    return EvidenceRecord(
        evidence_id=evidence_id,
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
        source=source,
        source_type=source_type,
        content_hash=content_hash,
        observed_at=observed_at or _now(),
        trust_class=trust_class,
        provenance=dict(provenance or {}),
        limitations=tuple(limitations),
    )


def build_verification_record(
    *,
    verification_id: str,
    workspace_id: str,
    mission_id: str,
    task_id: str,
    verifier_id: str,
    producer_id: str = "",
    method: str,
    independent: bool,
    evidence_refs: tuple[str, ...],
    checked_evidence_hashes: tuple[str, ...] = (),
    result: str,
    reason: str,
    verified_at: str | None = None,
) -> VerificationRecord:
    return VerificationRecord(
        verification_id=verification_id,
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
        verifier_id=verifier_id,
        producer_id=producer_id,
        method=method,
        independent=independent,
        evidence_refs=tuple(evidence_refs),
        checked_evidence_hashes=tuple(checked_evidence_hashes),
        result=str(result).upper(),
        reason=reason,
        verified_at=verified_at or _now(),
    )


def verification_allows_completion(record: VerificationRecord) -> bool:
    return record.result == "PASS" and bool(record.evidence_refs)


def evidence_hashes_for_refs(refs: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(_sha256(ref) for ref in refs)


def enforce_knowledge_evidence_contract(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """Strip unverified claims; require an independent PASS to keep a verified claim."""
    sanitized = dict(metadata or {})
    claim = (
        sanitized.get("verified") is True
        or str(sanitized.get("verification_status") or "").lower()
        in {"verified", "approved", "pass"}
        or str(sanitized.get("review_status") or "").lower()
        in {"verified", "approved"}
    )
    if not claim:
        sanitized.pop("verified", None)
        sanitized["verification_status"] = "unverified"
        return sanitized
    raw = sanitized.get("verification")
    if not isinstance(raw, Mapping):
        raise VerificationContractError("knowledge_verified_claim_requires_verification_record")
    record = VerificationRecord.from_mapping(raw)
    if not verification_allows_completion(record):
        raise VerificationContractError("knowledge_verified_claim_requires_pass_result")
    if not record.independent:
        raise VerificationContractError("knowledge_verified_claim_requires_independent_verifier")
    sanitized["verification_status"] = "verified"
    sanitized["verification"] = record.to_dict()
    return sanitized


__all__ = [
    "EVIDENCE_SCHEMA",
    "EvidenceContractError",
    "EvidenceRecord",
    "TRUST_CLASSES",
    "VERIFICATION_RESULTS",
    "VERIFICATION_SCHEMA",
    "VerificationContractError",
    "VerificationRecord",
    "build_evidence_record",
    "build_verification_record",
    "enforce_knowledge_evidence_contract",
    "evidence_hashes_for_refs",
    "verification_allows_completion",
]
