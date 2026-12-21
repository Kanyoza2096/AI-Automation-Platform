"""Durable verified engine/capability outcome attribution (verifier boundary).

This module records, append-only, the fact that an independently verified PASS
belongs to a specific engine + capability for one workspace / mission / task.

Attribution is derived from committed canonical mission state
(``state_snapshot.task_results[task_id]``, falling back to
``state_snapshot.task_assignments[task_id]``) and is never inferred from
worker-wave membership: wave membership is a scheduling fact and says nothing
about which engine produced the verified artifact. The record's ``producer_id``
must equal the canonically bound engine, and the canonical binding must carry a
capability.

The attribution is advisory only. ``grants_execution_authority`` and
``grants_publish_authority`` are properties that are always ``False``: recording
or reading an attribution can never grant execution, verification or
publication authority. Adaptation that consumes these signals stays opt-in and
out of this module.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Protocol

from ..director.evidence_verification import (
    VerificationAuthority,
    VerificationRecord,
    verification_allows_completion,
    verification_binding_hash,
)
from .db_boundary import (
    WorkspaceDatabaseBoundaryError,
    assert_workspace_bound_verification_login,
)

OUTCOME_SCHEMA = "kdo.verified-engine-outcome.v1"
CANONICAL_BINDING_SOURCE = "director_mission_state.task_results"
CANONICAL_ASSIGNMENT_SOURCE = "director_mission_state.task_assignments"
MAX_ID_CHARS = 200
MAX_CAPABILITY_CHARS = 160

# Terminal task outcomes that can never back a verified PASS attribution.
_REJECTED_TASK_STATUSES = frozenset({"failed", "blocked", "cancelled"})


class EngineOutcomeAttributionError(ValueError):
    """An engine/capability outcome could not be safely attributed."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class EngineOutcomeAttributionStoreUnavailable(RuntimeError):
    """The dedicated verification ledger is not configured or reachable."""


class EngineOutcomeAttributionConflict(EngineOutcomeAttributionStoreUnavailable):
    """A verification ID is already bound to different attribution content."""


def _text(value: Any) -> str:
    return str(value or "").strip()


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise EngineOutcomeAttributionError(
                "canonical_mission_json_invalid"
            ) from exc
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {}


def _hash(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CanonicalEngineBinding:
    """Engine + capability bound to a task by committed mission state."""

    workspace_id: str
    mission_id: str
    task_id: str
    engine_id: str
    capability: str
    source: str = CANONICAL_BINDING_SOURCE

    def __post_init__(self) -> None:
        for name in ("workspace_id", "mission_id", "task_id", "engine_id"):
            if not _text(getattr(self, name)):
                raise EngineOutcomeAttributionError(f"binding_{name}_required")
        if not _text(self.capability):
            raise EngineOutcomeAttributionError("binding_capability_required")
        if len(_text(self.capability)) > MAX_CAPABILITY_CHARS:
            raise EngineOutcomeAttributionError("binding_capability_too_long")
        if self.source not in (CANONICAL_BINDING_SOURCE, CANONICAL_ASSIGNMENT_SOURCE):
            raise EngineOutcomeAttributionError("binding_source_not_canonical")


@dataclass(frozen=True)
class EngineOutcomeAttribution:
    """Advisory-only record that a verified PASS maps to engine + capability."""

    workspace_id: str
    mission_id: str
    task_id: str
    verification_id: str
    engine_id: str
    capability: str
    producer_id: str
    verifier_id: str
    signer_key_id: str
    result: str
    evidence_hash: str
    verified_at: str
    binding_source: str = CANONICAL_BINDING_SOURCE
    schema_version: str = OUTCOME_SCHEMA

    def __post_init__(self) -> None:
        if self.schema_version != OUTCOME_SCHEMA:
            raise EngineOutcomeAttributionError("unsupported_outcome_schema")
        for name in (
            "workspace_id",
            "mission_id",
            "task_id",
            "verification_id",
            "engine_id",
            "capability",
            "producer_id",
            "verifier_id",
            "signer_key_id",
        ):
            if not _text(getattr(self, name)):
                raise EngineOutcomeAttributionError(f"outcome_{name}_required")
        if self.result != "PASS":
            raise EngineOutcomeAttributionError("outcome_requires_verified_pass")
        if len(self.evidence_hash) != 64:
            raise EngineOutcomeAttributionError("outcome_evidence_hash_invalid")
        if self.binding_source not in (
            CANONICAL_BINDING_SOURCE,
            CANONICAL_ASSIGNMENT_SOURCE,
        ):
            raise EngineOutcomeAttributionError("outcome_binding_source_not_canonical")

    @property
    def grants_execution_authority(self) -> bool:
        return False

    @property
    def grants_publish_authority(self) -> bool:
        return False

    @property
    def authority(self) -> str:
        return "advisory_only"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "verification_id": self.verification_id,
            "engine_id": self.engine_id,
            "capability": self.capability,
            "producer_id": self.producer_id,
            "verifier_id": self.verifier_id,
            "signer_key_id": self.signer_key_id,
            "result": self.result,
            "evidence_hash": self.evidence_hash,
            "verified_at": self.verified_at,
            "binding_source": self.binding_source,
            "grants_execution_authority": False,
            "grants_publish_authority": False,
            "authority": "advisory_only",
        }

    def binding_hash(self) -> str:
        return _hash(self.to_dict())


