"""Durable, append-only projection of independently verified task outcomes.

A signed :class:`~services.director.evidence_verification.VerificationRecord`
binds the *producer* identity (``producer_id``) but not the capability the
producer was assigned. To turn a signed PASS/FAIL into specialist performance
evidence, the isolated verifier must resolve ``engine_id`` and ``capability``
from canonical Director state *inside its own trust boundary* and record that
resolution immutably, bound to the signed record it derives from.

Authority boundary (non-negotiable):

* this module lives in the verifier workload and is written only under the
  dedicated ``kdo_verification_writer`` login; Director/service_role never gain
  access to the ledger or this projection;
* ``engine_id`` is always the canonical ``task_results[task_id].engine_id`` and
  must equal the signed ``producer_id``; attribution is **never** inferred from
  agent bindings or an assignment-only view;
* an ambiguous multi-agent task (more than one distinct engine or capability in
  the task result plus its contributions) resolves nothing and is never
  projected;
* only deterministic ``PASS``/``FAIL`` results are projected. ``UNCERTAIN`` and
  ``INSUFFICIENT_EVIDENCE`` are not performance verdicts and fail closed;
* a projected row conveys no execution, admission or publish authority. It is a
  bounded, advisory learning input only.

The projection row is signed by the same Ed25519 verifier key that signed the
underlying record, so a consumer can authenticate the attribution with the
operator-configured **public** key and never needs the ledger.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Iterator, Mapping, Sequence

from services.director.evidence_verification import (
    VERIFICATION_SIGNATURE_PREFIX,
    VerificationContractError,
    VerificationRecord,
    verification_binding_hash,
)
from .db_boundary import (
    WorkspaceDatabaseBoundaryError,
    assert_read_only_transaction,
    assert_workspace_bound_verification_login,
)

VERIFIED_OUTCOME_SCHEMA = "kdo.verified-outcome.v1"
VERIFIED_OUTCOME_SIGNATURE_PREFIX = VERIFICATION_SIGNATURE_PREFIX
# Only deterministic verdicts are performance evidence.
OUTCOME_RESULTS = frozenset({"PASS", "FAIL"})
MAX_ID_CHARS = 160
MAX_CAPABILITY_CHARS = 128

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_.:-]{0,127}$")

# Stable attribution reason codes (operators and tests depend on them).
REASON_RESOLVED = "attribution_resolved"
REASON_TASK_RESULT_MISSING = "attribution_task_result_missing"
REASON_ENGINE_MISSING = "attribution_engine_missing"
REASON_CAPABILITY_MISSING = "attribution_capability_missing"
REASON_PRODUCER_MISMATCH = "attribution_producer_mismatch"
REASON_ASSIGNMENT_MISMATCH = "attribution_assignment_mismatch"
REASON_AMBIGUOUS_MULTI_AGENT = "attribution_ambiguous_multi_agent"
REASON_AMBIGUOUS_CAPABILITY = "attribution_ambiguous_capability"
REASON_SOURCE_UNAVAILABLE = "attribution_source_unavailable"


class VerifiedOutcomeError(ValueError):
    """A verified-outcome projection row is malformed or unsafe."""


class VerifiedOutcomeStoreUnavailable(RuntimeError):
    """The durable verified-outcome store is not configured or reachable."""


class VerifiedOutcomeConflict(VerifiedOutcomeStoreUnavailable):
    """A verification ID is already bound to different projected content."""


class VerifiedOutcomeCapacityExceeded(VerifiedOutcomeStoreUnavailable):
    """A workspace reached its bounded verified-outcome row cap."""


def _text(value: Any, *, name: str, limit: int = MAX_ID_CHARS) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw:
        raise VerifiedOutcomeError(f"{name}_required")
    if len(raw) > limit:
        raise VerifiedOutcomeError(f"{name}_too_long")
    return raw


def _capability(value: Any) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw:
        raise VerifiedOutcomeError("capability_required")
    if not _CAPABILITY_RE.match(raw):
        raise VerifiedOutcomeError("capability_invalid")
    return raw


def _hash(value: Any) -> str:
    raw = "" if value is None else str(value).strip()
    if not _HASH_RE.match(raw):
        raise VerifiedOutcomeError("record_hash_invalid")
    return raw


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise VerifiedOutcomeError("state_snapshot_json_invalid") from exc
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {}


def _sequence(value: Any) -> tuple[Any, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return ()
        if isinstance(parsed, (list, tuple)):
            return tuple(parsed)
    return ()


@dataclass(frozen=True)
class AttributionResolution:
    """The verifier's canonical (engine, capability) resolution for one task.

    ``resolved`` is the only field a caller may trust. When it is ``False`` the
    ``reason`` explains why attribution was refused; ``engine_id`` and
    ``capability`` are empty and must not be projected.
    """

    resolved: bool
    reason: str
    engine_id: str = ""
    capability: str = ""

    @classmethod
    def refused(cls, reason: str) -> "AttributionResolution":
        return cls(resolved=False, reason=reason)

    @classmethod
    def ok(cls, *, engine_id: str, capability: str) -> "AttributionResolution":
        return cls(
            resolved=True,
            reason=REASON_RESOLVED,
            engine_id=engine_id,
            capability=capability,
        )


def resolve_canonical_attribution(
    *,
    producer_id: str,
    task_id: str,
    state_snapshot: Mapping[str, Any] | str | None,
) -> AttributionResolution:
    """Resolve engine/capability for one task from canonical mission state.

    Attribution is read from ``task_results[task_id]`` only. ``task_assignments``
    is used as a *cross-check* when present; the agent-binding ``agents`` map is
    deliberately never consulted. Any disagreement or multiplicity fails closed.
    """
    producer = str(producer_id or "").strip()
    task = str(task_id or "").strip()
    if not producer or not task:
        return AttributionResolution.refused(REASON_PRODUCER_MISMATCH)

    snapshot = _mapping(state_snapshot)
    results = _mapping(snapshot.get("task_results"))
    result = results.get(task)
    if not isinstance(result, Mapping):
        return AttributionResolution.refused(REASON_TASK_RESULT_MISSING)

    engine = str(result.get("engine_id") or result.get("agent_id") or "").strip()
    if not engine:
        return AttributionResolution.refused(REASON_ENGINE_MISSING)
    if engine != producer:
        return AttributionResolution.refused(REASON_PRODUCER_MISMATCH)

    raw_capability = str(result.get("capability") or "").strip()
    if not raw_capability:
        return AttributionResolution.refused(REASON_CAPABILITY_MISSING)
    if not _CAPABILITY_RE.match(raw_capability):
        return AttributionResolution.refused(REASON_CAPABILITY_MISSING)

    # Cross-check the canonical assignment, never the agent bindings.
    assignments = _mapping(snapshot.get("task_assignments"))
    assignment = assignments.get(task)
    if isinstance(assignment, Mapping):
        assigned_engine = str(assignment.get("engine_id") or "").strip()
        assigned_capability = str(assignment.get("capability") or "").strip()
        if assigned_engine and assigned_engine != engine:
            return AttributionResolution.refused(REASON_ASSIGNMENT_MISMATCH)
        if assigned_capability and assigned_capability != raw_capability:
            return AttributionResolution.refused(REASON_ASSIGNMENT_MISMATCH)

    engines = {engine}
    capabilities = {raw_capability}
    for contribution in _sequence(result.get("agent_contributions")):
        if not isinstance(contribution, Mapping):
            continue
        contribution_engine = str(
            contribution.get("engine_id") or contribution.get("agent_id") or ""
        ).strip()
        if contribution_engine:
            engines.add(contribution_engine)
        contribution_capability = str(contribution.get("capability") or "").strip()
        if contribution_capability:
            capabilities.add(contribution_capability)

    if len(engines) != 1:
        return AttributionResolution.refused(REASON_AMBIGUOUS_MULTI_AGENT)
    if len(capabilities) != 1:
        return AttributionResolution.refused(REASON_AMBIGUOUS_CAPABILITY)

    return AttributionResolution.ok(engine_id=engine, capability=raw_capability)


@dataclass(frozen=True)
class VerifiedOutcome:
    """One immutable, signed projection of a verified task outcome.

    ``engine_id`` is the canonical producer engine and must equal ``producer_id``.
    The row is only trustworthy when ``verify_verified_outcome_signature`` passes
    against an operator-configured trusted verifier public key.
    """

    verification_id: str
    workspace_id: str
    mission_id: str
    task_id: str
    engine_id: str
    capability: str
    producer_id: str
    verifier_id: str
    result: str
    record_hash: str
    verified_at: str
    signature: str = ""
    signer_key_id: str = ""
    schema_version: str = VERIFIED_OUTCOME_SCHEMA

    def __post_init__(self) -> None:
        if self.schema_version != VERIFIED_OUTCOME_SCHEMA:
            raise VerifiedOutcomeError("unsupported_verified_outcome_schema")
        _text(self.verification_id, name="verification_id")
        _text(self.workspace_id, name="workspace_id", limit=128)
        _text(self.mission_id, name="mission_id")
        _text(self.task_id, name="task_id")
        _text(self.engine_id, name="engine_id", limit=100)
        _text(self.producer_id, name="producer_id", limit=100)
        _text(self.verifier_id, name="verifier_id", limit=128)
        _text(self.verified_at, name="verified_at", limit=64)
        _capability(self.capability)
        _hash(self.record_hash)
        if self.result not in OUTCOME_RESULTS:
            raise VerifiedOutcomeError("verified_outcome_result_invalid")
        if self.engine_id != self.producer_id:
            raise VerifiedOutcomeError("verified_outcome_engine_producer_mismatch")
        if self.verifier_id == self.producer_id:
            raise VerifiedOutcomeError("verified_outcome_not_independent")
        if bool(self.signature) != bool(self.signer_key_id):
            raise VerifiedOutcomeError("verified_outcome_signature_and_key_id_must_pair")
        if self.signature and not self.signature.startswith(
            VERIFIED_OUTCOME_SIGNATURE_PREFIX
        ):
            raise VerifiedOutcomeError("verified_outcome_signature_algorithm_unsupported")
        if self.signer_key_id and self.signer_key_id != self.verifier_id:
            raise VerifiedOutcomeError("verified_outcome_signer_key_mismatch")

    def canonical_payload(self) -> dict[str, Any]:
        value = asdict(self)
        value.pop("signature", None)
        value.pop("signer_key_id", None)
        return value

    def outcome_hash(self) -> str:
        encoded = json.dumps(
            asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "VerifiedOutcome":
        if not isinstance(value, Mapping):
            raise VerifiedOutcomeError("verified_outcome_must_be_mapping")
        try:
            return cls(
                verification_id=str(value["verification_id"]),
                workspace_id=str(value["workspace_id"]),
                mission_id=str(value["mission_id"]),
                task_id=str(value["task_id"]),
                engine_id=str(value["engine_id"]),
                capability=str(value["capability"]),
                producer_id=str(value["producer_id"]),
                verifier_id=str(value["verifier_id"]),
                result=str(value["result"]).upper(),
                record_hash=str(value["record_hash"]),
                verified_at=str(value["verified_at"]),
                signature=str(value.get("signature") or ""),
                signer_key_id=str(value.get("signer_key_id") or ""),
            )
        except KeyError as exc:
            raise VerifiedOutcomeError(
                f"verified_outcome_field_missing:{exc.args[0]}"
            ) from exc


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes:
    raw = str(value or "").encode("ascii")
    return base64.b64decode(
        raw + b"=" * ((4 - len(raw) % 4) % 4), altchars=b"-_", validate=True
    )


def _outcome_signing_payload(outcome: VerifiedOutcome) -> bytes:
    return json.dumps(
        outcome.canonical_payload(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def _public_key_from_config(value: Any):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    if isinstance(value, Ed25519PublicKey):
        return value
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if len(raw) == 32:
            return Ed25519PublicKey.from_public_bytes(raw)
        raise VerifiedOutcomeError("verified_outcome_public_key_invalid")
    text = str(value or "").strip()
    if not text:
        raise VerifiedOutcomeError("verified_outcome_public_key_missing")
    if text.startswith("-----BEGIN"):
        key = load_pem_public_key(text.encode("utf-8"))
        if not isinstance(key, Ed25519PublicKey):
            raise VerifiedOutcomeError("verified_outcome_public_key_not_ed25519")
        return key
    raw = _b64url_decode(text)
    if len(raw) != 32:
        raise VerifiedOutcomeError("verified_outcome_public_key_invalid")
    return Ed25519PublicKey.from_public_bytes(raw)


def normalize_trusted_verifiers(
    values: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if values is None:
        return {}
    if not isinstance(values, Mapping):
        raise VerifiedOutcomeError("verified_outcome_keys_must_be_mapping")
    normalized: dict[str, Any] = {}
    for raw_id, value in values.items():
        verifier_id = str(raw_id or "").strip()
        if not verifier_id:
            raise VerifiedOutcomeError("verified_outcome_verifier_id_required")
        normalized[verifier_id] = _public_key_from_config(value)
    return normalized


def sign_verified_outcome(
    outcome: VerifiedOutcome,
    private_key: Any,
    *,
    signer_key_id: str | None = None,
) -> VerifiedOutcome:
    if not isinstance(outcome, VerifiedOutcome):
        raise VerifiedOutcomeError("verified_outcome_required")
    key_id = str(signer_key_id or outcome.verifier_id or "").strip()
    if not key_id:
        raise VerifiedOutcomeError("verified_outcome_signer_key_id_required")
    if key_id != outcome.verifier_id:
        raise VerifiedOutcomeError("verified_outcome_signer_key_mismatch")
    signature = private_key.sign(_outcome_signing_payload(outcome))
    return replace(
        outcome,
        signature=VERIFIED_OUTCOME_SIGNATURE_PREFIX + _b64url_encode(signature),
        signer_key_id=key_id,
    )


def verify_verified_outcome_signature(
    outcome: VerifiedOutcome, trusted_verifiers: Mapping[str, Any]
) -> bool:
    """True only for an Ed25519 signature from the row's trusted verifier."""
    if not isinstance(outcome, VerifiedOutcome):
        return False
    if not outcome.signature or not outcome.signer_key_id:
        return False
    if outcome.signer_key_id != outcome.verifier_id:
        return False
    key = trusted_verifiers.get(outcome.signer_key_id)
    if key is None:
        return False
    try:
        from cryptography.exceptions import InvalidSignature

        signature = _b64url_decode(
            outcome.signature.removeprefix(VERIFIED_OUTCOME_SIGNATURE_PREFIX)
        )
        key.verify(signature, _outcome_signing_payload(outcome))
        return True
    except (InvalidSignature, ValueError, TypeError, KeyError):
        return False
    except Exception:
        return False


