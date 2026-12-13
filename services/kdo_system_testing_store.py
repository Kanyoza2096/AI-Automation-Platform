"""Durable storage backends for the KDO System Testing Engine.

Two backends implement the same contract:

* :class:`LocalTestingStore` — SQLite. Useful for local development and tests.
  It is single-process and only durable when an explicit path is supplied.
* :class:`PostgresTestingStore` — shared PostgreSQL/Supabase tables from
  migration ``229_kdo_system_testing_durable_engine.sql``. This is the only
  backend that supports unattended workers, multi-instance deployment and
  certification across process restarts.

The module never discovers credentials beyond the documented environment
variables and never falls back from PostgreSQL to SQLite. A missing or
unreachable PostgreSQL deployment is reported as unavailable so readiness and
certification fail closed.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from services.kdo_system_testing_contracts import (
    GENESIS_HASH,
    MAX_EVIDENCE_BYTES,
    canonical_json,
    evidence_record_hash,
    now_iso,
    sha256_text,
    verify_evidence_rows,
)

POSTGRES_TABLES = (
    "kdo_system_testing_evidence",
    "kdo_system_testing_runs",
    "kdo_system_testing_worker_control",
    "kdo_system_testing_notifications",
    "kdo_system_testing_schedules",
)
TERMINAL_STATUSES = {"succeeded", "failed", "cancelled", "dead_letter"}
RUN_STATUSES = (
    "pending",
    "running",
    "retry_due",
    "succeeded",
    "failed",
    "cancelled",
    "dead_letter",
)
PROBE_CACHE_SECONDS = 5.0


class StoreUnavailable(RuntimeError):
    """The configured store cannot honour a durable operation."""


def _nonempty(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name}_required")
    return value.strip()


def _bounded_limit(limit: Any) -> int:
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 1000:
        raise ValueError("limit_out_of_range")
    return limit


def _normalize_run_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "run_id": row["run_id"],
        "tenant_id": row["tenant_id"],
        "workspace_id": row["workspace_id"],
        "mode": row["mode"],
        "status": row["status"],
        "idempotency_key": row["idempotency_key"],
        "request": _load_json(row["request_json"]),
        "result": _load_json(row["result_json"]) if row.get("result_json") else None,
        "attempts": int(row["attempts"]),
        "max_attempts": int(row["max_attempts"]),
        "lease_owner": row.get("lease_owner"),
        "lease_expires_at": row.get("lease_expires_at"),
        "next_attempt_at": float(row["next_attempt_at"]),
        "last_error": row.get("last_error"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "terminal_at": row.get("terminal_at"),
    }


def _engine_not_found(message: str) -> Exception:
    from services.kdo_system_testing_engine import SystemTestingNotFound

    return SystemTestingNotFound(message)


def _engine_conflict(message: str) -> Exception:
    from services.kdo_system_testing_engine import SystemTestingConflict

    return SystemTestingConflict(message)


def _load_json(value: Any) -> Any:
    import json

    if isinstance(value, (dict, list)):
        return value
    return json.loads(value)


def _normalize_schedule_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "schedule_id": row["schedule_id"],
        "tenant_id": row["tenant_id"],
        "workspace_id": row["workspace_id"],
        "suite": row["suite"],
        "mode": row["mode"],
        "test_ids": list(_load_json(row["test_ids"])),
        "interval_seconds": int(row["interval_seconds"]),
        "enabled": bool(row["enabled"]),
        "next_run_at": float(row["next_run_at"]),
        "last_run_at": (
            float(row["last_run_at"]) if row.get("last_run_at") is not None else None
        ),
        "last_run_id": row.get("last_run_id"),
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "claimed_for": (
            float(row["claimed_for"]) if row.get("claimed_for") is not None else None
        ),
    }


def _normalize_evidence_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "evidence_id": row["evidence_id"],
        "tenant_id": row["tenant_id"],
        "workspace_id": row["workspace_id"],
        "run_id": row["run_id"],
        "scope_seq": int(row["scope_seq"]),
        "event_type": row["event_type"],
        "payload": _load_json(row["payload_json"]),
        "payload_sha256": row["payload_sha256"],
        "previous_hash": row["previous_hash"],
        "record_hash": row["record_hash"],
        "created_at": row["created_at"],
    }


# ---------------------------------------------------------------------------
# PostgreSQL backend
# ---------------------------------------------------------------------------


class PostgresEvidenceLedger:
    """Append-only evidence chain on PostgreSQL.

    A transaction-scoped advisory lock serialises the per-workspace sequence so
    concurrent writers cannot fork the chain. Triggers installed by migration
    229 reject UPDATE and DELETE.
    """

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory
        self._lock = threading.RLock()

    def _conn(self) -> Any:
        return self._connection_factory()

    def append(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        run_id: str,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        evidence_id: str | None = None,
    ) -> dict[str, Any]:
        tenant_id = _nonempty(tenant_id, "tenant_id")
        workspace_id = _nonempty(workspace_id, "workspace_id")
        run_id = _nonempty(run_id, "run_id")
        event_type = _nonempty(event_type, "event_type")
        payload_json = canonical_json(dict(payload or {}))
        if len(payload_json.encode("utf-8")) > MAX_EVIDENCE_BYTES:
            raise ValueError("evidence_payload_too_large")
        payload_sha256 = sha256_text(payload_json)
        evidence_id = evidence_id or f"ev-{uuid.uuid4().hex}"
        created_at = now_iso()
        with self._lock:
            conn = self._conn()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                        (f"{tenant_id}:{workspace_id}",),
                    )
                    cur.execute(
                        """
                        SELECT scope_seq, record_hash
                        FROM kdo_system_testing_evidence
                        WHERE tenant_id = %s AND workspace_id = %s
                        ORDER BY scope_seq DESC LIMIT 1
                        """,
                        (tenant_id, workspace_id),
                    )
                    last = cur.fetchone()
                    scope_seq = (int(last["scope_seq"]) + 1) if last else 1
                    previous_hash = str(last["record_hash"]) if last else GENESIS_HASH
                    record_hash = evidence_record_hash(
                        tenant_id=tenant_id,
                        workspace_id=workspace_id,
                        run_id=run_id,
                        scope_seq=scope_seq,
                        event_type=event_type,
                        payload_sha256=payload_sha256,
                        previous_hash=previous_hash,
                        created_at=created_at,
                    )
                    cur.execute(
                        """
                        INSERT INTO kdo_system_testing_evidence
                        (evidence_id, tenant_id, workspace_id, run_id, scope_seq,
                         event_type, payload_json, payload_sha256, previous_hash,
                         record_hash, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            evidence_id,
                            tenant_id,
                            workspace_id,
                            run_id,
                            scope_seq,
                            event_type,
                            payload_json,
                            payload_sha256,
                            previous_hash,
                            record_hash,
                            created_at,
                        ),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {
            "evidence_id": evidence_id,
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "run_id": run_id,
            "scope_seq": scope_seq,
            "event_type": event_type,
            "payload": dict(payload or {}),
            "payload_sha256": payload_sha256,
            "previous_hash": previous_hash,
            "record_hash": record_hash,
            "created_at": created_at,
        }

    def get(self, evidence_id: str, *, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM kdo_system_testing_evidence
                    WHERE evidence_id = %s AND tenant_id = %s AND workspace_id = %s
                    """,
                    (_nonempty(evidence_id, "evidence_id"), tenant_id, workspace_id),
                )
                row = cur.fetchone()
        finally:
            conn.close()
        if row is None:
            raise _engine_not_found("evidence_not_found")
        return _normalize_evidence_row(row)

    def list(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        run_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit = _bounded_limit(limit)
        query = (
            "SELECT * FROM kdo_system_testing_evidence "
            "WHERE tenant_id = %s AND workspace_id = %s"
        )
        params: list[Any] = [tenant_id, workspace_id]
        if run_id:
            query += " AND run_id = %s"
            params.append(run_id)
        query += " ORDER BY scope_seq ASC LIMIT %s"
        params.append(limit)
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
                rows = cur.fetchall()
        finally:
            conn.close()
        return [_normalize_evidence_row(row) for row in rows]

    def head(self, *, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT scope_seq, record_hash, created_at
                    FROM kdo_system_testing_evidence
                    WHERE tenant_id = %s AND workspace_id = %s
                    ORDER BY scope_seq DESC LIMIT 1
                    """,
                    (tenant_id, workspace_id),
                )
                row = cur.fetchone()
        finally:
            conn.close()
        if row is None:
            return {"records": 0, "head": GENESIS_HASH, "last_recorded_at": None}
        return {
            "records": int(row["scope_seq"]),
            "head": str(row["record_hash"]),
            "last_recorded_at": str(row["created_at"]),
        }

    def verify_chain(self, *, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM kdo_system_testing_evidence
                    WHERE tenant_id = %s AND workspace_id = %s
                    ORDER BY scope_seq ASC
                    """,
                    (tenant_id, workspace_id),
                )
                rows = cur.fetchall()
        finally:
            conn.close()
        return verify_evidence_rows(rows)

    def attempt_mutation(self, evidence_id: str, *, tenant_id: str, workspace_id: str) -> bool:
        record = self.get(evidence_id, tenant_id=tenant_id, workspace_id=workspace_id)
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE kdo_system_testing_evidence SET created_at = created_at "
                    "WHERE evidence_id = %s",
                    (record["evidence_id"],),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            return True
        finally:
            conn.close()
        return False


class PostgresRunQueue:
    """Leased run queue on PostgreSQL using ``FOR UPDATE SKIP LOCKED``."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory
        self._lock = threading.RLock()

    def _conn(self) -> Any:
        return self._connection_factory()

    def enqueue(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        mode: str,
        test_ids: Iterable[str],
        idempotency_key: str,
        actor_id: str,
        max_attempts: int = 3,
        request_extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        tenant_id = _nonempty(tenant_id, "tenant_id")
        workspace_id = _nonempty(workspace_id, "workspace_id")
        actor_id = _nonempty(actor_id, "actor_id")
        idempotency_key = _nonempty(idempotency_key, "idempotency_key")
        selected = [str(item).strip() for item in test_ids if str(item).strip()]
        request = {"test_ids": selected, "mode": mode, "actor_id": actor_id}
        request.update(dict(request_extra or {}))
        run_id = f"kdorun-{uuid.uuid4().hex}"
        now = time.time()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO kdo_system_testing_runs
                    (run_id, tenant_id, workspace_id, mode, status, idempotency_key,
                     request_json, result_json, attempts, max_attempts, lease_owner,
                     lease_expires_at, next_attempt_at, last_error, created_at,
                     updated_at, terminal_at)
                    VALUES (%s, %s, %s, %s, 'pending', %s, %s, NULL, 0, %s, NULL,
                            NULL, %s, NULL, %s, %s, NULL)
                    ON CONFLICT (tenant_id, workspace_id, idempotency_key) DO NOTHING
                    RETURNING *
                    """,
                    (
                        run_id,
                        tenant_id,
                        workspace_id,
                        mode,
                        idempotency_key,
                        canonical_json(request),
                        max_attempts,
                        now,
                        now_iso(),
                        now_iso(),
                    ),
                )
                inserted = cur.fetchone()
                if inserted is None:
                    cur.execute(
                        """
                        SELECT * FROM kdo_system_testing_runs
                        WHERE tenant_id = %s AND workspace_id = %s
                          AND idempotency_key = %s
                        """,
                        (tenant_id, workspace_id, idempotency_key),
                    )
                    existing = cur.fetchone()
                    conn.commit()
                    if existing is None:
                        raise StoreUnavailable("idempotent_enqueue_lookup_failed")
                    payload = _normalize_run_row(existing)
                    payload["idempotent_replay"] = True
                    return payload
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        payload = _normalize_run_row(inserted)
        payload["idempotent_replay"] = False
        return payload

    def get(self, run_id: str, *, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM kdo_system_testing_runs
                    WHERE run_id = %s AND tenant_id = %s AND workspace_id = %s
                    """,
                    (_nonempty(run_id, "run_id"), tenant_id, workspace_id),
                )
                row = cur.fetchone()
        finally:
            conn.close()
        if row is None:
            raise _engine_not_found("run_not_found")
        return _normalize_run_row(row)

    def list(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit = _bounded_limit(limit)
        query = (
            "SELECT * FROM kdo_system_testing_runs "
            "WHERE tenant_id = %s AND workspace_id = %s"
        )
        params: list[Any] = [tenant_id, workspace_id]
        if status:
            query += " AND status = %s"
            params.append(status)
        query += " ORDER BY created_at DESC, run_id DESC LIMIT %s"
        params.append(limit)
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
                rows = cur.fetchall()
        finally:
            conn.close()
        return [_normalize_run_row(row) for row in rows]

    def claim(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        worker_id: str,
        lease_seconds: int = 60,
        run_id: str | None = None,
    ) -> dict[str, Any] | None:
        worker_id = _nonempty(worker_id, "worker_id")
        now = time.time()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                if run_id:
                    cur.execute(
                        """
                        WITH candidate AS (
                            SELECT run_id FROM kdo_system_testing_runs
                            WHERE run_id = %s AND tenant_id = %s AND workspace_id = %s
                              AND status IN ('pending', 'retry_due')
                              AND next_attempt_at <= %s
                            FOR UPDATE SKIP LOCKED
                            LIMIT 1
                        )
                        UPDATE kdo_system_testing_runs r
                        SET status = 'running', lease_owner = %s,
                            lease_expires_at = %s, attempts = attempts + 1,
                            updated_at = %s
                        FROM candidate c
                        WHERE r.run_id = c.run_id
                        RETURNING r.*
                        """,
                        (run_id, tenant_id, workspace_id, now, worker_id, now + lease_seconds, now_iso()),
                    )
                else:
                    cur.execute(
                        """
                        WITH candidate AS (
                            SELECT run_id FROM kdo_system_testing_runs
                            WHERE tenant_id = %s AND workspace_id = %s
                              AND status IN ('pending', 'retry_due')
                              AND next_attempt_at <= %s
                            ORDER BY next_attempt_at ASC, created_at ASC
                            FOR UPDATE SKIP LOCKED
                            LIMIT 1
                        )
                        UPDATE kdo_system_testing_runs r
                        SET status = 'running', lease_owner = %s,
                            lease_expires_at = %s, attempts = attempts + 1,
                            updated_at = %s
                        FROM candidate c
                        WHERE r.run_id = c.run_id
                        RETURNING r.*
                        """,
                        (tenant_id, workspace_id, now, worker_id, now + lease_seconds, now_iso()),
                    )
                row = cur.fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return _normalize_run_row(row) if row else None

    def heartbeat(
        self,
        run_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        worker_id: str,
        lease_seconds: int = 60,
    ) -> dict[str, Any]:
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE kdo_system_testing_runs
                    SET lease_expires_at = %s, updated_at = %s
                    WHERE run_id = %s AND tenant_id = %s AND workspace_id = %s
                      AND status = 'running' AND lease_owner = %s
                    """,
                    (
                        time.time() + lease_seconds,
                        now_iso(),
                        run_id,
                        tenant_id,
                        workspace_id,
                        worker_id,
                    ),
                )
                changed = cur.rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if changed != 1:
            raise _engine_conflict("run_lease_not_owned")
        return self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)

    def complete(
        self,
        run_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        worker_id: str,
        result: Mapping[str, Any],
    ) -> dict[str, Any]:
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE kdo_system_testing_runs
                    SET status = 'succeeded', result_json = %s, lease_owner = NULL,
                        lease_expires_at = NULL, last_error = NULL, updated_at = %s,
                        terminal_at = %s
                    WHERE run_id = %s AND tenant_id = %s AND workspace_id = %s
                      AND status = 'running' AND lease_owner = %s
                    """,
                    (
                        canonical_json(dict(result)),
                        now_iso(),
                        now_iso(),
                        run_id,
                        tenant_id,
                        workspace_id,
                        worker_id,
                    ),
                )
                changed = cur.rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if changed != 1:
            raise _engine_conflict("run_not_completable")
        return self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)

    def fail(
        self,
        run_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        worker_id: str,
        error: str,
        retryable: bool = True,
        retry_delay_seconds: int | None = None,
        dead_letter: bool = False,
    ) -> dict[str, Any]:
        row = self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)
        if row["status"] in TERMINAL_STATUSES:
            raise _engine_conflict("run_already_terminal")
        if row["status"] != "running" or row["lease_owner"] != worker_id:
            raise _engine_conflict("run_lease_not_owned")
        attempts = int(row["attempts"])
        can_retry = bool(retryable) and attempts < int(row["max_attempts"]) and not dead_letter
        if can_retry:
            delay = (
                min(2 ** max(attempts, 1), 60)
                if retry_delay_seconds is None
                else max(0, int(retry_delay_seconds))
            )
            status = "retry_due"
            terminal_at = None
            next_attempt = time.time() + delay
        else:
            status = "dead_letter" if dead_letter else "failed"
            terminal_at = now_iso()
            next_attempt = time.time()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE kdo_system_testing_runs
                    SET status = %s, lease_owner = NULL, lease_expires_at = NULL,
                        next_attempt_at = %s, last_error = %s, updated_at = %s,
                        terminal_at = %s
                    WHERE run_id = %s AND tenant_id = %s AND workspace_id = %s
                    """,
                    (
                        status,
                        next_attempt,
                        str(error)[:1000],
                        now_iso(),
                        terminal_at,
                        run_id,
                        tenant_id,
                        workspace_id,
                    ),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)

    def cancel(self, run_id: str, *, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        row = self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)
        if row["status"] in TERMINAL_STATUSES:
            raise _engine_conflict("run_already_terminal")
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE kdo_system_testing_runs
                    SET status = 'cancelled', lease_owner = NULL,
                        lease_expires_at = NULL, updated_at = %s, terminal_at = %s
                    WHERE run_id = %s AND tenant_id = %s AND workspace_id = %s
                    """,
                    (now_iso(), now_iso(), run_id, tenant_id, workspace_id),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)

    def recover_expired(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        cutoff = time.time() if now is None else now
        conn = self._conn()
        recovered_ids: list[str] = []
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT run_id, attempts, max_attempts
                    FROM kdo_system_testing_runs
                    WHERE tenant_id = %s AND workspace_id = %s AND status = 'running'
                      AND lease_expires_at IS NOT NULL AND lease_expires_at < %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (tenant_id, workspace_id, cutoff),
                )
                rows = cur.fetchall()
                for row in rows:
                    exhausted = int(row["attempts"]) >= int(row["max_attempts"])
                    status = "failed" if exhausted else "retry_due"
                    cur.execute(
                        """
                        UPDATE kdo_system_testing_runs
                        SET status = %s, lease_owner = NULL, lease_expires_at = NULL,
                            next_attempt_at = %s, last_error = 'lease_expired',
                            updated_at = %s,
                            terminal_at = CASE WHEN %s THEN %s ELSE terminal_at END
                        WHERE run_id = %s
                        """,
                        (
                            status,
                            cutoff,
                            now_iso(),
                            exhausted,
                            now_iso(),
                            row["run_id"],
                        ),
                    )
                    recovered_ids.append(row["run_id"])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return [
            self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)
            for run_id in recovered_ids
        ]

    def counts(self, *, tenant_id: str, workspace_id: str) -> dict[str, int]:
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT status, COUNT(*) AS total
                    FROM kdo_system_testing_runs
                    WHERE tenant_id = %s AND workspace_id = %s
                    GROUP BY status
                    """,
                    (tenant_id, workspace_id),
                )
                rows = cur.fetchall()
        finally:
            conn.close()
        result = {status: 0 for status in RUN_STATUSES}
        for row in rows:
            result[str(row["status"])] = int(row["total"])
        return result


class PostgresTestingStore:
    adapter = "postgres"
    shared_across_processes = True
    multi_instance_safe = True

    def __init__(self, database_url: str, *, connection_factory: Callable[[], Any] | None = None) -> None:
        if not database_url and connection_factory is None:
            raise StoreUnavailable("postgres_dsn_required")
        if connection_factory is None:
            import psycopg
            from psycopg.rows import dict_row

            dsn = database_url

            def connection_factory() -> Any:  # type: ignore[misc]
                return psycopg.connect(dsn, row_factory=dict_row)

        self._connection_factory = connection_factory
        self.evidence = PostgresEvidenceLedger(connection_factory)
        self.queue = PostgresRunQueue(connection_factory)
        self._probe_lock = threading.Lock()
        self._probe_cache: tuple[float, dict[str, Any]] | None = None

    def probe(self) -> dict[str, Any]:
        with self._probe_lock:
            if self._probe_cache and time.time() - self._probe_cache[0] < PROBE_CACHE_SECONDS:
                return dict(self._probe_cache[1])
        result: dict[str, Any] = {
            "reachable": False,
            "migrations_applied": False,
            "missing_tables": list(POSTGRES_TABLES),
            "missing_schema": [],
            "missing_triggers": [],
            "missing_indexes": [],
            "rls_disabled": [],
            "error": None,
        }
        required_columns = {
            "kdo_system_testing_evidence": {
                "evidence_id", "tenant_id", "workspace_id", "run_id", "scope_seq",
                "event_type", "payload_json", "payload_sha256", "previous_hash",
                "record_hash", "created_at",
            },
            "kdo_system_testing_runs": {
                "run_id", "tenant_id", "workspace_id", "mode", "status",
                "idempotency_key", "request_json", "result_json", "attempts",
                "max_attempts", "lease_owner", "lease_expires_at",
                "next_attempt_at", "created_at", "updated_at",
            },
            "kdo_system_testing_worker_control": {
                "tenant_id", "workspace_id", "paused", "paused_by", "paused_at",
                "reason", "updated_at",
            },
            "kdo_system_testing_notifications": {
                "notification_id", "tenant_id", "workspace_id", "run_id",
                "event_type", "severity", "message", "payload_json", "created_at",
            },
            "kdo_system_testing_schedules": {
                "schedule_id", "tenant_id", "workspace_id", "suite", "mode",
                "test_ids", "interval_seconds", "enabled", "next_run_at",
                "last_run_at", "last_run_id", "created_by", "created_at", "updated_at",
            },
        }
        required_triggers = {
            "trg_kdo_st_evidence_no_update",
            "trg_kdo_st_evidence_no_delete",
        }
        required_indexes = {
            "idx_kdo_st_evidence_scope",
            "idx_kdo_st_evidence_run",
            "idx_kdo_st_runs_claim",
            "idx_kdo_st_runs_lease",
            "idx_kdo_st_notifications_scope",
            "idx_kdo_st_schedules_due",
        }
        conn = None
        try:
            conn = self._connection_factory()
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS ok")
                cur.fetchone()
                present = []
                for table in POSTGRES_TABLES:
                    cur.execute("SELECT to_regclass(%s) AS name", (f"public.{table}",))
                    row = cur.fetchone()
                    if row and row.get("name"):
                        present.append(table)
                result["reachable"] = True
                result["missing_tables"] = [t for t in POSTGRES_TABLES if t not in present]
                cur.execute(
                    """SELECT table_name, column_name FROM information_schema.columns
                       WHERE table_schema = 'public' AND table_name = ANY(%s)""",
                    (list(POSTGRES_TABLES),),
                )
                columns: dict[str, set[str]] = {table: set() for table in POSTGRES_TABLES}
                for row in cur.fetchall():
                    columns.setdefault(row["table_name"], set()).add(row["column_name"])
                for table, required in required_columns.items():
                    for column in sorted(required - columns.get(table, set())):
                        result["missing_schema"].append(f"{table}.{column}")
                cur.execute(
                    "SELECT tgname FROM pg_trigger WHERE tgname = ANY(%s)",
                    (sorted(required_triggers),),
                )
                triggers = {row["tgname"] for row in cur.fetchall()}
                result["missing_triggers"] = sorted(required_triggers - triggers)
                cur.execute(
                    """SELECT indexname FROM pg_indexes
                       WHERE schemaname = 'public' AND indexname = ANY(%s)""",
                    (sorted(required_indexes),),
                )
                indexes = {row["indexname"] for row in cur.fetchall()}
                result["missing_indexes"] = sorted(required_indexes - indexes)
                cur.execute(
                    """SELECT relname FROM pg_class
                       WHERE relname = ANY(%s) AND relrowsecurity = TRUE""",
                    (list(POSTGRES_TABLES),),
                )
                rls = {row["relname"] for row in cur.fetchall()}
                result["rls_disabled"] = [table for table in POSTGRES_TABLES if table not in rls]
                result["migrations_applied"] = not any(
                    (
                        result["missing_tables"],
                        result["missing_schema"],
                        result["missing_triggers"],
                        result["missing_indexes"],
                        result["rls_disabled"],
                    )
                )
        except Exception as exc:  # pragma: no cover - driver specific
            result["error"] = type(exc).__name__
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        with self._probe_lock:
            self._probe_cache = (time.time(), dict(result))
        return result

    def worker_state(self, *, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT paused, paused_by, paused_at, reason, updated_at
                    FROM kdo_system_testing_worker_control
                    WHERE tenant_id = %s AND workspace_id = %s
                    """,
                    (tenant_id, workspace_id),
                )
                row = cur.fetchone()
        finally:
            conn.close()
        if row is None:
            return {
                "paused": False,
                "paused_by": None,
                "paused_at": None,
                "reason": None,
                "updated_at": None,
            }
        return dict(row)

    def set_worker_paused(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        paused: bool,
        actor_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO kdo_system_testing_worker_control
                    (tenant_id, workspace_id, paused, paused_by, paused_at, reason, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, workspace_id) DO UPDATE
                    SET paused = EXCLUDED.paused,
                        paused_by = EXCLUDED.paused_by,
                        paused_at = EXCLUDED.paused_at,
                        reason = EXCLUDED.reason,
                        updated_at = EXCLUDED.updated_at
                    RETURNING paused, paused_by, paused_at, reason, updated_at
                    """,
                    (
                        tenant_id,
                        workspace_id,
                        bool(paused),
                        actor_id,
                        now_iso() if paused else None,
                        (reason or "")[:500] or None,
                        now_iso(),
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return dict(row)

    def upsert_schedule(
        self,
        *,
        schedule_id: str,
        tenant_id: str,
        workspace_id: str,
        suite: str,
        mode: str,
        test_ids: list[str],
        interval_seconds: int,
        enabled: bool,
        next_run_at: float,
        created_by: str,
    ) -> dict[str, Any]:
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO kdo_system_testing_schedules
                    (schedule_id, tenant_id, workspace_id, suite, mode, test_ids,
                     interval_seconds, enabled, next_run_at, created_by,
                     created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (schedule_id) DO UPDATE
                    SET suite = EXCLUDED.suite,
                        mode = EXCLUDED.mode,
                        test_ids = EXCLUDED.test_ids,
                        interval_seconds = EXCLUDED.interval_seconds,
                        enabled = EXCLUDED.enabled,
                        next_run_at = EXCLUDED.next_run_at,
                        updated_at = EXCLUDED.updated_at
                    WHERE kdo_system_testing_schedules.tenant_id = EXCLUDED.tenant_id
                      AND kdo_system_testing_schedules.workspace_id = EXCLUDED.workspace_id
                    RETURNING *
                    """,
                    (
                        schedule_id,
                        tenant_id,
                        workspace_id,
                        suite,
                        mode,
                        json.dumps(test_ids),
                        interval_seconds,
                        bool(enabled),
                        next_run_at,
                        created_by,
                        now_iso(),
                        now_iso(),
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if row is None:
            raise StoreUnavailable("schedule_scope_mismatch")
        return _normalize_schedule_row(row)

    def get_schedule(
        self, schedule_id: str, *, tenant_id: str, workspace_id: str
    ) -> dict[str, Any]:
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM kdo_system_testing_schedules
                    WHERE schedule_id = %s AND tenant_id = %s AND workspace_id = %s
                    """,
                    (schedule_id, tenant_id, workspace_id),
                )
                row = cur.fetchone()
        finally:
            conn.close()
        if row is None:
            raise StoreUnavailable("schedule_not_found")
        return _normalize_schedule_row(row)

    def list_schedules(self, *, tenant_id: str, workspace_id: str) -> list[dict[str, Any]]:
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM kdo_system_testing_schedules
                    WHERE tenant_id = %s AND workspace_id = %s
                    ORDER BY created_at ASC
                    """,
                    (tenant_id, workspace_id),
                )
                rows = cur.fetchall()
        finally:
            conn.close()
        return [_normalize_schedule_row(row) for row in rows]

    def set_schedule_enabled(
        self,
        schedule_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        enabled: bool,
    ) -> dict[str, Any]:
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE kdo_system_testing_schedules
                    SET enabled = %s, updated_at = %s
                    WHERE schedule_id = %s AND tenant_id = %s AND workspace_id = %s
                    RETURNING *
                    """,
                    (bool(enabled), now_iso(), schedule_id, tenant_id, workspace_id),
                )
                row = cur.fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if row is None:
            raise StoreUnavailable("schedule_not_found")
        return _normalize_schedule_row(row)

    def delete_schedule(
        self, schedule_id: str, *, tenant_id: str, workspace_id: str
    ) -> bool:
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM kdo_system_testing_schedules
                    WHERE schedule_id = %s AND tenant_id = %s AND workspace_id = %s
                    """,
                    (schedule_id, tenant_id, workspace_id),
                )
                deleted = cur.rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return bool(deleted)

    def claim_due_schedules(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        now: float | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        cutoff = time.time() if now is None else now
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    WITH candidate AS (
                        SELECT schedule_id, next_run_at FROM kdo_system_testing_schedules
                        WHERE tenant_id = %s AND workspace_id = %s AND enabled = TRUE
                          AND next_run_at <= %s
                        ORDER BY next_run_at ASC
                        FOR UPDATE SKIP LOCKED
                        LIMIT %s
                    )
                    UPDATE kdo_system_testing_schedules s
                    SET next_run_at = %s + s.interval_seconds,
                        last_run_at = %s,
                        updated_at = %s
                    FROM candidate c
                    WHERE s.schedule_id = c.schedule_id
                    RETURNING s.*, c.next_run_at AS claimed_for
                    """,
                    (
                        tenant_id,
                        workspace_id,
                        cutoff,
                        max(1, min(int(limit), 100)),
                        cutoff,
                        cutoff,
                        now_iso(),
                    ),
                )
                rows = cur.fetchall()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return [_normalize_schedule_row(row) for row in rows]

    def mark_schedule_dispatched(
        self,
        schedule_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        run_id: str,
    ) -> dict[str, Any]:
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE kdo_system_testing_schedules
                    SET last_run_id = %s, updated_at = %s
                    WHERE schedule_id = %s AND tenant_id = %s AND workspace_id = %s
                    RETURNING *
                    """,
                    (run_id, now_iso(), schedule_id, tenant_id, workspace_id),
                )
                row = cur.fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if row is None:
            raise StoreUnavailable("schedule_not_found")
        return _normalize_schedule_row(row)

    def defer_schedule(
        self,
        schedule_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        next_run_at: float,
    ) -> dict[str, Any]:
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE kdo_system_testing_schedules
                    SET next_run_at = %s, updated_at = %s
                    WHERE schedule_id = %s AND tenant_id = %s AND workspace_id = %s
                    RETURNING *
                    """,
                    (next_run_at, now_iso(), schedule_id, tenant_id, workspace_id),
                )
                row = cur.fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if row is None:
            raise StoreUnavailable("schedule_not_found")
        return _normalize_schedule_row(row)

    def append_notification(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        run_id: str | None,
        event_type: str,
        severity: str,
        message: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        notification_id = f"ntf-{uuid.uuid4().hex}"
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO kdo_system_testing_notifications
                    (notification_id, tenant_id, workspace_id, run_id, event_type,
                     severity, message, payload_json, created_at, delivered_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL)
                    """,
                    (
                        notification_id,
                        tenant_id,
                        workspace_id,
                        run_id,
                        event_type,
                        severity,
                        message[:1000],
                        canonical_json(dict(payload or {})),
                        now_iso(),
                    ),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return {"notification_id": notification_id, "event_type": event_type, "severity": severity}

    def list_notifications(
        self, *, tenant_id: str, workspace_id: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        limit = _bounded_limit(limit)
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM kdo_system_testing_notifications
                    WHERE tenant_id = %s AND workspace_id = %s
                    ORDER BY created_at DESC LIMIT %s
                    """,
                    (tenant_id, workspace_id, limit),
                )
                rows = cur.fetchall()
        finally:
            conn.close()
        return [dict(row) for row in rows]

    def active_scopes(self, limit: int = 100) -> list[dict[str, str]]:
        conn = self._connection_factory()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT tenant_id, workspace_id
                    FROM kdo_system_testing_runs
                    WHERE status IN ('pending', 'retry_due', 'running')
                    ORDER BY tenant_id, workspace_id
                    LIMIT %s
                    """,
                    (max(1, int(limit)),),
                )
                rows = cur.fetchall()
        finally:
            conn.close()
        return [
            {"tenant_id": row["tenant_id"], "workspace_id": row["workspace_id"]}
            for row in rows
        ]

    def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# SQLite local backend
