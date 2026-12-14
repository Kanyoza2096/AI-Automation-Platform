"""Evidence and independent-verification contract for advisory task outcomes.

Evidence describes what was observed. Verification describes who checked it,
how, whether that checker was independent of the producer, and what result was
reached. Neither record grants execution authority.

Only a PASS verification with checked evidence may complete a task. UNCERTAIN
and INSUFFICIENT_EVIDENCE are first-class results and never become success.
"""
from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from typing import Any, Mapping


EVIDENCE_SCHEMA = "kdo.evidence-record.v1"
VERIFICATION_SCHEMA = "kdo.verification-record.v1"
VERIFICATION_RESULTS = frozenset(
    {"PASS", "FAIL", "UNCERTAIN", "INSUFFICIENT_EVIDENCE"}
)
TRUST_CLASSES = frozenset(
    {"authoritative", "verified_primary", "secondary", "operator_attested", "unverified"}
)
VERIFICATION_PROVENANCE_INDEPENDENT = "independent_verifier"
VERIFICATION_PROVENANCE_INDEPENDENT_ADVISORY = "independent_verifier_advisory"
VERIFICATION_SIGNATURE_PREFIX = "ed25519:"
TRUSTED_VERIFIER_KEYS_ENV = "KDO_DIRECTOR_TRUSTED_VERIFIER_KEYS"
# No trusted canonical evidence ingestion source is connected yet. Until one is,
# the Director API must report independent verification as blocked rather than
# trusting request-supplied evidence.
TRUSTED_EVIDENCE_SOURCE_CONNECTED = False


class EvidenceContractError(ValueError):
    pass


class VerificationContractError(ValueError):
    pass


class VerificationAuthorityUnavailable(RuntimeError):
    """No trusted verifier credential is configured; verification fails closed."""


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
    signature: str = ""
    signer_key_id: str = ""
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
        if self.result in {"PASS", "FAIL"}:
            if not self.evidence_refs:
                raise VerificationContractError(
                    "verification_requires_checked_evidence"
                )
            unchecked = set(evidence_hashes_for_refs(self.evidence_refs)) - set(
                self.checked_evidence_hashes
            )
            if unchecked:
                raise VerificationContractError(
                    "verification_checked_evidence_hashes_missing"
                )
        if bool(self.signature) != bool(self.signer_key_id):
            raise VerificationContractError("verification_signature_and_key_id_must_pair")
        if self.signature and not self.signature.startswith(
            VERIFICATION_SIGNATURE_PREFIX
        ):
            raise VerificationContractError("verification_signature_algorithm_unsupported")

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
                signature=str(value.get("signature") or ""),
                signer_key_id=str(value.get("signer_key_id") or ""),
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
    signature: str = "",
    signer_key_id: str = "",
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
        signature=signature,
        signer_key_id=signer_key_id,
    )


def verification_allows_completion(record: VerificationRecord) -> bool:
    """A task may complete only after an independent PASS with checked evidence.

    Operator self-attestation (``independent=False``) and records without a
    producer identity cannot prove independence, so they fail closed.
    """
    return (
        record.result == "PASS"
        and bool(record.evidence_refs)
        and record.independent is True
        and bool(str(record.producer_id or "").strip())
        and record.verifier_id != record.producer_id
    )


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes:
    raw = str(value or "").encode("ascii")
    return base64.b64decode(
        raw + b"=" * ((4 - len(raw) % 4) % 4), altchars=b"-_", validate=True
    )


def verification_signing_payload(record: VerificationRecord) -> bytes:
    """Canonical bytes a trusted verifier signs; signature fields are excluded."""
    value = record.to_dict()
    value.pop("signature", None)
    value.pop("signer_key_id", None)
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    ).encode("utf-8")


def verification_binding_hash(record: VerificationRecord) -> str:
    """Stable digest of the exact signed payload bound to a verification ID."""
    return hashlib.sha256(verification_signing_payload(record)).hexdigest()


