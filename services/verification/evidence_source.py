"""Independent evidence retrieval for the standalone verifier.

Evidence must come from a durable, append-only ledger that the verifier reads
itself. Producer-supplied evidence payloads are never trusted, and refs are not
interpreted as free-form paths or URLs.

Only one scheme is accepted:

    kdo.testing.evidence:<evidence_id>

``<evidence_id>`` is the primary key of a record in
``public.kdo_system_testing_evidence`` (migration 229), an append-only,
per-tenant hash chain. The verifier:

1. reads the evidence refs Director recorded for this exact mission/task from
   the append-only mission journal,
2. reads each ledger record by its globally unique id and requires the record's
   workspace to match the requested workspace,
3. recomputes the payload digest and the record hash, and verifies the whole
   tenant chain from genesis with the shared contract helpers,
4. only then emits an :class:`EvidenceRecord` with
   ``trust_class="verified_primary"``.

Any unresolved, unsupported, duplicated, cross-workspace or chain-invalid ref
fails closed. Ref contents are never executed, resolved as a URL, or read from
the producer's own store.

Residual limitation: the System Testing ledger records run scope, not mission
or task scope. Mission/task binding comes from Director's append-only journal,
so a producer that is entitled to submit evidence for its own task could cite
another task's run evidence in the same workspace. See
``docs/NATIVE_KDO_VERIFICATION_ENGINE.md`` for the required follow-up.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, Sequence

from services.director.evidence_verification import EvidenceRecord
from services.kdo_system_testing_contracts import (
    evidence_record_hash,
    sha256_text,
    verify_evidence_rows,
)

from .db_boundary import (
    WorkspaceDatabaseBoundaryError,
    assert_read_only_transaction,
    assert_workspace_bound_verification_login,
)

EVIDENCE_REF_PREFIX = "kdo.testing.evidence:"
EVIDENCE_ID_PATTERN = re.compile(r"^ev-[0-9a-f]{32}$")
TEST_ID_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
TEST_RESULT_STATUSES = frozenset({"passed", "failed", "insufficient_evidence", "not_tested"})
MAX_REF_CHARS = 200
DEFAULT_MAX_EVIDENCE_REFS = 100
DEFAULT_MAX_CHAIN_RECORDS = 5000
DEFAULT_MAX_JOURNAL_EVENTS = 500
ADAPTER_NAME = "kdo_system_testing_evidence_chain"
ADAPTER_VERSION = "v1"


class EvidenceSourceError(RuntimeError):
    """Evidence could not be independently retrieved or verified."""


class MissionJournalReader(Protocol):
    async def read_task_evidence_events(
        self, *, workspace_id: str, mission_id: str, task_id: str, limit: int
    ) -> Sequence[Mapping[str, Any]]: ...


class EvidenceLedgerReader(Protocol):
    async def read_evidence(
        self, *, workspace_id: str, evidence_id: str
    ) -> Mapping[str, Any] | None: ...

    async def read_workspace_chain(
        self, *, workspace_id: str, limit: int
    ) -> Sequence[Mapping[str, Any]]: ...


def _text(value: Any) -> str:
    return str(value or "").strip()


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise EvidenceSourceError("evidence_journal_json_invalid") from exc
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {}


def _sequence(value: Any) -> tuple[Any, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise EvidenceSourceError("evidence_journal_json_invalid") from exc
        if isinstance(parsed, (list, tuple)):
            return tuple(parsed)
    return ()


def parse_evidence_ref(ref: str) -> str:
    """Return the ledger evidence id for a supported ref, else fail closed."""
    value = _text(ref)
    if not value or len(value) > MAX_REF_CHARS:
        raise EvidenceSourceError("evidence_ref_invalid")
    if not value.startswith(EVIDENCE_REF_PREFIX):
        raise EvidenceSourceError("unsupported_evidence_ref_scheme")
    evidence_id = value[len(EVIDENCE_REF_PREFIX):]
    if not EVIDENCE_ID_PATTERN.fullmatch(evidence_id):
        raise EvidenceSourceError("evidence_ref_invalid")
    return evidence_id


def _observed_at(value: Any) -> str:
    text = _text(value)
    if not text:
        raise EvidenceSourceError("evidence_record_timestamp_missing")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EvidenceSourceError("evidence_record_timestamp_invalid") from exc
    if parsed.tzinfo is None:
        raise EvidenceSourceError("evidence_record_timestamp_not_timezone_aware")
    return parsed.astimezone(timezone.utc).isoformat()


class KdoTestingEvidenceSource:
    """Retrieve verified evidence records for one canonical task."""

    def __init__(
        self,
        *,
        journal_reader: MissionJournalReader,
        ledger_reader: EvidenceLedgerReader,
        max_evidence_refs: int = DEFAULT_MAX_EVIDENCE_REFS,
        max_chain_records: int = DEFAULT_MAX_CHAIN_RECORDS,
        max_journal_events: int = DEFAULT_MAX_JOURNAL_EVENTS,
    ) -> None:
        if journal_reader is None or ledger_reader is None:
            raise ValueError("evidence_source_readers_required")
        self._journal = journal_reader
        self._ledger = ledger_reader
        self._max_refs = max(1, min(int(max_evidence_refs), 100))
        self._max_chain = max(1, int(max_chain_records))
        self._max_events = max(1, min(int(max_journal_events), 2000))

    async def load_task_evidence(
        self, *, workspace_id: str, mission_id: str, task_id: str
    ) -> Sequence[EvidenceRecord]:
        workspace = _text(workspace_id)
        mission = _text(mission_id)
        task = _text(task_id)
        if not workspace or not mission or not task:
            raise EvidenceSourceError("evidence_scope_required")

        events = await self._journal.read_task_evidence_events(
            workspace_id=workspace,
            mission_id=mission,
            task_id=task,
            limit=self._max_events + 1,
        )
        events = tuple(events or ())
        if len(events) > self._max_events:
            raise EvidenceSourceError("evidence_journal_limit_exceeded")

        refs: list[str] = []
        seen_refs: set[str] = set()
        for event in events:
            if not isinstance(event, Mapping):
                raise EvidenceSourceError("evidence_journal_event_invalid")
            if (
                _text(event.get("workspace_id")) != workspace
                or _text(event.get("mission_id")) != mission
                or _text(event.get("task_id")) != task
            ):
                raise EvidenceSourceError("evidence_journal_scope_mismatch")
            for item in _sequence(event.get("evidence_refs")):
                if not isinstance(item, Mapping):
                    raise EvidenceSourceError("evidence_ref_invalid")
                ref = _text(item.get("ref"))
                if not ref:
                    raise EvidenceSourceError("evidence_ref_invalid")
                if ref in seen_refs:
                    continue
                seen_refs.add(ref)
                refs.append(ref)

        if not refs:
            return ()
        if len(refs) > self._max_refs:
            raise EvidenceSourceError("evidence_ref_limit_exceeded")

        evidence_ids = [parse_evidence_ref(ref) for ref in refs]
        if len(set(evidence_ids)) != len(evidence_ids):
            raise EvidenceSourceError("evidence_ref_duplicate")
        chain_index = await self._load_verified_chain(
            workspace_id=workspace, required_ids=set(evidence_ids)
        )

        records: list[EvidenceRecord] = []
        for ref, evidence_id in zip(refs, evidence_ids):
            row = chain_index.get(evidence_id)
            if row is None:
                raise EvidenceSourceError("evidence_ref_not_in_verified_chain")
            record = self._verify_row(
                row=row,
                ref=ref,
                evidence_id=evidence_id,
                workspace_id=workspace,
                mission_id=mission,
                task_id=task,
            )
            records.append(record)
        return tuple(records)

    async def _load_verified_chain(
        self, *, workspace_id: str, required_ids: set[str]
    ) -> dict[str, Mapping[str, Any]]:
        rows = await self._ledger.read_workspace_chain(
            workspace_id=workspace_id, limit=self._max_chain + 1
        )
        rows = tuple(rows or ())
        if len(rows) > self._max_chain:
            raise EvidenceSourceError("evidence_chain_limit_exceeded")
        if not rows:
            raise EvidenceSourceError("evidence_chain_unavailable")

        by_tenant: dict[str, list[Mapping[str, Any]]] = {}
        for row in rows:
            if not isinstance(row, Mapping):
                raise EvidenceSourceError("evidence_chain_record_invalid")
            if _text(row.get("workspace_id")) != workspace_id:
                raise EvidenceSourceError("evidence_chain_scope_mismatch")
            tenant = _text(row.get("tenant_id"))
            if not tenant:
                raise EvidenceSourceError("evidence_chain_record_incomplete")
            by_tenant.setdefault(tenant, []).append(row)

        required_groups = [
            group
            for group in by_tenant.values()
            if any(_text(item.get("evidence_id")) in required_ids for item in group)
        ]
        if not required_groups:
            raise EvidenceSourceError("evidence_ref_not_in_verified_chain")

        index: dict[str, Mapping[str, Any]] = {}
        for group in required_groups:
            try:
                ordered = sorted(group, key=lambda item: int(item["scope_seq"]))
            except (KeyError, TypeError, ValueError) as exc:
                raise EvidenceSourceError("evidence_chain_sequence_invalid") from exc
            try:
                result = verify_evidence_rows(ordered)
            except Exception as exc:
                raise EvidenceSourceError("evidence_chain_unverifiable") from exc
            if not result.get("valid"):
                raise EvidenceSourceError(
                    "evidence_chain_invalid:" + _text(result.get("reason"))
                )
            for item in ordered:
                evidence_id = _text(item.get("evidence_id"))
                if not evidence_id or evidence_id in index:
                    raise EvidenceSourceError("evidence_chain_record_not_unique")
                enriched = dict(item)
                enriched["_chain_records"] = result.get("records")
                enriched["_chain_head"] = result.get("head")
                index[evidence_id] = enriched
        return index

    def _verify_row(
        self,
        *,
        row: Mapping[str, Any],
        ref: str,
        evidence_id: str,
        workspace_id: str,
        mission_id: str,
        task_id: str,
    ) -> EvidenceRecord:
        if (
            _text(row.get("evidence_id")) != evidence_id
            or _text(row.get("workspace_id")) != workspace_id
        ):
            raise EvidenceSourceError("evidence_record_scope_mismatch")

        tenant_id = _text(row.get("tenant_id"))
        run_id = _text(row.get("run_id"))
        event_type = _text(row.get("event_type"))
        payload_json = row.get("payload_json")
        payload_sha256 = _text(row.get("payload_sha256"))
        previous_hash = _text(row.get("previous_hash"))
        record_hash = _text(row.get("record_hash"))
        created_at = _text(row.get("created_at"))
        if (
            not tenant_id
            or not run_id
            or not event_type
            or not isinstance(payload_json, str)
            or not payload_json
            or not payload_sha256
            or not previous_hash
            or not record_hash
        ):
            raise EvidenceSourceError("evidence_record_incomplete")

        try:
            scope_seq = int(row.get("scope_seq"))
        except (TypeError, ValueError) as exc:
            raise EvidenceSourceError("evidence_record_sequence_invalid") from exc

        if sha256_text(payload_json) != payload_sha256:
            raise EvidenceSourceError("evidence_payload_digest_mismatch")
        try:
            evidence_payload = json.loads(payload_json)
        except (TypeError, json.JSONDecodeError) as exc:
            raise EvidenceSourceError("evidence_payload_json_invalid") from exc
        if not isinstance(evidence_payload, Mapping):
            raise EvidenceSourceError("evidence_payload_scope_invalid")
        if (
            _text(evidence_payload.get("workspace_id")) != workspace_id
            or _text(evidence_payload.get("mission_id")) != mission_id
            or _text(evidence_payload.get("task_id")) != task_id
        ):
            raise EvidenceSourceError("evidence_payload_task_scope_mismatch")
        verification_facts: dict[str, Any] = {"event_type": event_type}
        if event_type == "test_result":
            test_id = _text(evidence_payload.get("test_id"))
            status = _text(evidence_payload.get("status")).lower()
            duration_ms = evidence_payload.get("duration_ms")
            if (
                not TEST_ID_PATTERN.fullmatch(test_id)
                or status not in TEST_RESULT_STATUSES
                or isinstance(duration_ms, bool)
                or not isinstance(duration_ms, int)
                or duration_ms < 0
                or duration_ms > 3_600_000
            ):
                raise EvidenceSourceError("evidence_test_result_facts_invalid")
            verification_facts.update({
                "test_id": test_id,
                "status": status,
                "duration_ms": duration_ms,
            })

        expected_hash = evidence_record_hash(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            run_id=run_id,
            scope_seq=scope_seq,
            event_type=event_type,
            payload_sha256=payload_sha256,
            previous_hash=previous_hash,
            created_at=created_at,
        )
        if expected_hash != record_hash:
            raise EvidenceSourceError("evidence_record_hash_mismatch")

        return EvidenceRecord(
            evidence_id=evidence_id,
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            source="kdo_system_testing_evidence",
            source_type="kdo_testing_evidence_chain",
            content_hash="sha256:" + record_hash,
            observed_at=_observed_at(created_at),
            trust_class="verified_primary",
            provenance={
                "adapter": ADAPTER_NAME,
                "adapter_version": ADAPTER_VERSION,
                "ledger": "public.kdo_system_testing_evidence",
                "journal_ref": ref,
                "journal_binding": "director_mission_events",
                "evidence_id": evidence_id,
                "run_id": run_id,
                "scope_seq": scope_seq,
                "event_type": event_type,
                "verification_facts": verification_facts,
                "payload_sha256": payload_sha256,
                "previous_hash": previous_hash,
                "record_hash": record_hash,
                "chain_verified_from_genesis": True,
                "chain_records": row.get("_chain_records"),
                "chain_head": row.get("_chain_head"),
            },
            limitations=(
                "ledger_chain_is_workspace_scoped; mission_and_task_scope_is_bound_by_immutable_payload_and_director_journal",
            ),
        )


JOURNAL_QUERY = """SELECT e.workspace_id, e.mission_id, e.task_id, e.event_type,
              e.sequence_number, e.evidence_refs
       FROM public.director_mission_events AS e
       JOIN public.director_missions AS m
         ON m.mission_id = e.mission_id
        AND m.scope_type = 'workspace'
        AND m.workspace_id = e.workspace_id
      WHERE e.workspace_id = %s
        AND e.mission_id = %s
        AND e.task_id = %s
        AND e.scope_type = 'workspace'
        AND e.event_type IN ('engine.evidence.submitted', 'task.completed')
      ORDER BY e.sequence_number ASC
      LIMIT %s"""

EVIDENCE_QUERY = """SELECT evidence_id, tenant_id, workspace_id, run_id, scope_seq,
              event_type, payload_json, payload_sha256, previous_hash,
              record_hash, created_at
       FROM public.kdo_system_testing_evidence
      WHERE evidence_id = %s AND workspace_id = %s"""

CHAIN_QUERY = """SELECT evidence_id, tenant_id, workspace_id, run_id, scope_seq,
              event_type, payload_json, payload_sha256, previous_hash,
              record_hash, created_at
       FROM public.kdo_system_testing_evidence
      WHERE workspace_id = %s
      ORDER BY tenant_id ASC, scope_seq ASC
      LIMIT %s"""


class PostgresEvidenceReaders:
    """Read-only PostgreSQL readers for journal refs and ledger records.

    Uses the verifier's dedicated workspace-bound login. Requires explicit
    SELECT privileges plus a workspace-scoped RLS policy on
    ``director_mission_events`` and ``kdo_system_testing_evidence``; both are
    operator provisioning steps and are not applied by this repository.
    """

    def __init__(
        self,
        *,
        connection_factory: Any = None,
        database_url: str | None = None,
        connect_timeout: int = 5,
    ) -> None:
        self._database_url = _text(
            database_url
            if database_url is not None
            else os.getenv("KDO_VERIFICATION_DATABASE_URL", "")
        )
        if connection_factory is None and not self._database_url:
            raise EvidenceSourceError(
                "KDO_VERIFICATION_DATABASE_URL is required; no privileged fallback is permitted"
            )
        self._connection_factory = connection_factory
        self._connect_timeout = max(1, min(int(connect_timeout), 30))

    def _connect(self):
        if self._connection_factory is not None:
            return self._connection_factory()
        try:
            import psycopg
            return psycopg.connect(
                self._database_url,
                connect_timeout=self._connect_timeout,
                application_name="kdo-verification-evidence-read",
            )
        except Exception as exc:
            raise EvidenceSourceError(
                "restricted verification database connection unavailable"
            ) from exc

    async def read_task_evidence_events(
        self, *, workspace_id: str, mission_id: str, task_id: str, limit: int
    ) -> Sequence[Mapping[str, Any]]:
        rows = await asyncio.to_thread(
            self._fetchall,
            JOURNAL_QUERY,
            (workspace_id, mission_id, task_id, max(1, int(limit))),
            workspace_id,
        )
        return tuple(
            {
                "workspace_id": row[0],
                "mission_id": row[1],
                "task_id": row[2],
                "event_type": row[3],
                "sequence_number": row[4],
                "evidence_refs": row[5],
            }
            for row in rows
        )

    async def read_evidence(
        self, *, workspace_id: str, evidence_id: str
    ) -> Mapping[str, Any] | None:
        rows = await asyncio.to_thread(
            self._fetchall,
            EVIDENCE_QUERY,
            (evidence_id, workspace_id),
            workspace_id,
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise EvidenceSourceError("evidence_record_not_unique")
        return self._normalize_evidence(rows[0])

    async def read_workspace_chain(
        self, *, workspace_id: str, limit: int
    ) -> Sequence[Mapping[str, Any]]:
        rows = await asyncio.to_thread(
            self._fetchall,
            CHAIN_QUERY,
            (workspace_id, max(1, int(limit))),
            workspace_id,
        )
        return tuple(self._normalize_evidence(row) for row in rows)

    def _fetchall(
        self, query: str, params: tuple[Any, ...], workspace_id: str
    ) -> list[Any]:
        connection = self._connect()
        try:
            with connection:
                with connection.cursor() as cursor:
                    try:
                        assert_read_only_transaction(cursor)
                        assert_workspace_bound_verification_login(cursor, workspace_id)
                    except WorkspaceDatabaseBoundaryError as exc:
                        raise EvidenceSourceError(str(exc)) from exc
                    cursor.execute(query, params)
                    return list(cursor.fetchall() or [])
        finally:
            connection.close()

    @staticmethod
    def _normalize_evidence(row: Any) -> Mapping[str, Any]:
        return {
            "evidence_id": row[0],
            "tenant_id": row[1],
            "workspace_id": row[2],
            "run_id": row[3],
            "scope_seq": row[4],
            "event_type": row[5],
            "payload_json": row[6],
            "payload_sha256": row[7],
            "previous_hash": row[8],
            "record_hash": row[9],
            "created_at": row[10],
        }


__all__ = [
    "ADAPTER_NAME",
    "ADAPTER_VERSION",
    "CHAIN_QUERY",
    "DEFAULT_MAX_CHAIN_RECORDS",
    "DEFAULT_MAX_EVIDENCE_REFS",
    "EVIDENCE_ID_PATTERN",
    "EVIDENCE_QUERY",
    "EVIDENCE_REF_PREFIX",
    "EvidenceLedgerReader",
    "EvidenceSourceError",
    "JOURNAL_QUERY",
    "KdoTestingEvidenceSource",
    "MissionJournalReader",
    "PostgresEvidenceReaders",
    "parse_evidence_ref",
]