# ---------------------------------------------------------------------------


class LocalTestingStore:
    """SQLite backend. Durable only with an explicit path and a single process."""

    adapter = "sqlite_local"
    shared_across_processes = False

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        durable: bool,
        db_path: str,
        db_path_explicit: bool,
    ) -> None:
        from services.kdo_system_testing_engine import DurableRunQueue, ImmutableEvidenceLedger

        self._conn = connection
        self._lock = threading.RLock()
        self.durable = bool(durable)
        self.db_path = db_path
        self.db_path_explicit = bool(db_path_explicit)
        self.multi_instance_safe = self.durable and not self.shared_across_processes
        self.evidence = ImmutableEvidenceLedger(connection)
        self.queue = DurableRunQueue(connection)
        self._ensure_control_schema()

    def _ensure_control_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kdo_system_testing_worker_control (
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    paused INTEGER NOT NULL DEFAULT 0,
                    paused_by TEXT,
                    paused_at TEXT,
                    reason TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, workspace_id)
                );
                CREATE TABLE IF NOT EXISTS kdo_system_testing_notifications (
                    notification_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    run_id TEXT,
                    event_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    message TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    delivered_at TEXT
                );
                CREATE TABLE IF NOT EXISTS kdo_system_testing_schedules (
                    schedule_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    suite TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    test_ids TEXT NOT NULL DEFAULT '[]',
                    interval_seconds INTEGER NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    next_run_at REAL NOT NULL,
                    last_run_at REAL,
                    last_run_id TEXT,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_kdo_st_schedules_due
                    ON kdo_system_testing_schedules
                    (tenant_id, workspace_id, enabled, next_run_at);
                """
            )

    def probe(self) -> dict[str, Any]:
        required = (
            "kdo_system_testing_evidence",
            "kdo_system_testing_runs",
            "kdo_system_testing_worker_control",
            "kdo_system_testing_notifications",
            "kdo_system_testing_schedules",
        )
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            present = {str(row["name"]) for row in rows}
        except sqlite3.Error as exc:
            return {
                "reachable": False,
                "migrations_applied": False,
                "missing_tables": list(required),
                "error": type(exc).__name__,
            }
        missing = [name for name in required if name not in present]
        return {
            "reachable": True,
            "migrations_applied": not missing,
            "missing_tables": missing,
            "error": None,
        }

    def worker_state(self, *, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT paused, paused_by, paused_at, reason, updated_at
                FROM kdo_system_testing_worker_control
                WHERE tenant_id = ? AND workspace_id = ?
                """,
                (tenant_id, workspace_id),
            ).fetchone()
        if row is None:
            return {
                "paused": False,
                "paused_by": None,
                "paused_at": None,
                "reason": None,
                "updated_at": None,
            }
        return {
            "paused": bool(row["paused"]),
            "paused_by": row["paused_by"],
            "paused_at": row["paused_at"],
            "reason": row["reason"],
            "updated_at": row["updated_at"],
        }

    def set_worker_paused(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        paused: bool,
        actor_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kdo_system_testing_worker_control
                (tenant_id, workspace_id, paused, paused_by, paused_at, reason, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, workspace_id) DO UPDATE SET
                    paused = excluded.paused,
                    paused_by = excluded.paused_by,
                    paused_at = excluded.paused_at,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (
                    tenant_id,
                    workspace_id,
                    1 if paused else 0,
                    actor_id,
                    now_iso() if paused else None,
                    (reason or "")[:500] or None,
                    now_iso(),
                ),
            )
        return self.worker_state(tenant_id=tenant_id, workspace_id=workspace_id)

    @staticmethod
    def _schedule_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return _normalize_schedule_row(dict(row))

    def upsert_schedule(
        self,
        *,
        schedule_id: str,
        tenant_id: str,
        workspace_id: str,
        suite: str,
        mode: str,
        test_ids: list[str],
        interval_seconds: int,
        enabled: bool,
        next_run_at: float,
        created_by: str,
    ) -> dict[str, Any]:
        with self._lock:
            existing = self._conn.execute(
                """
                SELECT tenant_id, workspace_id FROM kdo_system_testing_schedules
                WHERE schedule_id = ?
                """,
                (schedule_id,),
            ).fetchone()
            if existing is not None and (
                existing["tenant_id"] != tenant_id
                or existing["workspace_id"] != workspace_id
            ):
                raise StoreUnavailable("schedule_scope_mismatch")
            self._conn.execute(
                """
                INSERT INTO kdo_system_testing_schedules
                (schedule_id, tenant_id, workspace_id, suite, mode, test_ids,
                 interval_seconds, enabled, next_run_at, created_by,
                 created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(schedule_id) DO UPDATE SET
                    suite = excluded.suite,
                    mode = excluded.mode,
                    test_ids = excluded.test_ids,
                    interval_seconds = excluded.interval_seconds,
                    enabled = excluded.enabled,
                    next_run_at = excluded.next_run_at,
                    updated_at = excluded.updated_at
                """,
                (
                    schedule_id,
                    tenant_id,
                    workspace_id,
                    suite,
                    mode,
                    json.dumps(test_ids),
                    interval_seconds,
                    1 if enabled else 0,
                    next_run_at,
                    created_by,
                    now_iso(),
                    now_iso(),
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM kdo_system_testing_schedules WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
        return self._schedule_row(row) or {}

    def get_schedule(
        self, schedule_id: str, *, tenant_id: str, workspace_id: str
    ) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM kdo_system_testing_schedules
                WHERE schedule_id = ? AND tenant_id = ? AND workspace_id = ?
                """,
                (schedule_id, tenant_id, workspace_id),
            ).fetchone()
        if row is None:
            raise StoreUnavailable("schedule_not_found")
        return self._schedule_row(row) or {}

    def list_schedules(self, *, tenant_id: str, workspace_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM kdo_system_testing_schedules
                WHERE tenant_id = ? AND workspace_id = ?
                ORDER BY created_at ASC
                """,
                (tenant_id, workspace_id),
            ).fetchall()
        return [self._schedule_row(row) or {} for row in rows]

    def set_schedule_enabled(
        self,
        schedule_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        enabled: bool,
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                """
                UPDATE kdo_system_testing_schedules
                SET enabled = ?, updated_at = ?
                WHERE schedule_id = ? AND tenant_id = ? AND workspace_id = ?
                """,
                (1 if enabled else 0, now_iso(), schedule_id, tenant_id, workspace_id),
            )
        return self.get_schedule(
            schedule_id, tenant_id=tenant_id, workspace_id=workspace_id
        )

    def delete_schedule(
        self, schedule_id: str, *, tenant_id: str, workspace_id: str
    ) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                """
                DELETE FROM kdo_system_testing_schedules
                WHERE schedule_id = ? AND tenant_id = ? AND workspace_id = ?
                """,
                (schedule_id, tenant_id, workspace_id),
            )
        return bool(cursor.rowcount)

    def claim_due_schedules(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        now: float | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        cutoff = time.time() if now is None else now
        claimed: list[dict[str, Any]] = []
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM kdo_system_testing_schedules
                WHERE tenant_id = ? AND workspace_id = ? AND enabled = 1
                  AND next_run_at <= ?
                ORDER BY next_run_at ASC
                LIMIT ?
                """,
                (tenant_id, workspace_id, cutoff, max(1, min(int(limit), 100))),
            ).fetchall()
            for row in rows:
                self._conn.execute(
                    """
                    UPDATE kdo_system_testing_schedules
                    SET next_run_at = ?, last_run_at = ?, updated_at = ?
                    WHERE schedule_id = ?
                    """,
                    (
                        cutoff + int(row["interval_seconds"]),
                        cutoff,
                        now_iso(),
                        row["schedule_id"],
                    ),
                )
                updated = self._conn.execute(
                    "SELECT * FROM kdo_system_testing_schedules WHERE schedule_id = ?",
                    (row["schedule_id"],),
                ).fetchone()
                entry = self._schedule_row(updated) or {}
                entry["claimed_for"] = row["next_run_at"]
                claimed.append(entry)
        return claimed

    def mark_schedule_dispatched(
        self,
        schedule_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        run_id: str,
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                """
                UPDATE kdo_system_testing_schedules
                SET last_run_id = ?, updated_at = ?
                WHERE schedule_id = ? AND tenant_id = ? AND workspace_id = ?
                """,
                (run_id, now_iso(), schedule_id, tenant_id, workspace_id),
            )
        return self.get_schedule(
            schedule_id, tenant_id=tenant_id, workspace_id=workspace_id
        )

    def defer_schedule(
        self,
        schedule_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        next_run_at: float,
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                """
                UPDATE kdo_system_testing_schedules
                SET next_run_at = ?, updated_at = ?
                WHERE schedule_id = ? AND tenant_id = ? AND workspace_id = ?
                """,
                (next_run_at, now_iso(), schedule_id, tenant_id, workspace_id),
            )
        return self.get_schedule(
            schedule_id, tenant_id=tenant_id, workspace_id=workspace_id
        )

    def append_notification(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        run_id: str | None,
        event_type: str,
        severity: str,
        message: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        notification_id = f"ntf-{uuid.uuid4().hex}"
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kdo_system_testing_notifications
                (notification_id, tenant_id, workspace_id, run_id, event_type,
                 severity, message, payload_json, created_at, delivered_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    notification_id,
                    tenant_id,
                    workspace_id,
                    run_id,
                    event_type,
                    severity,
                    message[:1000],
                    canonical_json(dict(payload or {})),
                    now_iso(),
                ),
            )
        return {"notification_id": notification_id, "event_type": event_type, "severity": severity}

    def list_notifications(
        self, *, tenant_id: str, workspace_id: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        limit = _bounded_limit(limit)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM kdo_system_testing_notifications
                WHERE tenant_id = ? AND workspace_id = ?
                ORDER BY created_at DESC LIMIT ?
                """,
                (tenant_id, workspace_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def active_scopes(self, limit: int = 100) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT tenant_id, workspace_id
                FROM kdo_system_testing_runs
                WHERE status IN ('pending', 'retry_due', 'running')
                ORDER BY tenant_id, workspace_id LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [
            {"tenant_id": row["tenant_id"], "workspace_id": row["workspace_id"]}
            for row in rows
        ]

    def close(self) -> None:
        return None


def create_store_from_environment(
    *,
    db_path: str | None = None,
    db_path_explicit: bool | None = None,
    environment: str | None = None,
) -> tuple[Any | None, dict[str, Any]]:
    """Build the configured store without silently downgrading.

    Returns ``(store, decision)``. ``store`` is ``None`` when no durable
    backend is configured; the engine then runs read-only diagnostics with
    queued execution and certification disabled.

    Configuration:

    * ``KDO_SYSTEM_TESTING_STORAGE_BACKEND=postgres`` selects PostgreSQL. The
      DSN is ``KDO_SYSTEM_TESTING_DATABASE_URL``, falling back to
      ``KDO_ST_DSN``/``DATABASE_URL``/``SUPABASE_DB_URL`` only because the
      backend was chosen explicitly.
    * ``KDO_SYSTEM_TESTING_DB_PATH`` selects a local SQLite file. It is durable
      only on a single long-lived process and requires
      ``KDO_SYSTEM_TESTING_STORAGE_DURABLE=true``.
    * With neither, the engine uses an ephemeral temporary SQLite file and
      fails closed for queue execution and certification.
    """
    backend = os.getenv("KDO_SYSTEM_TESTING_STORAGE_BACKEND", "").strip().lower()
    decision: dict[str, Any] = {
        "backend_requested": backend or "auto",
        "adapter": None,
        "durable": False,
        "reason": None,
    }
    if backend in {"postgres", "postgresql", "supabase"}:
        dsn = (
            os.getenv("KDO_SYSTEM_TESTING_DATABASE_URL", "").strip()
            or os.getenv("KDO_ST_DSN", "").strip()
            or os.getenv("DATABASE_URL", "").strip()
            or os.getenv("SUPABASE_DB_URL", "").strip()
        )
        if not dsn:
            decision["reason"] = "postgres_dsn_missing"
            return None, decision
        try:
            store = PostgresTestingStore(dsn)
        except StoreUnavailable as exc:
            decision["reason"] = str(exc)
            return None, decision
        decision.update(adapter="postgres", durable=True, reason="postgres_configured")
        return store, decision
    if backend and backend != "sqlite":
        decision["reason"] = "unsupported_storage_backend"
        return None, decision

    import sqlite3

    explicit = bool(db_path) if db_path_explicit is None else bool(db_path_explicit)
    durable = bool(explicit and _env_flag("KDO_SYSTEM_TESTING_STORAGE_DURABLE"))
    if not db_path:
        import tempfile

        root = Path(tempfile.gettempdir()) / "kdo-system-testing"
        root.mkdir(parents=True, exist_ok=True)
        db_path = str(root / "engine.db")
    connection = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    if str(db_path) != ":memory:":
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
    store = LocalTestingStore(
        connection,
        durable=durable,
        db_path=str(db_path),
        db_path_explicit=explicit,
    )
    decision.update(
        adapter="sqlite_local",
        durable=durable,
        reason="sqlite_durable_single_instance" if durable else "ephemeral_local_storage",
    )
    return store, decision


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}