def build_verified_outcome(
    *,
    record: VerificationRecord,
    record_hash: str,
    resolution: AttributionResolution,
) -> VerifiedOutcome:
    """Build an unsigned projection row, or raise when the inputs are unsafe."""
    if not isinstance(record, VerificationRecord):
        raise VerifiedOutcomeError("verification_record_required")
    if record.result not in OUTCOME_RESULTS:
        raise VerifiedOutcomeError("verified_outcome_result_not_projectable")
    if not record.independent:
        raise VerifiedOutcomeError("verified_outcome_not_independent")
    if not record.producer_id:
        raise VerifiedOutcomeError("verified_outcome_producer_required")
    if record.verifier_id == record.producer_id:
        raise VerifiedOutcomeError("verified_outcome_verifier_matches_producer")
    if not record.signature or not record.signer_key_id:
        raise VerifiedOutcomeError("verified_outcome_requires_signed_record")
    if record.signer_key_id != record.verifier_id:
        raise VerifiedOutcomeError("verified_outcome_record_signer_mismatch")
    if not isinstance(resolution, AttributionResolution) or not resolution.resolved:
        raise VerifiedOutcomeError("verified_outcome_attribution_unresolved")
    if resolution.engine_id != record.producer_id:
        raise VerifiedOutcomeError("verified_outcome_engine_producer_mismatch")
    if verification_binding_hash(record) != str(record_hash):
        raise VerifiedOutcomeError("verified_outcome_record_hash_mismatch")
    return VerifiedOutcome(
        verification_id=record.verification_id,
        workspace_id=record.workspace_id,
        mission_id=record.mission_id,
        task_id=record.task_id,
        engine_id=resolution.engine_id,
        capability=resolution.capability,
        producer_id=record.producer_id,
        verifier_id=record.verifier_id,
        result=record.result,
        record_hash=str(record_hash),
        verified_at=record.verified_at,
    )


