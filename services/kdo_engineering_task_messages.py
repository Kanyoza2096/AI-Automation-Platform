"""Durable, workspace-scoped follow-up messages for KDO engineering tasks.

A follow-up is an operator-authored note attached to an existing task. It never
approves a plan, starts a build, writes or pushes code, merges, deploys, or grants
privileges. Delivering the note to a task agent/planner is delegated to an
explicitly injected consumer; without one the message is durably recorded and
truthfully reported as awaiting a consumer.

SQLite is for local development and deterministic tests. The PostgreSQL adapter
is the production contract and depends on migration-managed schema. This module
never invokes agents, tools, providers, Git, or code execution.
"""
from __future__ import annotations

import hashlib
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from services.kdo_engineering_task_repository import (
    EngineeringTaskConflict,
    EngineeringTaskNotFound,
    EngineeringTaskScopeError,
)

FOLLOW_UP_MAX_LENGTH = 4000
FOLLOW_UP_MAX_IDEMPOTENCY_KEY_LENGTH = 200
FOLLOW_UP_MAX_MESSAGES_PER_TASK = 200

_SQLITE_TABLE = "kdo_engineering_task_messages"

DELIVERY_PENDING_CONSUMER = "pending_consumer"
DELIVERY_DISPATCHED = "dispatched"
DELIVERY_DISPATCH_FAILED = "dispatch_failed"
DELIVERY_STATES = frozenset({
    DELIVERY_PENDING_CONSUMER,
    DELIVERY_DISPATCHED,
    DELIVERY_DISPATCH_FAILED,
})

RECORD_FIELDS = (
    "message_id", "tenant_id", "workspace_id", "task_id", "idempotency_key",
    "actor_id", "body", "body_digest", "delivery_state", "delivery_consumer",
    "correlation_id", "dispatch_attempts", "last_dispatch_error",
    "event_sequence_no", "created_at", "updated_at",
)


class EngineeringFollowUpRejected(RuntimeError):
    """Typed refusal: task state or resource budget cannot accept a follow-up."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class EngineeringFollowUpInvalid(ValueError):
    """Caller supplied an invalid follow-up message or idempotency key."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def message_digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def normalize_follow_up(*, message: Any, idempotency_key: Any = None) -> tuple[str, str]:
    """Validate a follow-up and return ``(body, idempotency_key)``.

    An absent or blank idempotency key is replaced with a server-generated one;
    callers that need replay protection must supply a stable key.
    """
    if not isinstance(message, str):
        raise EngineeringFollowUpInvalid("message_must_be_a_string")
    if "\x00" in message:
        raise EngineeringFollowUpInvalid("message_must_not_contain_nul")
    body = message.strip()
    if not body:
        raise EngineeringFollowUpInvalid("message_required")
    if len(body) > FOLLOW_UP_MAX_LENGTH:
        raise EngineeringFollowUpInvalid("message_exceeds_max_length")
    if idempotency_key is None:
        return body, uuid.uuid4().hex
    if not isinstance(idempotency_key, str):
        raise EngineeringFollowUpInvalid("idempotency_key_must_be_a_string")
    key = idempotency_key.strip()
    if not key:
        return body, uuid.uuid4().hex
    if len(key) > FOLLOW_UP_MAX_IDEMPOTENCY_KEY_LENGTH:
        raise EngineeringFollowUpInvalid("idempotency_key_exceeds_max_length")
    return body, key


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _require_scope(*values: Any) -> None:
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise EngineeringTaskScopeError("complete_follow_up_scope_required")


def _project(record: dict[str, Any]) -> dict[str, Any]:
    return {field: record.get(field) for field in RECORD_FIELDS}


