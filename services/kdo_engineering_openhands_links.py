"""Durable OpenHands Cloud conversation-link persistence.

Implements :class:`~services.kdo_engineering_openhands_cloud.OpenHandsConversationLinkStore`
over KDO's existing engineering-vertical persistence surfaces. The provider
publishes no idempotency contract, so KDO keys one conversation per
``(tenant_id, workspace_id, task_id)`` and refuses to rewrite a link that was
recorded for a different approved plan digest or base revision.

Boundaries enforced here:

- Only identifiers and provenance are stored. No API key, session credential,
  token, prompt body, or provider output is written, and the row cannot express
  execution, verification, approval, publish, merge, or deploy authority.
- Every successful write appends one append-only audit event through the host's
  existing engineering audit chain. A write whose audit event cannot be recorded
  fails closed after the row is durable: the caller must reconcile rather than
  dispatch a second conversation.
- Reads and writes require an explicit tenant + workspace scope and never fall
  back to another scope.

PostgreSQL is the production path and requires an audit sink. SQLite exists for
local development and deterministic tests only, mirroring the convention of
``services/kdo_engineering_task_repository.py``.
"""
from __future__ import annotations

import re
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Callable

from services.kdo_engineering_openhands_cloud import (
    OpenHandsCloudError,
    OpenHandsConversationLink,
)

CONVERSATION_LINK_EVENT_TYPE = "openhands_conversation_linked"
DEFAULT_AUDIT_ACTOR = "kdo-engineering-openhands"

POSTGRES_TABLE = "public.kdo_engineering_openhands_conversations"
SQLITE_TABLE = "kdo_engineering_openhands_conversations"

_COLUMNS = (
    "tenant_id",
    "workspace_id",
    "task_id",
    "provider",
    "task_revision",
    "plan_digest",
    "repository_full_name",
    "base_revision",
    "start_task_id",
    "app_conversation_id",
    "sandbox_id",
    "agent_server_url",
    "start_task_status",
    "correlation_id",
    "created_at",
)

_PLAN_DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}")
_REVISION_PATTERN = re.compile(r"[0-9a-f]{40,64}")
_MAX_SCOPE_CHARS = 256
_MAX_ID_CHARS = 512

AuditSink = Callable[..., Any]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_scope(*, tenant_id: Any, workspace_id: Any, task_id: Any) -> None:
    for name, value in (
        ("tenant_id", tenant_id),
        ("workspace_id", workspace_id),
        ("task_id", task_id),
    ):
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > _MAX_SCOPE_CHARS
        ):
            raise OpenHandsCloudError("openhands_conversation_link_scope_invalid")


def _validate_link(link: OpenHandsConversationLink) -> None:
    if not isinstance(link, OpenHandsConversationLink):
        raise OpenHandsCloudError("openhands_conversation_link_invalid")
    if (
        link.authoritative
        or link.execution_authority_granted
        or link.publish_authorized
        or link.verification_status != "not_verified"
    ):
        raise OpenHandsCloudError("openhands_conversation_link_authority_rejected")
    if link.provider != "openhands_cloud":
        raise OpenHandsCloudError("openhands_conversation_link_provider_invalid")
    if (
        isinstance(link.task_revision, bool)
        or not isinstance(link.task_revision, int)
        or link.task_revision < 1
    ):
        raise OpenHandsCloudError("openhands_conversation_link_invalid")
    if not isinstance(link.plan_digest, str) or not _PLAN_DIGEST_PATTERN.fullmatch(
        link.plan_digest
    ):
        raise OpenHandsCloudError("openhands_conversation_link_invalid")
    if not isinstance(link.base_revision, str) or not _REVISION_PATTERN.fullmatch(
        link.base_revision
    ):
        raise OpenHandsCloudError("openhands_conversation_link_invalid")
    for name, value in (
        ("repository_full_name", link.repository_full_name),
        ("start_task_id", link.start_task_id),
        ("start_task_status", link.start_task_status),
        ("created_at", link.created_at),
    ):
        if not isinstance(value, str) or not value.strip() or len(value) > _MAX_ID_CHARS:
            raise OpenHandsCloudError("openhands_conversation_link_invalid")
    for name in ("app_conversation_id", "sandbox_id", "agent_server_url", "correlation_id"):
        value = getattr(link, name)
        if value is not None and (
            not isinstance(value, str) or not value.strip() or len(value) > 2048
        ):
            raise OpenHandsCloudError("openhands_conversation_link_invalid")