def project_verified_outcome(
    *,
    record: VerificationRecord,
    resolution: AttributionResolution,
    private_key: Any,
) -> VerifiedOutcome | None:
    """Resolve, build and sign a projection row, or return ``None`` to skip.

    ``None`` is returned for every non-projectable case (UNCERTAIN /
    INSUFFICIENT_EVIDENCE, unresolved or ambiguous attribution, invalid inputs).
    It never raises for those conditions so a verification result is never
    failed because a derived projection could not be produced.
    """
    try:
        if not isinstance(record, VerificationRecord):
            return None
        if record.result not in OUTCOME_RESULTS:
            return None
        if not isinstance(resolution, AttributionResolution) or not resolution.resolved:
            return None
        outcome = build_verified_outcome(
            record=record,
            record_hash=verification_binding_hash(record),
            resolution=resolution,
        )
        return sign_verified_outcome(outcome, private_key, signer_key_id=record.verifier_id)
    except (VerifiedOutcomeError, VerificationContractError):
        return None


@dataclass(frozen=True)
class InMemoryVerifiedOutcomeStore:
    """Bounded in-memory store/reader for tests and explicit operator wiring."""

    max_rows_per_workspace: int = 100_000
    _rows: list[VerifiedOutcome] = field(default_factory=list, init=False, repr=False)

    def persist(self, outcome: VerifiedOutcome) -> None:
        if not isinstance(outcome, VerifiedOutcome):
            raise VerifiedOutcomeError("verified_outcome_required")
        if not outcome.signature or not outcome.signer_key_id:
            raise VerifiedOutcomeError("verified_outcome_requires_signature")
        for existing in self._rows:
            if existing.verification_id == outcome.verification_id:
                if existing.outcome_hash() == outcome.outcome_hash():
                    return
                raise VerifiedOutcomeConflict(
                    "verification_id_already_bound_to_different_outcome"
                )
        if sum(
            1 for row in self._rows if row.workspace_id == outcome.workspace_id
        ) >= self.max_rows_per_workspace:
            raise VerifiedOutcomeCapacityExceeded("verified_outcome_row_cap_reached")
        self._rows.append(outcome)

    def get(self, verification_id: str) -> VerifiedOutcome | None:
        identifier = str(verification_id or "").strip()
        for row in self._rows:
            if row.verification_id == identifier:
                return row
        return None

    def outcomes_for(
        self,
        *,
        workspace_id: str,
        engine_id: str,
        capability: str,
        limit: int = 200,
    ) -> Sequence[VerifiedOutcome]:
        workspace = str(workspace_id or "").strip()
        engine = str(engine_id or "").strip()
        cap = str(capability or "").strip()
        matched = [
            row
            for row in self._rows
            if row.workspace_id == workspace
            and row.engine_id == engine
            and row.capability == cap
        ]
        matched.sort(key=lambda row: row.verified_at, reverse=True)
        return tuple(matched[: max(0, int(limit))])

    def __len__(self) -> int:
        return len(self._rows)