def _public_key_from_config(value: Any):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    if isinstance(value, Ed25519PublicKey):
        return value
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if len(raw) == 32:
            return Ed25519PublicKey.from_public_bytes(raw)
        raise VerificationContractError("verification_authority_public_key_invalid")
    text = str(value or "").strip()
    if not text:
        raise VerificationContractError("verification_authority_public_key_missing")
    if text.startswith("-----BEGIN"):
        key = load_pem_public_key(text.encode("utf-8"))
        if not isinstance(key, Ed25519PublicKey):
            raise VerificationContractError(
                "verification_authority_public_key_not_ed25519"
            )
        return key
    raw = _b64url_decode(text)
    if len(raw) != 32:
        raise VerificationContractError("verification_authority_public_key_invalid")
    return Ed25519PublicKey.from_public_bytes(raw)


def _normalize_trusted_verifiers(values: Mapping[str, Any] | None) -> dict[str, Any]:
    if values is None:
        return {}
    if not isinstance(values, Mapping):
        raise VerificationContractError(
            "verification_authority_keys_must_be_mapping"
        )
    normalized: dict[str, Any] = {}
    for raw_id, value in values.items():
        verifier_id = str(raw_id or "").strip()
        if not verifier_id:
            raise VerificationContractError(
                "verification_authority_verifier_id_required"
            )
        try:
            normalized[verifier_id] = _public_key_from_config(value)
        except VerificationContractError:
            raise
        except Exception as exc:
            raise VerificationContractError(
                f"verification_authority_public_key_invalid:{verifier_id}"
            ) from exc
    return normalized


def sign_verification_record(
    record: VerificationRecord,
    private_key: Any,
    *,
    signer_key_id: str | None = None,
) -> VerificationRecord:
    """Sign a record with a trusted verifier's Ed25519 private key.

    This helper is for the trusted verifier boundary and deterministic tests.
    The Director API never accepts a caller-supplied private key.
    """
    if not isinstance(record, VerificationRecord):
        raise VerificationContractError("verification_record_required")
    key_id = str(signer_key_id or record.verifier_id or "").strip()
    if not key_id:
        raise VerificationContractError("verification_signer_key_id_required")
    signature = private_key.sign(verification_signing_payload(record))
    return replace(
        record,
        signature=VERIFICATION_SIGNATURE_PREFIX + _b64url_encode(signature),
        signer_key_id=key_id,
    )


def verify_verification_signature(
    record: VerificationRecord, trusted_verifiers: Mapping[str, Any]
) -> bool:
    """True only for an Ed25519 signature from the record's trusted verifier."""
    if not isinstance(record, VerificationRecord):
        return False
    if not record.signature or not record.signer_key_id:
        return False
    if record.verifier_id != record.signer_key_id:
        return False
    key = trusted_verifiers.get(record.signer_key_id)
    if key is None:
        return False
    try:
        from cryptography.exceptions import InvalidSignature

        signature = _b64url_decode(
            record.signature.removeprefix(VERIFICATION_SIGNATURE_PREFIX)
        )
        key.verify(signature, verification_signing_payload(record))
        return True
    except (InvalidSignature, ValueError, TypeError, KeyError):
        return False
    except Exception:
        return False