def _decode(item: dict[str, Any]) -> OpenHandsConversationLink:
    created_at = item.get("created_at")
    if hasattr(created_at, "isoformat"):
        created_at = created_at.isoformat()
    return OpenHandsConversationLink(
        tenant_id=str(item["tenant_id"]),
        workspace_id=str(item["workspace_id"]),
        task_id=str(item["task_id"]),
        task_revision=int(item["task_revision"]),
        plan_digest=str(item["plan_digest"]),
        repository_full_name=str(item["repository_full_name"]),
        base_revision=str(item["base_revision"]),
        start_task_id=str(item["start_task_id"]),
        app_conversation_id=item.get("app_conversation_id"),
        sandbox_id=item.get("sandbox_id"),
        agent_server_url=item.get("agent_server_url"),
        start_task_status=str(item["start_task_status"]),
        correlation_id=item.get("correlation_id"),
        created_at=str(created_at or ""),
        provider=str(item.get("provider") or "openhands_cloud"),
        # Persistence never restores authority: these are invariants, not stored facts.
        authoritative=False,
        verification_status="not_verified",
        execution_authority_granted=False,
        publish_authorized=False,
    )


def _audit_payload(link: OpenHandsConversationLink, *, inserted: bool) -> dict[str, Any]:
    """Non-secret audit projection of one recorded link."""
    return {
        "provider": link.provider,
        "task_revision": link.task_revision,
        "plan_digest": link.plan_digest,
        "repository_full_name": link.repository_full_name,
        "base_revision": link.base_revision,
        "start_task_id": link.start_task_id,
        "app_conversation_id": link.app_conversation_id,
        "sandbox_id": link.sandbox_id,
        "start_task_status": link.start_task_status,
        "correlation_id": link.correlation_id,
        "inserted": inserted,
        "authoritative": False,
        "verification_status": "not_verified",
        "execution_authority_granted": False,
        "publish_authorized": False,
    }


class _AuditedLinkStore:
    """Shared audit emission for the concrete stores."""

    def __init__(self, audit_sink: AuditSink | None, audit_actor: str | None) -> None:
        self._audit_sink = audit_sink
        self._audit_actor = (audit_actor or DEFAULT_AUDIT_ACTOR).strip() or DEFAULT_AUDIT_ACTOR

    def _audit(self, link: OpenHandsConversationLink, *, inserted: bool) -> None:
        if self._audit_sink is None:
            return
        try:
            self._audit_sink(
                task_id=link.task_id,
                tenant_id=link.tenant_id,
                workspace_id=link.workspace_id,
                event_type=CONVERSATION_LINK_EVENT_TYPE,
                actor_id=self._audit_actor,
                payload=_audit_payload(link, inserted=inserted),
            )
        except Exception:
            # The row is durable but unaudited. Reconciliation (an idempotent
            # replay of the same dispatch) is required; never a second POST.
            error = OpenHandsCloudError(
                "openhands_conversation_link_audit_failed",
                correlation_id=link.correlation_id,
            )
            error.pending_link = link
            raise error from None


class PostgresOpenHandsConversationLinkStore(_AuditedLinkStore):
    """Production link store over ``kdo_engineering_openhands_conversations``.

    The tenant/workspace scope is enforced in the predicate of every statement,
    and the primary key makes ``put`` idempotent for one task. An audit sink is
    mandatory: a production link may never be recorded unaudited.
    """

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        audit_sink: AuditSink | None,
        audit_actor: str | None = None,
    ) -> None:
        if not callable(connection_factory):
            raise OpenHandsCloudError("openhands_conversation_link_connection_required")
        if not callable(audit_sink):
            raise OpenHandsCloudError("openhands_conversation_link_audit_sink_required")
        super().__init__(audit_sink, audit_actor)
        self._connect = connection_factory

    @staticmethod
    def _row_dict(cursor: Any, row: Any) -> dict[str, Any] | None:
        if row is None:
            return None
        if isinstance(row, dict):
            return dict(row)
        names = [getattr(col, "name", None) or col[0] for col in (cursor.description or ())]
        return dict(zip(names, row))

    def _select(self, cursor: Any, *, tenant_id: str, workspace_id: str, task_id: str) -> dict[str, Any] | None:
        cursor.execute(
            f"SELECT {','.join(_COLUMNS)} FROM {POSTGRES_TABLE}"
            " WHERE tenant_id=%s AND workspace_id=%s AND task_id=%s",
            (tenant_id, workspace_id, task_id),
        )
        return self._row_dict(cursor, cursor.fetchone())

    def get(
        self, *, tenant_id: str, workspace_id: str, task_id: str
    ) -> OpenHandsConversationLink | None:
        _validate_scope(tenant_id=tenant_id, workspace_id=workspace_id, task_id=task_id)
        connection = cursor = None
        try:
            connection = self._connect()
            cursor = connection.cursor()
            row = self._select(
                cursor, tenant_id=tenant_id, workspace_id=workspace_id, task_id=task_id
            )
            return None if row is None else _decode(row)
        except OpenHandsCloudError:
            raise
        except Exception:
            raise OpenHandsCloudError(
                "openhands_conversation_link_persistence_unavailable"
            ) from None
        finally:
            self._close(connection, cursor)

    def put(self, link: OpenHandsConversationLink) -> OpenHandsConversationLink:
        _validate_link(link)
        inserted = False
        connection = cursor = None
        try:
            connection = self._connect()
            cursor = connection.cursor()
            cursor.execute(
                f"""INSERT INTO {POSTGRES_TABLE} ({','.join(_COLUMNS)})
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (tenant_id, workspace_id, task_id) DO NOTHING
                    RETURNING start_task_id""",
                (
                    link.tenant_id,
                    link.workspace_id,
                    link.task_id,
                    link.provider,
                    link.task_revision,
                    link.plan_digest,
                    link.repository_full_name,
                    link.base_revision,
                    link.start_task_id,
                    link.app_conversation_id,
                    link.sandbox_id,
                    link.agent_server_url,
                    link.start_task_status,
                    link.correlation_id,
                    link.created_at,
                ),
            )
            inserted = cursor.fetchone() is not None
            row = self._select(
                cursor,
                tenant_id=link.tenant_id,
                workspace_id=link.workspace_id,
                task_id=link.task_id,
            )
            if row is None:
                raise OpenHandsCloudError(
                    "openhands_conversation_link_persistence_failed"
                )
            stored = _decode(row)
            if (
                stored.plan_digest != link.plan_digest
                or stored.base_revision != link.base_revision
            ):
                raise OpenHandsCloudError("openhands_conversation_link_stale")
            connection.commit()
        except OpenHandsCloudError:
            if connection is not None:
                try:
                    connection.rollback()
                except Exception:
                    pass
            raise
        except Exception:
            if connection is not None:
                try:
                    connection.rollback()
                except Exception:
                    pass
            raise OpenHandsCloudError(
                "openhands_conversation_link_persistence_failed"
            ) from None
        finally:
            self._close(connection, cursor)
        self._audit(stored, inserted=inserted)
        return stored

    @staticmethod
    def _close(connection: Any, cursor: Any) -> None:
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


