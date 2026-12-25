"""Durable OpenHands conversation-link store tests.

SQLite coverage runs everywhere. PostgreSQL coverage is opt-in through
``KDO_ENGINEERING_TEST_POSTGRES_DSN`` (the disposable CI database that has
migration 243 applied) and is skipped otherwise.
"""
from __future__ import annotations

import os
import threading
import uuid

import pytest

from services.kdo_engineering_openhands_cloud import (
    OpenHandsCloudError,
    OpenHandsConversationLink,
)
from services.kdo_engineering_openhands_links import (
    CONVERSATION_LINK_EVENT_TYPE,
    PostgresOpenHandsConversationLinkStore,
    SQLiteOpenHandsConversationLinkStore,
)

PLAN_DIGEST = "a" * 64
BASE_REVISION = "b" * 40
START_TASK_ID = "11111111-1111-4111-8111-111111111111"
CONVERSATION_ID = "22222222-2222-4222-8222-222222222222"

PG_DSN = os.getenv("KDO_ENGINEERING_TEST_POSTGRES_DSN")


def _link(**overrides) -> OpenHandsConversationLink:
    fields: dict = {
        "tenant_id": "ws-1",
        "workspace_id": "ws-1",
        "task_id": "task-1",
        "task_revision": 3,
        "plan_digest": PLAN_DIGEST,
        "repository_full_name": "Kanyoza2096/AI-Automation-Platform",
        "base_revision": BASE_REVISION,
        "start_task_id": START_TASK_ID,
        "app_conversation_id": CONVERSATION_ID,
        "sandbox_id": "sandbox-abc123",
        "agent_server_url": "https://sandbox.example.invalid",
        "start_task_status": "WORKING",
        "correlation_id": "correlation-1",
        "created_at": "2026-12-25T10:00:00+00:00",
    }
    fields.update(overrides)
    return OpenHandsConversationLink(**fields)


class AuditRecorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> dict:
        self.calls.append(kwargs)
        return kwargs

    @property
    def event_types(self) -> list[str]:
        return [call["event_type"] for call in self.calls]


# ---------------------------------------------------------------------------
# SQLite (local/test path)
# ---------------------------------------------------------------------------


def test_sqlite_store_round_trips_one_link_per_task_scope():
    store = SQLiteOpenHandsConversationLinkStore()
    link = _link()
    stored = store.put(link)

    assert stored.start_task_id == START_TASK_ID
    assert stored.app_conversation_id == CONVERSATION_ID
    assert store.get(tenant_id="ws-1", workspace_id="ws-1", task_id="task-1") == stored


def test_persisted_link_never_restores_authority():
    store = SQLiteOpenHandsConversationLinkStore()
    stored = store.put(_link())

    assert stored.authoritative is False
    assert stored.verification_status == "not_verified"
    assert stored.execution_authority_granted is False
    assert stored.publish_authorized is False


def test_sqlite_put_is_idempotent_for_the_same_approved_plan():
    audit = AuditRecorder()
    store = SQLiteOpenHandsConversationLinkStore(audit_sink=audit)
    first = store.put(_link())
    second = store.put(_link(start_task_status="READY"))

    # The recorded conversation is the durable fact; a replay returns it and is
    # audited as a replay rather than overwriting the row.
    assert second.start_task_id == first.start_task_id
    assert second.start_task_status == "WORKING"
    assert len(audit.calls) == 2
    assert [call["payload"]["inserted"] for call in audit.calls] == [True, False]
    assert audit.event_types == [CONVERSATION_LINK_EVENT_TYPE] * 2


@pytest.mark.parametrize(
    "override",
    [
        {"plan_digest": "c" * 64},
        {"base_revision": "d" * 40},
    ],
)
def test_sqlite_put_refuses_a_changed_plan_or_base_revision(override):
    store = SQLiteOpenHandsConversationLinkStore()
    store.put(_link())

    with pytest.raises(OpenHandsCloudError) as excinfo:
        store.put(_link(**override))
    assert excinfo.value.reason == "openhands_conversation_link_stale"


def test_sqlite_store_reads_are_tenant_and_workspace_scoped():
    store = SQLiteOpenHandsConversationLinkStore()
    store.put(_link())

    assert store.get(tenant_id="ws-1", workspace_id="ws-1", task_id="task-1") is not None
    assert store.get(tenant_id="ws-1", workspace_id="ws-2", task_id="task-1") is None
    assert store.get(tenant_id="ws-2", workspace_id="ws-1", task_id="task-1") is None