def build_engine_outcome_attribution(
    record: VerificationRecord,
    binding: CanonicalEngineBinding,
    *,
    authority: VerificationAuthority,
) -> EngineOutcomeAttribution:
    """Compose an advisory attribution from a signed, independent PASS.

    Fails closed on every prerequisite: an unconfigured authority, an unsigned
    or untrusted signature, a non-independent or non-PASS record, a scope
    mismatch, a non-canonical binding source, or a producer that does not match
    the canonically bound engine.
    """

    if not isinstance(record, VerificationRecord):
        raise EngineOutcomeAttributionError("verification_record_required")
    if not isinstance(binding, CanonicalEngineBinding):
        raise EngineOutcomeAttributionError("canonical_engine_binding_required")
    if not isinstance(authority, VerificationAuthority):
        raise EngineOutcomeAttributionError("verification_authority_required")
    if not authority.has_trusted_verifiers:
        raise EngineOutcomeAttributionError("verification_authority_unconfigured")
    if not verification_allows_completion(record):
        raise EngineOutcomeAttributionError("verified_independent_pass_required")
    if not authority.verify_signature(record):
        raise EngineOutcomeAttributionError("verification_signature_not_trusted")
    if (
        record.workspace_id != binding.workspace_id
        or record.mission_id != binding.mission_id
        or record.task_id != binding.task_id
    ):
        raise EngineOutcomeAttributionError("attribution_scope_mismatch")
    if _text(record.producer_id) != _text(binding.engine_id):
        raise EngineOutcomeAttributionError("producer_does_not_match_canonical_binding")

    return EngineOutcomeAttribution(
        workspace_id=record.workspace_id,
        mission_id=record.mission_id,
        task_id=record.task_id,
        verification_id=record.verification_id,
        engine_id=binding.engine_id,
        capability=binding.capability,
        producer_id=record.producer_id,
        verifier_id=record.verifier_id,
        signer_key_id=record.signer_key_id,
        result=record.result,
        evidence_hash=verification_binding_hash(record),
        verified_at=record.verified_at,
        binding_source=binding.source,
    )


class CanonicalTaskReader(Protocol):
    def read_task(
        self, *, workspace_id: str, mission_id: str, task_id: str
    ) -> Mapping[str, Any] | None: ...

    def read_mission(
        self, *, workspace_id: str, mission_id: str
    ) -> Mapping[str, Any] | None: ...