class PostgresVerifiedOutcomeStore:
    """Append-only store for signed verified-outcome projections.

    Runs only under the verifier's dedicated, workspace-bound login. The table
    is protected by forced workspace RLS and an append-only trigger; this class
    never issues UPDATE or DELETE.
    """

    def __init__(
        self,
        connection_factory=None,
        *,
        database_url: str | None = None,
        max_rows_per_workspace: int = 100_000,
    ) -> None:
        self._database_url = (
            database_url
            if database_url is not None
            else os.getenv("KDO_VERIFICATION_DATABASE_URL", "")
        ).strip()
        self._connection_factory = connection_factory
        if isinstance(max_rows_per_workspace, bool) or not isinstance(
            max_rows_per_workspace, int
        ) or max_rows_per_workspace < 1:
            raise ValueError("max_rows_per_workspace_invalid")
        self._max_rows_per_workspace = max_rows_per_workspace
        if not self._database_url and self._connection_factory is None:
            raise VerifiedOutcomeStoreUnavailable(
                "KDO_VERIFICATION_DATABASE_URL is required; privileged fallback is forbidden"
            )

    def _connect(self):
        if self._connection_factory is not None:
            return self._connection_factory()
        try:
            import psycopg
            return psycopg.connect(self._database_url, connect_timeout=5)
        except Exception as exc:
            raise VerifiedOutcomeStoreUnavailable(
                "could not connect to the restricted verification ledger"
            ) from exc

    @contextmanager
    def _transaction(self, workspace_id: str) -> Iterator[Any]:
        workspace = str(workspace_id or "").strip()
        if not workspace:
            raise ValueError("workspace_id is required")
        connection = self._connect()
        try:
            with connection:
                with connection.cursor() as cursor:
                    try:
                        assert_workspace_bound_verification_login(cursor, workspace)
                    except WorkspaceDatabaseBoundaryError as exc:
                        raise VerifiedOutcomeStoreUnavailable(str(exc)) from exc
                    yield cursor
        finally:
            connection.close()

    @staticmethod
    def _validate(outcome: VerifiedOutcome) -> str:
        if not isinstance(outcome, VerifiedOutcome):
            raise VerifiedOutcomeError("verified_outcome_required")
        if not outcome.signature or not outcome.signer_key_id:
            raise VerifiedOutcomeError("verified_outcome_requires_signature")
        return outcome.outcome_hash()

    def persist(self, outcome: VerifiedOutcome) -> None:
        outcome_hash = self._validate(outcome)
        workspace = outcome.workspace_id
        with self._transaction(workspace) as cursor:
            cursor.execute(
                "SELECT count(*) FROM public.kdo_verified_outcomes WHERE workspace_id = %s",
                (workspace,),
            )
            row = cursor.fetchone()
            count = int(row[0]) if row else 0
            if count >= self._max_rows_per_workspace:
                raise VerifiedOutcomeCapacityExceeded("verified_outcome_row_cap_reached")
            cursor.execute(
                """INSERT INTO public.kdo_verified_outcomes
                       (verification_id, workspace_id, mission_id, task_id,
                        engine_id, capability, producer_id, verifier_id, result,
                        record_hash, verified_at, outcome_hash, outcome_json)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                   ON CONFLICT (verification_id) DO NOTHING""",
                (
                    outcome.verification_id, workspace, outcome.mission_id,
                    outcome.task_id, outcome.engine_id, outcome.capability,
                    outcome.producer_id, outcome.verifier_id, outcome.result,
                    outcome.record_hash, outcome.verified_at, outcome_hash,
                    json.dumps(outcome.to_dict(), sort_keys=True, separators=(",", ":")),
                ),
            )
            if cursor.rowcount == 1:
                return
            cursor.execute(
                """SELECT workspace_id, outcome_hash
                     FROM public.kdo_verified_outcomes
                    WHERE verification_id = %s""",
                (outcome.verification_id,),
            )
            existing = cursor.fetchone()
            if (
                existing is None
                or str(existing[0]) != workspace
                or str(existing[1]) != outcome_hash
            ):
                raise VerifiedOutcomeConflict(
                    "verification_id_already_bound_to_different_outcome"
                )

    def get(
        self, *, workspace_id: str, verification_id: str
    ) -> VerifiedOutcome | None:
        workspace = str(workspace_id or "").strip()
        identifier = str(verification_id or "").strip()
        if not workspace or not identifier:
            raise ValueError("workspace_id and verification_id are required")
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """SELECT outcome_json, outcome_hash
                     FROM public.kdo_verified_outcomes
                    WHERE workspace_id = %s AND verification_id = %s""",
                (workspace, identifier),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            outcome = VerifiedOutcome.from_mapping(_mapping(row[0]))
            if outcome.outcome_hash() != str(row[1]):
                raise VerifiedOutcomeStoreUnavailable(
                    "persisted verified outcome failed integrity validation"
                )
            return outcome