@pytest.mark.parametrize(
    "scope",
    [
        {"tenant_id": "", "workspace_id": "ws-1", "task_id": "task-1"},
        {"tenant_id": "ws-1", "workspace_id": "", "task_id": "task-1"},
        {"tenant_id": "ws-1", "workspace_id": "ws-1", "task_id": ""},
        {"tenant_id": "ws-1", "workspace_id": "ws-1", "task_id": "x" * 300},
    ],
)
def test_sqlite_store_rejects_invalid_scope(scope):
    store = SQLiteOpenHandsConversationLinkStore()
    with pytest.raises(OpenHandsCloudError) as excinfo:
        store.get(**scope)
    assert excinfo.value.reason == "openhands_conversation_link_scope_invalid"


def test_store_rejects_links_that_claim_authority():
    store = SQLiteOpenHandsConversationLinkStore()
    for override in (
        {"authoritative": True},
        {"execution_authority_granted": True},
        {"publish_authorized": True},
        {"verification_status": "verified"},
        {"provider": "someone_else"},
    ):
        with pytest.raises(OpenHandsCloudError):
            store.put(_link(**override))


def test_store_rejects_a_link_with_an_invalid_digest_or_revision():
    store = SQLiteOpenHandsConversationLinkStore()
    for override in (
        {"plan_digest": "not-a-digest"},
        {"base_revision": "short"},
        {"start_task_id": ""},
        {"task_revision": 0},
    ):
        with pytest.raises(OpenHandsCloudError) as excinfo:
            store.put(_link(**override))
        assert excinfo.value.reason == "openhands_conversation_link_invalid"


def test_audit_event_carries_provenance_but_no_credential_shape():
    audit = AuditRecorder()
    store = SQLiteOpenHandsConversationLinkStore(audit_sink=audit)
    store.put(_link())

    call = audit.calls[0]
    assert call["event_type"] == CONVERSATION_LINK_EVENT_TYPE
    assert (call["tenant_id"], call["workspace_id"], call["task_id"]) == ("ws-1", "ws-1", "task-1")
    payload = call["payload"]
    assert payload["plan_digest"] == PLAN_DIGEST
    assert payload["base_revision"] == BASE_REVISION
    assert payload["authoritative"] is False
    assert payload["publish_authorized"] is False
    assert payload["execution_authority_granted"] is False
    assert not any("key" in field or "token" in field for field in payload)


def test_audit_failure_is_visible_and_recoverable_by_replay():
    class BrokenSink:
        def __call__(self, **kwargs):
            raise RuntimeError("audit chain unavailable")

    store = SQLiteOpenHandsConversationLinkStore(audit_sink=BrokenSink())
    with pytest.raises(OpenHandsCloudError) as excinfo:
        store.put(_link())
    error = excinfo.value
    assert error.reason == "openhands_conversation_link_audit_failed"
    assert error.pending_link is not None
    assert error.pending_link.start_task_id == START_TASK_ID
    # The row is durable, so a replay reconciles instead of creating anything new.
    assert store.get(tenant_id="ws-1", workspace_id="ws-1", task_id="task-1") is not None
    audit = AuditRecorder()
    store._audit_sink = audit
    assert store.put(_link()).start_task_id == START_TASK_ID
    assert audit.calls[0]["payload"]["inserted"] is False