@dataclass(frozen=True)
class DirectorCanonicalEngineBindingSource:
    """Resolve engine + capability from committed Director mission state."""

    reader: CanonicalTaskReader

    async def load_binding(
        self, *, workspace_id: str, mission_id: str, task_id: str
    ) -> CanonicalEngineBinding:
        workspace = _text(workspace_id)
        mission = _text(mission_id)
        task = _text(task_id)
        if not workspace or not mission or not task:
            raise EngineOutcomeAttributionError("canonical_binding_scope_required")
        for value in (workspace, mission, task):
            if len(value) > MAX_ID_CHARS:
                raise EngineOutcomeAttributionError(
                    "canonical_binding_identifier_too_long"
                )

        try:
            task_row = self.reader.read_task(
                workspace_id=workspace, mission_id=mission, task_id=task
            )
            if inspect.isawaitable(task_row):
                task_row = await task_row
            mission_row = self.reader.read_mission(
                workspace_id=workspace, mission_id=mission
            )
            if inspect.isawaitable(mission_row):
                mission_row = await mission_row
        except EngineOutcomeAttributionError:
            raise
        except Exception as exc:
            raise EngineOutcomeAttributionError(
                "canonical_binding_source_unavailable"
            ) from exc

        if not isinstance(task_row, Mapping) or not isinstance(mission_row, Mapping):
            raise EngineOutcomeAttributionError("canonical_binding_not_found")

        return self._build_binding(
            workspace_id=workspace,
            mission_id=mission,
            task_id=task,
            task_row=task_row,
            mission_row=mission_row,
        )

    @staticmethod
    def _build_binding(
        *,
        workspace_id: str,
        mission_id: str,
        task_id: str,
        task_row: Mapping[str, Any],
        mission_row: Mapping[str, Any],
    ) -> CanonicalEngineBinding:
        if (
            _text(mission_row.get("mission_id")) != mission_id
            or _text(mission_row.get("workspace_id")) != workspace_id
            or _text(mission_row.get("scope_type")) != "workspace"
        ):
            raise EngineOutcomeAttributionError("canonical_mission_scope_mismatch")
        if (
            _text(task_row.get("id")) != task_id
            or _text(task_row.get("workspace_id")) != workspace_id
            or _text(task_row.get("scope_type")) != "workspace"
        ):
            raise EngineOutcomeAttributionError("canonical_task_scope_mismatch")

        payload = _mapping(task_row.get("payload"))
        if (
            _text(payload.get("mission_id")) != mission_id
            or _text(payload.get("workspace_id")) != workspace_id
        ):
            raise EngineOutcomeAttributionError("canonical_task_payload_scope_mismatch")

        snapshot = _mapping(mission_row.get("state_snapshot"))
        task_status = _mapping(snapshot.get("task_status"))
        if _text(task_status.get(task_id)) in _REJECTED_TASK_STATUSES:
            raise EngineOutcomeAttributionError("canonical_task_outcome_not_attributable")

        result = _mapping(_mapping(snapshot.get("task_results")).get(task_id))
        source = CANONICAL_BINDING_SOURCE
        if not result:
            result = _mapping(_mapping(snapshot.get("task_assignments")).get(task_id))
            source = CANONICAL_ASSIGNMENT_SOURCE
        if not result:
            raise EngineOutcomeAttributionError("canonical_task_binding_required")

        engine_id = _text(result.get("engine_id"))
        capability = _text(result.get("capability"))
        if not engine_id:
            raise EngineOutcomeAttributionError("canonical_task_engine_required")
        if not capability:
            raise EngineOutcomeAttributionError("canonical_task_capability_required")
        return CanonicalEngineBinding(
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            engine_id=engine_id,
            capability=capability,
            source=source,
        )