class VerificationAuthority:
    """Trust boundary for independent verification records.

    Every accepted record must carry a valid Ed25519 signature from a verifier
    configured in ``trusted_verifiers``. There is no unsigned issue path: an
    arbitrary record cannot become issued merely because in-process code called
    ``issue``.

    Signature validation is stateless, so a trusted verifier's issuance works
    across processes and restarts without shared mutable authority state. The
    authority also binds each verification ID to the exact signed payload it
    first accepted, which rejects a replayed ID carrying different content.

    An authority built without trusted verifier keys rejects every record.
    Production must configure ``KDO_DIRECTOR_TRUSTED_VERIFIER_KEYS`` (JSON
    ``verifier_id -> Ed25519 public key``); otherwise independent verification
    fails closed.
    """

    def __init__(
        self, *, trusted_verifiers: Mapping[str, Any] | None = None
    ) -> None:
        self._issued: dict[str, VerificationRecord] = {}
        self._bindings: dict[str, str] = {}
        self._trusted_verifiers = _normalize_trusted_verifiers(trusted_verifiers)

    @classmethod
    def from_environment(cls) -> "VerificationAuthority":
        raw = str(os.getenv(TRUSTED_VERIFIER_KEYS_ENV, "") or "").strip()
        if not raw:
            return cls()
        try:
            values = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise VerificationContractError(
                "verification_authority_config_invalid"
            ) from exc
        if not isinstance(values, Mapping):
            raise VerificationContractError(
                "verification_authority_config_must_be_object"
            )
        return cls(trusted_verifiers=values)

    @property
    def has_trusted_verifiers(self) -> bool:
        return bool(self._trusted_verifiers)

    @property
    def trusted_verifier_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._trusted_verifiers))

    @property
    def trust_boundary(self) -> str:
        return (
            "signed_trusted_verifier"
            if self.has_trusted_verifiers
            else "unconfigured_local_only"
        )

    @property
    def is_durable(self) -> bool:
        """Signature validation is process-independent when keys are configured."""
        return self.has_trusted_verifiers

    def verify_signature(self, record: VerificationRecord) -> bool:
        return verify_verification_signature(record, self._trusted_verifiers)

    def _assert_trusted_signature(self, record: VerificationRecord) -> None:
        if not record.signature or not record.signer_key_id:
            raise VerificationContractError("verification_signature_invalid")
        if record.signer_key_id != record.verifier_id:
            raise VerificationContractError("verification_signer_key_mismatch")
        if record.signer_key_id not in self._trusted_verifiers:
            raise VerificationContractError("verification_signer_key_unknown")
        if not self.verify_signature(record):
            raise VerificationContractError("verification_signature_invalid")

    def _bind_or_reject(
        self, record: VerificationRecord, *, raising: bool
    ) -> bool:
        digest = verification_binding_hash(record)
        existing = self._bindings.get(record.verification_id)
        if existing is None:
            self._bindings[record.verification_id] = digest
            return True
        if existing == digest:
            return True
        if raising:
            raise VerificationContractError("verification_authority_conflict")
        return False

    def issue(self, record: VerificationRecord) -> VerificationRecord:
        if not isinstance(record, VerificationRecord):
            raise VerificationContractError("verification_record_required")
        if not verification_allows_completion(record):
            raise VerificationContractError(
                "verification_authority_requires_independent_pass"
            )
        if not self.has_trusted_verifiers:
            raise VerificationAuthorityUnavailable(
                "verification_authority_unconfigured"
            )
        self._assert_trusted_signature(record)
        self._bind_or_reject(record, raising=True)
        existing = self._issued.get(record.verification_id)
        if existing is not None:
            if existing != record:
                raise VerificationContractError("verification_authority_conflict")
            return existing
        self._issued[record.verification_id] = record
        return record

    def issue_signed(self, record: VerificationRecord) -> VerificationRecord:
        """Accept a record only when a configured trusted verifier signed it."""
        return self.issue(record)

    def is_issued(self, record: VerificationRecord) -> bool:
        if not isinstance(record, VerificationRecord):
            return False
        if not verification_allows_completion(record):
            return False
        if not self.has_trusted_verifiers:
            return False
        try:
            self._assert_trusted_signature(record)
        except VerificationContractError:
            return False
        return self._bind_or_reject(record, raising=False)

    def completion_allowed(self, record: VerificationRecord) -> bool:
        return self.is_issued(record) and verification_allows_completion(record)

    def get(self, verification_id: str) -> VerificationRecord | None:
        return self._issued.get(str(verification_id or "").strip())


@dataclass(frozen=True)
class VerifiedEvidenceSet:
    refs: tuple[str, ...]
    evidence: tuple[EvidenceRecord, ...]
    verifications: tuple[VerificationRecord, ...]
    execution_authority_granted: bool = False