class PostgresVerifiedOutcomeReader:
    """Read-only reader for the signed projection.

    Constructed only inside the verifier workload under its workspace-bound
    login. It is the transport the verifier may expose over its internal API so
    Director can consume outcomes *without* any database grant on the ledger.
    """

    def __init__(
        self,
        *,
        connection_factory: Any = None,
        database_url: str | None = None,
        connect_timeout: int = 5,
    ) -> None:
        self._database_url = (
            database_url
            if database_url is not None
            else os.getenv("KDO_VERIFICATION_DATABASE_URL", "")
        ).strip()
        self._connection_factory = connection_factory
        if connection_factory is None and not self._database_url:
            raise VerifiedOutcomeStoreUnavailable(
                "KDO_VERIFICATION_DATABASE_URL is required; privileged fallback is forbidden"
            )
        self._connect_timeout = max(1, min(int(connect_timeout), 30))

    def _connect(self):
        if self._connection_factory is not None:
            return self._connection_factory()
        try:
            import psycopg
            return psycopg.connect(
                self._database_url,
                connect_timeout=self._connect_timeout,
                application_name="kdo-verified-outcome-read",
            )
        except Exception as exc:
            raise VerifiedOutcomeStoreUnavailable(
                "restricted verification database connection unavailable"
            ) from exc

    def outcomes_for(
        self,
        *,
        workspace_id: str,
        engine_id: str,
        capability: str,
        limit: int = 200,
    ) -> Sequence[VerifiedOutcome]:
        workspace = str(workspace_id or "").strip()
        engine = str(engine_id or "").strip()
        cap = str(capability or "").strip()
        if not workspace or not engine or not cap:
            raise ValueError("workspace_id, engine_id and capability are required")
        bounded = max(1, min(int(limit), 1000))
        connection = self._connect()
        try:
            with connection:
                with connection.cursor() as cursor:
                    try:
                        assert_read_only_transaction(cursor)
                        assert_workspace_bound_verification_login(cursor, workspace)
                    except WorkspaceDatabaseBoundaryError as exc:
                        raise VerifiedOutcomeStoreUnavailable(str(exc)) from exc
                    cursor.execute(
                        """SELECT outcome_json, outcome_hash
                             FROM public.kdo_verified_outcomes
                            WHERE workspace_id = %s AND engine_id = %s AND capability = %s
                            ORDER BY verified_at DESC
                            LIMIT %s""",
                        (workspace, engine, cap, bounded),
                    )
                    rows = cursor.fetchall() or []
        finally:
            connection.close()
        outcomes: list[VerifiedOutcome] = []
        for record_json, outcome_hash in rows:
            outcome = VerifiedOutcome.from_mapping(_mapping(record_json))
            if outcome.outcome_hash() != str(outcome_hash):
                raise VerifiedOutcomeStoreUnavailable(
                    "persisted verified outcome failed integrity validation"
                )
            outcomes.append(outcome)
        return tuple(outcomes)