class SQLiteOpenHandsConversationLinkStore(_AuditedLinkStore):
    """Local-development and test store with the same contract as PostgreSQL.

    Audit emission is optional here because the SQLite path has no engineering
    audit chain; production composition always uses the audited PostgreSQL store.
    """

    def __init__(
        self,
        db_path: str = ":memory:",
        *,
        audit_sink: AuditSink | None = None,
        audit_actor: str | None = None,
    ) -> None:
        super().__init__(audit_sink, audit_actor)
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS {SQLITE_TABLE} (
                tenant_id TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT 'openhands_cloud',
                task_revision INTEGER NOT NULL CHECK (task_revision >= 1),
                plan_digest TEXT NOT NULL,
                repository_full_name TEXT NOT NULL,
                base_revision TEXT NOT NULL,
                start_task_id TEXT NOT NULL,
                app_conversation_id TEXT,
                sandbox_id TEXT,
                agent_server_url TEXT,
                start_task_status TEXT NOT NULL,
                correlation_id TEXT,
                created_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, workspace_id, task_id)
            );
            """
        )

    def get(
        self, *, tenant_id: str, workspace_id: str, task_id: str
    ) -> OpenHandsConversationLink | None:
        _validate_scope(tenant_id=tenant_id, workspace_id=workspace_id, task_id=task_id)
        with self._lock:
            row = self._db.execute(
                f"SELECT {','.join(_COLUMNS)} FROM {SQLITE_TABLE}"
                " WHERE tenant_id=? AND workspace_id=? AND task_id=?",
                (tenant_id, workspace_id, task_id),
            ).fetchone()
        return None if row is None else _decode(dict(row))

    def put(self, link: OpenHandsConversationLink) -> OpenHandsConversationLink:
        _validate_link(link)
        inserted = False
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    f"SELECT {','.join(_COLUMNS)} FROM {SQLITE_TABLE}"
                    " WHERE tenant_id=? AND workspace_id=? AND task_id=?",
                    (link.tenant_id, link.workspace_id, link.task_id),
                ).fetchone()
                if row is None:
                    self._db.execute(
                        f"""INSERT INTO {SQLITE_TABLE} ({','.join(_COLUMNS)})
                            VALUES ({','.join('?' for _ in _COLUMNS)})""",
                        (
                            link.tenant_id,
                            link.workspace_id,
                            link.task_id,
                            link.provider,
                            link.task_revision,
                            link.plan_digest,
                            link.repository_full_name,
                            link.base_revision,
                            link.start_task_id,
                            link.app_conversation_id,
                            link.sandbox_id,
                            link.agent_server_url,
                            link.start_task_status,
                            link.correlation_id,
                            link.created_at or _utc_now_iso(),
                        ),
                    )
                    inserted = True
                    row = self._db.execute(
                        f"SELECT {','.join(_COLUMNS)} FROM {SQLITE_TABLE}"
                        " WHERE tenant_id=? AND workspace_id=? AND task_id=?",
                        (link.tenant_id, link.workspace_id, link.task_id),
                    ).fetchone()
                stored = _decode(dict(row))
                if (
                    stored.plan_digest != link.plan_digest
                    or stored.base_revision != link.base_revision
                ):
                    raise OpenHandsCloudError("openhands_conversation_link_stale")
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        self._audit(stored, inserted=inserted)
        return stored

    def close(self) -> None:
        with self._lock:
            self._db.close()