class EvidenceRegistry:
    """Authoritative evidence and independent-verification lookup.

    A reference is usable only when it resolves to a trusted evidence record in
    the same workspace and has an independent PASS verification covering it.
    """

    TRUSTED_CLASSES = frozenset({"authoritative", "verified_primary"})

    def __init__(
        self, *, verification_authority: VerificationAuthority | None = None
    ) -> None:
        self._evidence: dict[str, EvidenceRecord] = {}
        self._verifications: list[VerificationRecord] = []
        self._verification_authority = verification_authority

    def add_evidence(self, record: EvidenceRecord) -> EvidenceRecord:
        if not isinstance(record, EvidenceRecord):
            raise EvidenceContractError("evidence_record_required")
        existing = self._evidence.get(record.evidence_id)
        if existing is not None:
            if existing != record:
                raise EvidenceContractError("evidence_record_conflict")
            return existing
        self._evidence[record.evidence_id] = record
        return record

    def add_verification(self, record: VerificationRecord) -> VerificationRecord:
        if not isinstance(record, VerificationRecord):
            raise VerificationContractError("verification_record_required")
        if not verification_allows_completion(record):
            raise VerificationContractError(
                "evidence_registry_requires_independent_pass"
            )
        existing = next(
            (
                item
                for item in self._verifications
                if item.verification_id == record.verification_id
            ),
            None,
        )
        if existing is not None:
            if existing == record:
                return existing
            raise VerificationContractError(
                "evidence_registry_verification_id_conflict"
            )
        if self._verification_authority is None:
            raise VerificationContractError(
                "evidence_registry_verification_authority_unavailable"
            )
        if not self._verification_authority.is_issued(record):
            raise VerificationContractError(
                "evidence_registry_verification_not_issued"
            )
        for ref in record.evidence_refs:
            evidence = self._evidence.get(ref)
            if evidence is None:
                raise EvidenceContractError(f"evidence_ref_unknown:{ref}")
            if (
                _sha256(ref) not in record.checked_evidence_hashes
                and evidence.content_hash not in record.checked_evidence_hashes
            ):
                raise EvidenceContractError(f"evidence_ref_hash_not_checked:{ref}")
        self._verifications.append(record)
        return record

    def get_verification(self, verification_id: str) -> VerificationRecord | None:
        """Return a verification record by its stable ID; callers still re-check issuance."""
        key = str(verification_id or "").strip()
        if not key:
            return None
        return next(
            (item for item in self._verifications if item.verification_id == key),
            None,
        )

    def get_evidence(self, evidence_id: str) -> EvidenceRecord | None:
        return self._evidence.get(str(evidence_id or "").strip())

    @staticmethod
    def _verification_checked(record: EvidenceRecord, verification: VerificationRecord) -> bool:
        hashes = set(verification.checked_evidence_hashes)
        return (
            _sha256(record.evidence_id) in hashes
            or record.content_hash in hashes
        )

    def validate_refs(
        self,
        refs: tuple[str, ...],
        *,
        workspace_id: str,
        mission_id: str | None = None,
        task_id: str | None = None,
        checked_evidence_hashes: tuple[str, ...] | None = None,
    ) -> VerifiedEvidenceSet:
        workspace = str(workspace_id or "").strip()
        if not workspace:
            raise EvidenceContractError("evidence_workspace_required")
        mission = str(mission_id).strip() if mission_id is not None else None
        task = str(task_id).strip() if task_id is not None else None
        if not refs:
            raise EvidenceContractError("evidence_refs_required")
        supplied_hashes = (
            set(checked_evidence_hashes)
            if checked_evidence_hashes is not None
            else None
        )
        evidence: list[EvidenceRecord] = []
        verifications: list[VerificationRecord] = []
        seen: set[str] = set()
        for raw_ref in refs:
            ref = str(raw_ref or "").strip()
            if not ref or ref in seen:
                continue
            seen.add(ref)
            record = self._evidence.get(ref)
            if record is None:
                raise EvidenceContractError(f"evidence_ref_unknown:{ref}")
            if record.workspace_id != workspace:
                raise EvidenceContractError(f"evidence_ref_workspace_mismatch:{ref}")
            if mission is not None and record.mission_id != mission:
                raise EvidenceContractError(f"evidence_ref_mission_mismatch:{ref}")
            if task is not None and record.task_id != task:
                raise EvidenceContractError(f"evidence_ref_task_mismatch:{ref}")
            if record.trust_class not in self.TRUSTED_CLASSES:
                raise EvidenceContractError(
                    f"evidence_ref_trust_class_insufficient:{ref}"
                )
            matching = [
                item
                for item in self._verifications
                if item.workspace_id == workspace
                and (mission is None or item.mission_id == mission)
                and (task is None or item.task_id == task)
                and ref in item.evidence_refs
                and verification_allows_completion(item)
            ]
            if not matching:
                raise EvidenceContractError(
                    f"evidence_ref_not_independently_verified:{ref}"
                )
            if supplied_hashes is not None:
                if (
                    _sha256(record.evidence_id) not in supplied_hashes
                    and record.content_hash not in supplied_hashes
                ):
                    raise EvidenceContractError(
                        f"evidence_ref_hash_not_checked:{ref}"
                    )
            elif not any(
                self._verification_checked(record, item) for item in matching
            ):
                raise EvidenceContractError(
                    f"evidence_ref_hash_not_checked:{ref}"
                )
            evidence.append(record)
            verifications.extend(matching)
        if not evidence:
            raise EvidenceContractError("evidence_refs_required")
        return VerifiedEvidenceSet(
            refs=tuple(item.evidence_id for item in evidence),
            evidence=tuple(evidence),
            verifications=tuple(verifications),
        )