class SQLiteEngineeringTaskMessageRepository:
    """Transactional local message store with scope-aware reads and replay protection."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        if self.db_path != ":memory:":
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = FULL")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS kdo_engineering_task_messages (
                message_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                body TEXT NOT NULL,
                body_digest TEXT NOT NULL,
                delivery_state TEXT NOT NULL,
                delivery_consumer TEXT,
                correlation_id TEXT NOT NULL,
                dispatch_attempts INTEGER NOT NULL DEFAULT 0,
                last_dispatch_error TEXT,
                event_sequence_no INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (tenant_id, workspace_id, task_id, idempotency_key)
            );
            CREATE INDEX IF NOT EXISTS idx_kdo_eng_task_messages_scope
              ON kdo_engineering_task_messages(tenant_id, workspace_id, task_id, created_at);
        """)

    def _row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return _project({field: row[field] for field in RECORD_FIELDS})

    def _select(self, *, tenant_id: str, workspace_id: str, task_id: str,
                message_id: str | None = None, idempotency_key: str | None = None) -> dict[str, Any] | None:
        if message_id is not None:
            row = self._db.execute(
                f"""SELECT * FROM {_SQLITE_TABLE}
                    WHERE message_id=? AND tenant_id=? AND workspace_id=? AND task_id=?""",
                (message_id, tenant_id, workspace_id, task_id),
            ).fetchone()
        else:
            row = self._db.execute(
                f"""SELECT * FROM {_SQLITE_TABLE}
                    WHERE tenant_id=? AND workspace_id=? AND task_id=? AND idempotency_key=?""",
                (tenant_id, workspace_id, task_id, idempotency_key),
            ).fetchone()
        return self._row(row)

    def count_for_task(self, *, tenant_id: str, workspace_id: str, task_id: str) -> int:
        _require_scope(tenant_id, workspace_id, task_id)
        with self._lock:
            row = self._db.execute(
                f"""SELECT COUNT(*) AS n FROM {_SQLITE_TABLE}
                    WHERE tenant_id=? AND workspace_id=? AND task_id=?""",
                (tenant_id, workspace_id, task_id),
            ).fetchone()
        return int(row["n"])

    def create(self, *, tenant_id: str, workspace_id: str, task_id: str, actor_id: str,
               body: str, idempotency_key: str) -> tuple[dict[str, Any], bool]:
        _require_scope(tenant_id, workspace_id, task_id, actor_id, body, idempotency_key)
        digest = message_digest(body)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                existing = self._select(tenant_id=tenant_id, workspace_id=workspace_id,
                                        task_id=task_id, idempotency_key=idempotency_key)
                if existing is not None:
                    if existing["body_digest"] == digest and existing["actor_id"] == actor_id:
                        self._db.execute("COMMIT")
                        return existing, True
                    raise EngineeringTaskConflict(
                        "follow_up_idempotency_key_reused_with_different_message"
                    )
                row = self._db.execute(
                    f"""SELECT COUNT(*) AS n FROM {_SQLITE_TABLE}
                        WHERE tenant_id=? AND workspace_id=? AND task_id=?""",
                    (tenant_id, workspace_id, task_id),
                ).fetchone()
                if int(row["n"]) >= FOLLOW_UP_MAX_MESSAGES_PER_TASK:
                    raise EngineeringFollowUpRejected("engineering_follow_up_limit_reached")
                message_id = uuid.uuid4().hex
                correlation_id = uuid.uuid4().hex
                self._db.execute(
                    """INSERT INTO kdo_engineering_task_messages
                       (message_id,tenant_id,workspace_id,task_id,idempotency_key,actor_id,body,
                        body_digest,delivery_state,correlation_id)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (message_id, tenant_id, workspace_id, task_id, idempotency_key, actor_id,
                     body, digest, DELIVERY_PENDING_CONSUMER, correlation_id),
                )
                created = self._select(tenant_id=tenant_id, workspace_id=workspace_id,
                                       task_id=task_id, message_id=message_id)
                self._db.execute("COMMIT")
                if created is None:
                    raise EngineeringTaskConflict("follow_up_message_persistence_failed")
                return created, False
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def mark_event_recorded(self, message_id: str, *, tenant_id: str, workspace_id: str,
                            task_id: str, sequence_no: int) -> dict[str, Any]:
        _require_scope(tenant_id, workspace_id, task_id, message_id)
        if isinstance(sequence_no, bool) or not isinstance(sequence_no, int) or sequence_no < 1:
            raise ValueError("event_sequence_no_must_be_positive_integer")
        with self._lock:
            result = self._db.execute(
                f"""UPDATE {_SQLITE_TABLE}
                   SET event_sequence_no=?, updated_at=CURRENT_TIMESTAMP
                   WHERE message_id=? AND tenant_id=? AND workspace_id=? AND task_id=?""",
                (sequence_no, message_id, tenant_id, workspace_id, task_id),
            )
            if result.rowcount != 1:
                raise EngineeringTaskNotFound("engineering_follow_up_message_not_found")
            updated = self._select(tenant_id=tenant_id, workspace_id=workspace_id,
                                   task_id=task_id, message_id=message_id)
        if updated is None:
            raise EngineeringTaskNotFound("engineering_follow_up_message_not_found")
        return updated

    def record_dispatch_outcome(self, message_id: str, *, tenant_id: str, workspace_id: str,
                                task_id: str, delivery_state: str,
                                consumer: str | None = None,
                                error: str | None = None) -> dict[str, Any]:
        _require_scope(tenant_id, workspace_id, task_id, message_id)
        if delivery_state not in DELIVERY_STATES:
            raise ValueError("invalid_follow_up_delivery_state")
        with self._lock:
            result = self._db.execute(
                f"""UPDATE {_SQLITE_TABLE}
                   SET delivery_state=?, delivery_consumer=?, last_dispatch_error=?,
                       dispatch_attempts=dispatch_attempts+1, updated_at=CURRENT_TIMESTAMP
                   WHERE message_id=? AND tenant_id=? AND workspace_id=? AND task_id=?""",
                (delivery_state, consumer, error, message_id, tenant_id, workspace_id, task_id),
            )
            if result.rowcount != 1:
                raise EngineeringTaskNotFound("engineering_follow_up_message_not_found")
            updated = self._select(tenant_id=tenant_id, workspace_id=workspace_id,
                                   task_id=task_id, message_id=message_id)
        if updated is None:
            raise EngineeringTaskNotFound("engineering_follow_up_message_not_found")
        return updated

    def get(self, message_id: str, *, tenant_id: str, workspace_id: str, task_id: str) -> dict[str, Any]:
        _require_scope(tenant_id, workspace_id, task_id, message_id)
        with self._lock:
            record = self._select(tenant_id=tenant_id, workspace_id=workspace_id,
                                  task_id=task_id, message_id=message_id)
        if record is None:
            raise EngineeringTaskNotFound("engineering_follow_up_message_not_found")
        return record

    def list_for_task(self, *, tenant_id: str, workspace_id: str, task_id: str,
                      limit: int = 200) -> list[dict[str, Any]]:
        _require_scope(tenant_id, workspace_id, task_id)
        if not 1 <= limit <= 500:
            raise ValueError("limit_must_be_between_1_and_500")
        with self._lock:
            rows = self._db.execute(
                f"""SELECT * FROM {_SQLITE_TABLE}
                   WHERE tenant_id=? AND workspace_id=? AND task_id=?
                   ORDER BY created_at, message_id LIMIT ?""",
                (tenant_id, workspace_id, task_id, limit),
            ).fetchall()
        return [record for record in (self._row(row) for row in rows) if record is not None]

    def close(self) -> None:
        with self._lock:
            self._db.close()


class PostgresEngineeringTaskMessageRepository:
    """Production message store; schema is migration-managed (229)."""

    TABLE = "public.kdo_engineering_task_messages"

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        if not callable(connection_factory):
            raise ValueError("postgres_connection_factory_required")
        self._connection_factory = connection_factory

    def _run(self, operation: Callable[[Any, Any], Any], *, write: bool = False) -> Any:
        connection = cursor = None
        try:
            connection = self._connection_factory()
            cursor = connection.cursor()
            result = operation(connection, cursor)
            if write:
                connection.commit()
            return result
        except (EngineeringTaskNotFound, EngineeringTaskConflict,
                EngineeringTaskScopeError, EngineeringFollowUpRejected):
            if connection is not None:
                connection.rollback()
            raise
        except Exception as exc:
            if connection is not None:
                try:
                    connection.rollback()
                except Exception:
                    pass
            raise EngineeringTaskConflict("follow_up_message_persistence_failed") from exc
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass

    @staticmethod
    def _row_dict(cursor: Any, row: Any) -> dict[str, Any] | None:
        if row is None:
            return None
        if isinstance(row, dict) or hasattr(row, "keys"):
            return dict(row)
        names = [getattr(col, "name", None) or col[0] for col in (cursor.description or ())]
        return dict(zip(names, row))

    def _record(self, cursor: Any, row: Any) -> dict[str, Any]:
        raw = self._row_dict(cursor, row)
        if raw is None:
            raise EngineeringTaskNotFound("engineering_follow_up_message_not_found")
        raw["created_at"] = _iso(raw.get("created_at"))
        raw["updated_at"] = _iso(raw.get("updated_at"))
        return _project(raw)

    def _select(self, cursor: Any, *, tenant_id: str, workspace_id: str, task_id: str,
                message_id: str | None = None,
                idempotency_key: str | None = None, for_update: bool = False) -> dict[str, Any] | None:
        lock = " FOR UPDATE" if for_update else ""
        if message_id is not None:
            cursor.execute(
                f"""SELECT * FROM {self.TABLE}
                    WHERE message_id=%s AND tenant_id=%s AND workspace_id=%s AND task_id=%s{lock}""",
                (message_id, tenant_id, workspace_id, task_id),
            )
        else:
            cursor.execute(
                f"""SELECT * FROM {self.TABLE}
                    WHERE tenant_id=%s AND workspace_id=%s AND task_id=%s AND idempotency_key=%s{lock}""",
                (tenant_id, workspace_id, task_id, idempotency_key),
            )
        row = cursor.fetchone()
        if row is None:
            return None
        raw = self._row_dict(cursor, row)
        if raw is None:
            return None
        raw["created_at"] = _iso(raw.get("created_at"))
        raw["updated_at"] = _iso(raw.get("updated_at"))
        return _project(raw)

    def count_for_task(self, *, tenant_id: str, workspace_id: str, task_id: str) -> int:
        _require_scope(tenant_id, workspace_id, task_id)

        def op(_conn: Any, cur: Any) -> int:
            cur.execute(
                f"SELECT COUNT(*) FROM {self.TABLE} WHERE tenant_id=%s AND workspace_id=%s AND task_id=%s",
                (tenant_id, workspace_id, task_id),
            )
            return int(cur.fetchone()[0])
        return self._run(op)

    def create(self, *, tenant_id: str, workspace_id: str, task_id: str, actor_id: str,
               body: str, idempotency_key: str) -> tuple[dict[str, Any], bool]:
        _require_scope(tenant_id, workspace_id, task_id, actor_id, body, idempotency_key)
        digest = message_digest(body)

        def op(_conn: Any, cur: Any) -> tuple[dict[str, Any], bool]:
            existing = self._select(cur, tenant_id=tenant_id, workspace_id=workspace_id,
                                    task_id=task_id, idempotency_key=idempotency_key, for_update=True)
            if existing is not None:
                if existing["body_digest"] == digest and existing["actor_id"] == actor_id:
                    return existing, True
                raise EngineeringTaskConflict(
                    "follow_up_idempotency_key_reused_with_different_message"
                )
            cur.execute(
                f"SELECT COUNT(*) FROM {self.TABLE} WHERE tenant_id=%s AND workspace_id=%s AND task_id=%s",
                (tenant_id, workspace_id, task_id),
            )
            if int(cur.fetchone()[0]) >= FOLLOW_UP_MAX_MESSAGES_PER_TASK:
                raise EngineeringFollowUpRejected("engineering_follow_up_limit_reached")
            message_id = uuid.uuid4().hex
            correlation_id = uuid.uuid4().hex
            cur.execute(
                f"""INSERT INTO {self.TABLE}
                    (message_id,tenant_id,workspace_id,task_id,idempotency_key,actor_id,body,
                     body_digest,delivery_state,correlation_id,created_at,updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now(),now())""",
                (message_id, tenant_id, workspace_id, task_id, idempotency_key, actor_id,
                 body, digest, DELIVERY_PENDING_CONSUMER, correlation_id),
            )
            created = self._select(cur, tenant_id=tenant_id, workspace_id=workspace_id,
                                   task_id=task_id, message_id=message_id)
            if created is None:
                raise EngineeringTaskConflict("follow_up_message_persistence_failed")
            return created, False

        return self._run(op, write=True)

    def mark_event_recorded(self, message_id: str, *, tenant_id: str, workspace_id: str,
                            task_id: str, sequence_no: int) -> dict[str, Any]:
        _require_scope(tenant_id, workspace_id, task_id, message_id)
        if isinstance(sequence_no, bool) or not isinstance(sequence_no, int) or sequence_no < 1:
            raise ValueError("event_sequence_no_must_be_positive_integer")

        def op(_conn: Any, cur: Any) -> dict[str, Any]:
            cur.execute(
                f"""UPDATE {self.TABLE} SET event_sequence_no=%s, updated_at=now()
                    WHERE message_id=%s AND tenant_id=%s AND workspace_id=%s AND task_id=%s""",
                (sequence_no, message_id, tenant_id, workspace_id, task_id),
            )
            if cur.rowcount != 1:
                raise EngineeringTaskNotFound("engineering_follow_up_message_not_found")
            updated = self._select(cur, tenant_id=tenant_id, workspace_id=workspace_id,
                                   task_id=task_id, message_id=message_id)
            if updated is None:
                raise EngineeringTaskNotFound("engineering_follow_up_message_not_found")
            return updated

        return self._run(op, write=True)

    def record_dispatch_outcome(self, message_id: str, *, tenant_id: str, workspace_id: str,
                                task_id: str, delivery_state: str,
                                consumer: str | None = None,
                                error: str | None = None) -> dict[str, Any]:
        _require_scope(tenant_id, workspace_id, task_id, message_id)
        if delivery_state not in DELIVERY_STATES:
            raise ValueError("invalid_follow_up_delivery_state")

        def op(_conn: Any, cur: Any) -> dict[str, Any]:
            cur.execute(
                f"""UPDATE {self.TABLE}
                    SET delivery_state=%s, delivery_consumer=%s, last_dispatch_error=%s,
                        dispatch_attempts=dispatch_attempts+1, updated_at=now()
                    WHERE message_id=%s AND tenant_id=%s AND workspace_id=%s AND task_id=%s""",
                (delivery_state, consumer, error, message_id, tenant_id, workspace_id, task_id),
            )
            if cur.rowcount != 1:
                raise EngineeringTaskNotFound("engineering_follow_up_message_not_found")
            updated = self._select(cur, tenant_id=tenant_id, workspace_id=workspace_id,
                                   task_id=task_id, message_id=message_id)
            if updated is None:
                raise EngineeringTaskNotFound("engineering_follow_up_message_not_found")
            return updated

        return self._run(op, write=True)

    def get(self, message_id: str, *, tenant_id: str, workspace_id: str, task_id: str) -> dict[str, Any]:
        _require_scope(tenant_id, workspace_id, task_id, message_id)

        def op(_conn: Any, cur: Any) -> dict[str, Any]:
            record = self._select(cur, tenant_id=tenant_id, workspace_id=workspace_id,
                                  task_id=task_id, message_id=message_id)
            if record is None:
                raise EngineeringTaskNotFound("engineering_follow_up_message_not_found")
            return record

        return self._run(op)

    def list_for_task(self, *, tenant_id: str, workspace_id: str, task_id: str,
                      limit: int = 200) -> list[dict[str, Any]]:
        _require_scope(tenant_id, workspace_id, task_id)
        if not 1 <= limit <= 500:
            raise ValueError("limit_must_be_between_1_and_500")

        def op(_conn: Any, cur: Any) -> list[dict[str, Any]]:
            cur.execute(
                f"""SELECT * FROM {self.TABLE}
                    WHERE tenant_id=%s AND workspace_id=%s AND task_id=%s
                    ORDER BY created_at, message_id LIMIT %s""",
                (tenant_id, workspace_id, task_id, limit),
            )
            return [self._record(cur, row) for row in cur.fetchall()]

        return self._run(op)