class PostgresEngineOutcomeAttributionStore:
    """Append-only store using a dedicated kdo_verification_writer login."""

    def __init__(self, connection_factory: Any = None, *, database_url: str | None = None):
        self._database_url = (
            database_url
            if database_url is not None
            else os.getenv("KDO_VERIFICATION_DATABASE_URL", "")
        ).strip()
        self._connection_factory = connection_factory
        if not self._database_url and self._connection_factory is None:
            raise EngineOutcomeAttributionStoreUnavailable(
                "KDO_VERIFICATION_DATABASE_URL is required; privileged fallback is forbidden"
            )

    def _connect(self):
        if self._connection_factory is not None:
            return self._connection_factory()
        try:
            import psycopg

            return psycopg.connect(self._database_url, connect_timeout=5)
        except Exception as exc:
            raise EngineOutcomeAttributionStoreUnavailable(
                "could not connect to the restricted verification ledger"
            ) from exc

    @contextmanager
    def _transaction(self, workspace_id: str) -> Iterator[Any]:
        workspace = _text(workspace_id)
        if not workspace:
            raise EngineOutcomeAttributionError("workspace_id_required")
        connection = self._connect()
        try:
            with connection:
                with connection.cursor() as cursor:
                    try:
                        assert_workspace_bound_verification_login(cursor, workspace)
                    except WorkspaceDatabaseBoundaryError as exc:
                        raise EngineOutcomeAttributionStoreUnavailable(str(exc)) from exc
                    yield cursor
        finally:
            connection.close()

    @staticmethod
    def _validate(attribution: EngineOutcomeAttribution) -> str:
        if not isinstance(attribution, EngineOutcomeAttribution):
            raise EngineOutcomeAttributionError("engine_outcome_attribution_required")
        if attribution.grants_execution_authority or attribution.grants_publish_authority:
            raise EngineOutcomeAttributionError("attribution_must_be_advisory_only")
        return attribution.binding_hash()

    def persist(self, attribution: EngineOutcomeAttribution) -> None:
        """Insert once; identical retries are idempotent, changed content conflicts."""
        record_hash = self._validate(attribution)
        workspace = attribution.workspace_id
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """INSERT INTO public.kdo_verified_engine_outcomes
                       (verification_id, workspace_id, mission_id, task_id,
                        engine_id, capability, producer_id, verifier_id,
                        signer_key_id, result, evidence_hash, binding_source,
                        record_hash, record_json, verified_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                   ON CONFLICT (verification_id) DO NOTHING""",
                (
                    attribution.verification_id,
                    workspace,
                    attribution.mission_id,
                    attribution.task_id,
                    attribution.engine_id,
                    attribution.capability,
                    attribution.producer_id,
                    attribution.verifier_id,
                    attribution.signer_key_id,
                    attribution.result,
                    attribution.evidence_hash,
                    attribution.binding_source,
                    record_hash,
                    json.dumps(attribution.to_dict(), sort_keys=True, separators=(",", ":")),
                    attribution.verified_at,
                ),
            )
            if cursor.rowcount == 1:
                return
            cursor.execute(
                """SELECT workspace_id, mission_id, task_id, record_hash
                     FROM public.kdo_verified_engine_outcomes
                    WHERE verification_id = %s
                      AND workspace_id = %s
                      AND mission_id = %s
                      AND task_id = %s""",
                (
                    attribution.verification_id,
                    workspace,
                    attribution.mission_id,
                    attribution.task_id,
                ),
            )
            existing = cursor.fetchone()
            if existing is None or str(existing[3]) != record_hash:
                raise EngineOutcomeAttributionConflict(
                    "verification_id_already_bound_to_different_attribution"
                )

    def get(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        task_id: str,
        verification_id: str,
    ) -> EngineOutcomeAttribution | None:
        workspace = _text(workspace_id)
        mission = _text(mission_id)
        task = _text(task_id)
        identifier = _text(verification_id)
        if not all((workspace, mission, task, identifier)):
            raise EngineOutcomeAttributionError(
                "workspace_id, mission_id, task_id and verification_id are required"
            )
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """SELECT record_json, record_hash
                     FROM public.kdo_verified_engine_outcomes
                    WHERE workspace_id = %s AND mission_id = %s
                      AND task_id = %s AND verification_id = %s""",
                (workspace, mission, task, identifier),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        raw = row[0]
        if isinstance(raw, str):
            raw = json.loads(raw)
        attribution = EngineOutcomeAttribution(
            workspace_id=str(raw["workspace_id"]),
            mission_id=str(raw["mission_id"]),
            task_id=str(raw["task_id"]),
            verification_id=str(raw["verification_id"]),
            engine_id=str(raw["engine_id"]),
            capability=str(raw["capability"]),
            producer_id=str(raw["producer_id"]),
            verifier_id=str(raw["verifier_id"]),
            signer_key_id=str(raw["signer_key_id"]),
            result=str(raw["result"]),
            evidence_hash=str(raw["evidence_hash"]),
            verified_at=str(raw["verified_at"]),
            binding_source=str(raw["binding_source"]),
        )
        if attribution.binding_hash() != str(row[1]):
            raise EngineOutcomeAttributionStoreUnavailable(
                "persisted attribution failed integrity or scope validation"
            )
        return attribution


__all__ = [
    "CANONICAL_ASSIGNMENT_SOURCE",
    "CANONICAL_BINDING_SOURCE",
    "CanonicalEngineBinding",
    "CanonicalTaskReader",
    "DirectorCanonicalEngineBindingSource",
    "EngineOutcomeAttribution",
    "EngineOutcomeAttributionConflict",
    "EngineOutcomeAttributionError",
    "EngineOutcomeAttributionStoreUnavailable",
    "OUTCOME_SCHEMA",
    "PostgresEngineOutcomeAttributionStore",
    "build_engine_outcome_attribution",
]