def test_sqlite_concurrent_puts_create_exactly_one_row():
    store = SQLiteOpenHandsConversationLinkStore()
    errors: list[Exception] = []

    def write() -> None:
        try:
            store.put(_link())
        except Exception as exc:  # pragma: no cover - only on a real defect
            errors.append(exc)

    threads = [threading.Thread(target=write) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    rows = store._db.execute(
        "SELECT COUNT(*) FROM kdo_engineering_openhands_conversations"
    ).fetchone()[0]
    assert rows == 1


# ---------------------------------------------------------------------------
# PostgreSQL (production path)
# ---------------------------------------------------------------------------

pg_only = pytest.mark.skipif(
    not PG_DSN, reason="requires disposable PostgreSQL integration database"
)


@pytest.fixture
def pg_scope():
    psycopg = pytest.importorskip("psycopg")

    def connect():
        return psycopg.connect(PG_DSN)

    suffix = uuid.uuid4().hex
    tenant = f"oh-tenant-{suffix}"
    workspace = f"oh-workspace-{suffix}"
    task_id = f"oh-task-{suffix}"
    with connect() as conn:
        conn.execute(
            """INSERT INTO public.kdo_engineering_tasks
               (task_id, tenant_id, workspace_id, objective, acceptance_criteria,
                idempotency_key, status, revision, metadata, evidence, fingerprint)
               VALUES (%s,%s,%s,'openhands link test','["tests pass"]'::jsonb,%s,
                       'planned',3,'{}'::jsonb,'{}'::jsonb,%s)""",
            (task_id, tenant, workspace, f"idem-{suffix}", "f" * 64),
        )
        conn.commit()
    try:
        yield connect, tenant, workspace, task_id
    finally:
        with connect() as conn:
            conn.execute(
                "DELETE FROM public.kdo_engineering_openhands_conversations"
                " WHERE tenant_id=%s AND workspace_id=%s",
                (tenant, workspace),
            )
            conn.execute(
                "DELETE FROM public.kdo_engineering_tasks"
                " WHERE tenant_id=%s AND workspace_id=%s",
                (tenant, workspace),
            )
            conn.commit()


def _pg_link(tenant: str, workspace: str, task_id: str, **overrides) -> OpenHandsConversationLink:
    return _link(tenant_id=tenant, workspace_id=workspace, task_id=task_id, **overrides)


def test_postgres_store_requires_an_audit_sink():
    with pytest.raises(OpenHandsCloudError) as excinfo:
        PostgresOpenHandsConversationLinkStore(lambda: None, audit_sink=None)
    assert excinfo.value.reason == "openhands_conversation_link_audit_sink_required"


@pg_only
def test_postgres_store_round_trip_idempotency_and_scope(pg_scope):
    connect, tenant, workspace, task_id = pg_scope
    audit = AuditRecorder()
    store = PostgresOpenHandsConversationLinkStore(connect, audit_sink=audit)

    first = store.put(_pg_link(tenant, workspace, task_id))
    again = store.put(_pg_link(tenant, workspace, task_id))
    assert first.start_task_id == START_TASK_ID
    assert again.created_at == first.created_at
    assert [call["payload"]["inserted"] for call in audit.calls] == [True, False]

    assert store.get(tenant_id=tenant, workspace_id=workspace, task_id=task_id) is not None
    assert store.get(tenant_id=tenant, workspace_id="other-workspace", task_id=task_id) is None

    with pytest.raises(OpenHandsCloudError) as stale:
        store.put(_pg_link(tenant, workspace, task_id, base_revision="e" * 40))
    assert stale.value.reason == "openhands_conversation_link_stale"


@pg_only
def test_postgres_store_concurrent_puts_create_exactly_one_row(pg_scope):
    connect, tenant, workspace, task_id = pg_scope
    store = PostgresOpenHandsConversationLinkStore(connect, audit_sink=AuditRecorder())
    errors: list[Exception] = []
    started = threading.Barrier(4)

    def write() -> None:
        try:
            started.wait(timeout=10)
            store.put(_pg_link(tenant, workspace, task_id))
        except Exception as exc:  # pragma: no cover - only on a real defect
            errors.append(exc)

    threads = [threading.Thread(target=write) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    with connect() as conn:
        rows = conn.execute(
            "SELECT COUNT(*) FROM public.kdo_engineering_openhands_conversations"
            " WHERE tenant_id=%s AND workspace_id=%s",
            (tenant, workspace),
        ).fetchone()[0]
    assert rows == 1


@pg_only
def test_postgres_store_rejects_a_link_for_an_unknown_task(pg_scope):
    connect, tenant, workspace, _task_id = pg_scope
    store = PostgresOpenHandsConversationLinkStore(connect, audit_sink=AuditRecorder())
    with pytest.raises(OpenHandsCloudError) as excinfo:
        store.put(_pg_link(tenant, workspace, "task-that-does-not-exist"))
    assert excinfo.value.reason in {
        "openhands_conversation_link_persistence_failed",
        "openhands_conversation_link_stale",
    }


@pg_only
def test_postgres_audit_failure_keeps_the_row_and_reports_reconciliation(pg_scope):
    connect, tenant, workspace, task_id = pg_scope

    class BrokenSink:
        def __call__(self, **kwargs):
            raise RuntimeError("audit chain unavailable")

    store = PostgresOpenHandsConversationLinkStore(connect, audit_sink=BrokenSink())
    with pytest.raises(OpenHandsCloudError) as excinfo:
        store.put(_pg_link(tenant, workspace, task_id))
    assert excinfo.value.reason == "openhands_conversation_link_audit_failed"

    repaired = PostgresOpenHandsConversationLinkStore(connect, audit_sink=AuditRecorder())
    stored = repaired.put(_pg_link(tenant, workspace, task_id))
    assert stored.start_task_id == START_TASK_ID