MISSION_SNAPSHOT_QUERY = """SELECT state_snapshot
      FROM public.director_missions
     WHERE mission_id = %s AND workspace_id = %s AND scope_type = 'workspace'"""


class PostgresAttributionResolver:
    """Resolve canonical (engine, capability) attribution inside the verifier.

    Reads the committed mission ``state_snapshot`` under the verifier's
    workspace-bound, read-only login. Every failure resolves to a refusal; the
    resolver never raises and never infers attribution from agent bindings.
    """

    def __init__(
        self,
        *,
        connection_factory: Any = None,
        database_url: str | None = None,
        connect_timeout: int = 5,
    ) -> None:
        self._database_url = (
            database_url
            if database_url is not None
            else os.getenv("KDO_VERIFICATION_DATABASE_URL", "")
        ).strip()
        self._connection_factory = connection_factory
        if connection_factory is None and not self._database_url:
            raise VerifiedOutcomeStoreUnavailable(
                "KDO_VERIFICATION_DATABASE_URL is required; privileged fallback is forbidden"
            )
        self._connect_timeout = max(1, min(int(connect_timeout), 30))

    def _connect(self):
        if self._connection_factory is not None:
            return self._connection_factory()
        try:
            import psycopg
            return psycopg.connect(
                self._database_url,
                connect_timeout=self._connect_timeout,
                application_name="kdo-verified-outcome-attribution",
            )
        except Exception as exc:
            raise VerifiedOutcomeStoreUnavailable(
                "restricted verification database connection unavailable"
            ) from exc

    def _read_snapshot(self, workspace_id: str, mission_id: str) -> Any:
        connection = self._connect()
        try:
            with connection:
                with connection.cursor() as cursor:
                    try:
                        assert_read_only_transaction(cursor)
                        assert_workspace_bound_verification_login(cursor, workspace_id)
                    except WorkspaceDatabaseBoundaryError as exc:
                        raise VerifiedOutcomeStoreUnavailable(str(exc)) from exc
                    cursor.execute(MISSION_SNAPSHOT_QUERY, (mission_id, workspace_id))
                    row = cursor.fetchone()
        finally:
            connection.close()
        return row[0] if row else None

    def resolve(self, record: VerificationRecord) -> AttributionResolution:
        if not isinstance(record, VerificationRecord):
            return AttributionResolution.refused(REASON_PRODUCER_MISMATCH)
        try:
            snapshot = self._read_snapshot(record.workspace_id, record.mission_id)
        except Exception:
            return AttributionResolution.refused(REASON_SOURCE_UNAVAILABLE)
        if snapshot is None:
            return AttributionResolution.refused(REASON_TASK_RESULT_MISSING)
        return resolve_canonical_attribution(
            producer_id=record.producer_id,
            task_id=record.task_id,
            state_snapshot=snapshot,
        )