def evidence_hashes_for_refs(refs: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(_sha256(ref) for ref in refs)


def enforce_knowledge_evidence_contract(
    metadata: Mapping[str, Any] | None,
    *,
    verification_authority: VerificationAuthority | None = None,
) -> dict[str, Any]:
    """Strip unverified claims; require a trusted independent PASS to stay verified."""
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
    if record.result != "PASS" or not record.evidence_refs:
        raise VerificationContractError("knowledge_verified_claim_requires_pass_result")
    if not record.independent or not str(record.producer_id or "").strip() or record.verifier_id == record.producer_id:
        raise VerificationContractError("knowledge_verified_claim_requires_independent_verifier")
    if not verification_allows_completion(record):
        raise VerificationContractError("knowledge_verified_claim_requires_independent_verifier")
    authority = verification_authority or VerificationAuthority.from_environment()
    if not authority.completion_allowed(record):
        raise VerificationContractError(
            "knowledge_verified_claim_requires_trusted_verification_authority"
        )
    sanitized["verification_status"] = "verified"
    sanitized["verification"] = record.to_dict()
    return sanitized


__all__ = [
    "EVIDENCE_SCHEMA",
    "EvidenceContractError",
    "EvidenceRecord",
    "EvidenceRegistry",
    "VerifiedEvidenceSet",
    "TRUST_CLASSES",
    "TRUSTED_EVIDENCE_SOURCE_CONNECTED",
    "TRUSTED_VERIFIER_KEYS_ENV",
    "VERIFICATION_PROVENANCE_INDEPENDENT",
    "VERIFICATION_PROVENANCE_INDEPENDENT_ADVISORY",
    "VERIFICATION_RESULTS",
    "VERIFICATION_SCHEMA",
    "VerificationAuthority",
    "VerificationAuthorityUnavailable",
    "VerificationContractError",
    "VerificationRecord",
    "build_evidence_record",
    "build_verification_record",
    "enforce_knowledge_evidence_contract",
    "evidence_hashes_for_refs",
    "sign_verification_record",
    "verification_allows_completion",
    "verification_binding_hash",
    "verification_signing_payload",
    "verify_verification_signature",
]