__all__ = [
    "AttributionResolution",
    "InMemoryVerifiedOutcomeStore",
    "MISSION_SNAPSHOT_QUERY",
    "OUTCOME_RESULTS",
    "PostgresAttributionResolver",
    "PostgresVerifiedOutcomeReader",
    "PostgresVerifiedOutcomeStore",
    "REASON_AMBIGUOUS_CAPABILITY",
    "REASON_AMBIGUOUS_MULTI_AGENT",
    "REASON_ASSIGNMENT_MISMATCH",
    "REASON_CAPABILITY_MISSING",
    "REASON_ENGINE_MISSING",
    "REASON_PRODUCER_MISMATCH",
    "REASON_RESOLVED",
    "REASON_SOURCE_UNAVAILABLE",
    "REASON_TASK_RESULT_MISSING",
    "VERIFIED_OUTCOME_SCHEMA",
    "VERIFIED_OUTCOME_SIGNATURE_PREFIX",
    "VerifiedOutcome",
    "VerifiedOutcomeCapacityExceeded",
    "VerifiedOutcomeConflict",
    "VerifiedOutcomeError",
    "VerifiedOutcomeStoreUnavailable",
    "build_verified_outcome",
    "normalize_trusted_verifiers",
    "project_verified_outcome",
    "resolve_canonical_attribution",
    "sign_verified_outcome",
    "verify_verified_outcome_signature",
]
