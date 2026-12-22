"""Disposable PostgreSQL contract for abandoned pre-side-effect STALE recovery.

This lane is allowed to remove a live automation job, so its transactional
behaviour is verified against a real PostgreSQL server rather than a mock.
Skipped unless a disposable DSN is configured, e.g.::

    KDO_ABANDONED_STALE_TEST_POSTGRES_DSN=postgresql://postgres@localhost:5432/kdo_test

The database name must contain ``test``; the fixture drops and rebuilds the
public schema.
"""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

DSN = os.environ.get("KDO_ABANDONED_STALE_TEST_POSTGRES_DSN")
REPO = Path(__file__).resolve().parents[1]

PREREQUISITE_MIGRATIONS = (
    "migrations/009_automation_jobs.sql",
    "migrations/017_publish_outbox.sql",
    "migrations/018_external_side_effect_idempotency.sql",
    "migrations/021_phase1_publish_spine.sql",
    "migrations/20261121081943_bounded_failed_job_sweep.sql",
    "migrations/231_workflow_checkpoints.sql",
    "migrations/20261215130000_checkpoint_safe_failed_job_sweep.sql",
    "migrations/20261222090000_sweep_abandoned_pre_side_effect_stale_jobs.sql",
)

EVIDENCE_TABLES = """
CREATE TABLE IF NOT EXISTS public.action_outbox (
    intent_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    parameters JSONB NOT NULL DEFAULT '{}'::jsonb,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    provider_object_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS public.external_execution_ledger (
    execution_id TEXT PRIMARY KEY,
    workspace_id UUID NOT NULL,
    action TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'started',
    attempt INTEGER NOT NULL DEFAULT 0,
    provider TEXT,
    provider_object_id TEXT,
    error TEXT,
    evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

BOOTSTRAP = """
CREATE EXTENSION IF NOT EXISTS pgcrypto;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='anon') THEN CREATE ROLE anon NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='service_role') THEN CREATE ROLE service_role NOLOGIN; END IF;
END $$;
ALTER ROLE service_role BYPASSRLS;
CREATE SCHEMA IF NOT EXISTS auth;
CREATE OR REPLACE FUNCTION auth.jwt() RETURNS jsonb LANGUAGE sql STABLE AS $f$
  SELECT COALESCE(NULLIF(current_setting('request.jwt.claims', true), '')::jsonb, '{}'::jsonb);
$f$;
CREATE OR REPLACE FUNCTION auth.uid() RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT NULLIF(auth.jwt() ->> 'sub', '');
$f$;
CREATE TABLE IF NOT EXISTS public.workspace_members (
  workspace_id TEXT NOT NULL,
  user_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS public.automation_job_recovery_audit (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  recovery_key TEXT NOT NULL UNIQUE,
  job_id TEXT NOT NULL,
  action TEXT NOT NULL,
  previous_attempt_count INTEGER NOT NULL,
  new_attempt_count INTEGER NOT NULL,
  provider TEXT NOT NULL,
  probe_request_id TEXT NOT NULL,
  probe_at TIMESTAMPTZ NOT NULL,
  evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

TABLES = (
    "public.automation_jobs",
    "public.workflow_checkpoints",
    "public.automation_job_recovery_archive",
    "public.publish_outbox",
    "public.action_outbox",
    "public.external_execution_ledger",
)


def _connect():
    connection = psycopg.connect(DSN, autocommit=True)
    connection.execute("SET request.jwt.claims = '{\"role\":\"service_role\"}'")
    return connection


@pytest.fixture(scope="module")
def schema():
    if not DSN:
        pytest.skip("KDO_ABANDONED_STALE_TEST_POSTGRES_DSN is not configured")
    with psycopg.connect(DSN, autocommit=True) as connection:
        database = connection.execute("SELECT current_database()").fetchone()[0]
        if "test" not in str(database).lower():
            pytest.skip(
                "refusing to reset a non-disposable database; the name must contain 'test'"
            )
        connection.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;", prepare=False)
        connection.execute(BOOTSTRAP, prepare=False)
        connection.execute(EVIDENCE_TABLES, prepare=False)
        for relative in PREREQUISITE_MIGRATIONS:
            connection.execute((REPO / relative).read_text(encoding="utf-8"), prepare=False)
    yield


@pytest.fixture()
def conn(schema):
    with _connect() as connection:
        connection.execute(
            "TRUNCATE " + ", ".join(TABLES) + " RESTART IDENTITY CASCADE"
        )
        yield connection


DEFAULT_STEP_ORDER = (
    "select_topic",
    "knowledge_context",
    "generate_content",
    "validate_content",
    "render_image",
    "publish",
    "record_analytics",
    "emit_event",
)

_UNSET = object()


def insert_job(
    conn,
    *,
    job_id,
    status="STALE",
    source="scheduled",
    workflow_type="content_publish",
    attempt_count=0,
    max_attempts=3,
    last_error_code="STALE_JOB",
    result=None,
    platform_post_id=None,
    workspace_id="ws-1",
    brand_id="brand-1",
    idempotency_key=None,
    updated_at="2026-12-20T00:00:00+00:00",
):
    conn.execute(
        """
        INSERT INTO public.automation_jobs (
            id, job_id, idempotency_key, workspace_id, brand_id, workflow_type,
            source, status, attempt_count, max_attempts, last_error_code, last_error,
            result, platform_post_id, updated_at
        ) VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'stale',
            %s, %s, %s
        )
        """,
        (
            f"id_{job_id}",
            job_id,
            idempotency_key or f"key-{job_id}",
            workspace_id,
            brand_id,
            workflow_type,
            source,
            status,
            attempt_count,
            max_attempts,
            last_error_code,
            Jsonb(result) if result is not None else None,
            platform_post_id,
            updated_at,
        ),
    )


def insert_checkpoint(
    conn,
    *,
    job_id,
    workspace_id="ws-1",
    brand_id="brand-1",
    workflow_name="PostPublishWorkflow",
    status="in_progress",
    current_step_state="running",
    step_order=DEFAULT_STEP_ORDER,
    completed_steps=(),
    last_completed_step=None,
    last_completed_index=-1,
    next_step="select_topic",
    next_step_index=0,
    step_outputs=None,
    external_action_state=None,
    checkpoint_version=1,
    version=1,
    attempt_count=1,
    hold_code=None,
    automation_job_pk=_UNSET,
    workflow_fingerprint="fp",
    checkpoint_id=None,
    idempotency_key=None,
):
    conn.execute(
        """
        INSERT INTO public.workflow_checkpoints (
            checkpoint_id, automation_job_id, automation_job_pk, workspace_id, brand_id,
            workflow_name, workflow_fingerprint, checkpoint_version, version, status,
            attempt_count, step_order, completed_steps, last_completed_step,
            last_completed_index, next_step, next_step_index, current_step_state,
            step_outputs, external_action_state, hold_code, idempotency_key
        ) VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s
        )
        """,
        (
            checkpoint_id or f"chk_{job_id}",
            job_id,
            f"id_{job_id}" if automation_job_pk is _UNSET else automation_job_pk,
            workspace_id,
            brand_id,
            workflow_name,
            workflow_fingerprint,
            checkpoint_version,
            version,
            status,
            attempt_count,
            Jsonb(list(step_order)),
            Jsonb(list(completed_steps)),
            last_completed_step,
            last_completed_index,
            next_step,
            next_step_index,
            current_step_state,
            Jsonb(step_outputs if step_outputs is not None else {}),
            Jsonb(external_action_state if external_action_state is not None else {}),
            hold_code,
            idempotency_key if idempotency_key is not None else f"key-{job_id}",
        ),
    )


def sweep(conn, batch_size=25):
    return conn.execute(
        "SELECT public.sweep_abandoned_pre_side_effect_stale_jobs(%s)", (batch_size,)
    ).fetchone()[0]


def status_of(conn, job_id):
    row = conn.execute(
        "SELECT status FROM public.automation_jobs WHERE job_id = %s", (job_id,)
    ).fetchone()
    return row[0] if row else None


def archived_row(conn, job_id):
    return conn.execute(
        """
        SELECT archive_reason, archive_reason_code, checkpoint_id, archived_job,
               archived_checkpoint
          FROM public.automation_job_recovery_archive
         WHERE job_id = %s
        """,
        (job_id,),
    ).fetchone()


def checkpoint_of(conn, job_id):
    return conn.execute(
        """
        SELECT status, current_step_state, next_step, version, hold_code, last_error_code
          FROM public.workflow_checkpoints
         WHERE automation_job_id = %s
        """,
        (job_id,),
    ).fetchone()


def stale_count(conn):
    return conn.execute(
        "SELECT count(*) FROM public.automation_jobs WHERE status = 'STALE'"
    ).fetchone()[0]


# ── Happy path ────────────────────────────────────────────────────────────


def test_pre_side_effect_stale_job_is_archived_and_removed(conn):
    insert_job(conn, job_id="pub_s0")
    insert_checkpoint(conn, job_id="pub_s0")

    result = sweep(conn)

    assert status_of(conn, "pub_s0") is None
    assert result["archived_count"] == 1
    assert result["archived"] == ["pub_s0"]
    archived = archived_row(conn, "pub_s0")
    assert archived is not None
    assert archived[1] == "abandoned_before_external_action_no_dispatch_evidence"
    assert archived[2] == "chk_pub_s0"
    assert archived[3]["job_id"] == "pub_s0"
    assert archived[4]["next_step"] == "select_topic"


def test_archive_invalidates_the_old_worker_cursor(conn):
    insert_job(conn, job_id="pub_s1")
    insert_checkpoint(conn, job_id="pub_s1", version=7)

    sweep(conn)

    checkpoint = checkpoint_of(conn, "pub_s1")
    assert checkpoint is not None
    assert checkpoint[0] == "held"
    assert checkpoint[1] == "failed"
    assert checkpoint[2] is None
    assert checkpoint[3] == 8
    assert checkpoint[4] == "recovery_archived_pre_side_effect"
    assert checkpoint[5] == "RECOVERY_ARCHIVED_PRE_SIDE_EFFECT"


def test_completed_prefix_is_preserved_and_archived(conn):
    insert_job(conn, job_id="pub_s2")
    insert_checkpoint(
        conn,
        job_id="pub_s2",
        completed_steps=("select_topic",),
        last_completed_step="select_topic",
        last_completed_index=0,
        next_step="knowledge_context",
        next_step_index=1,
        step_outputs={"select_topic": {"output": {"topic": "t"}}},
    )

    result = sweep(conn)

    assert result["archived_count"] == 1
    assert status_of(conn, "pub_s2") is None


# ── No replay / no duplicate publish ──────────────────────────────────────


def test_no_replay_from_step_one_creates_no_queued_or_running_row(conn):
    insert_job(conn, job_id="pub_no_replay")
    insert_checkpoint(conn, job_id="pub_no_replay")

    sweep(conn)

    assert status_of(conn, "pub_no_replay") is None
    active = conn.execute(
        "SELECT count(*) FROM public.automation_jobs WHERE status IN "
        "('QUEUED','RUNNING','RETRY_PENDING','PUBLISHING')"
    ).fetchone()[0]
    assert active == 0


def test_second_sweep_is_a_noop(conn):
    insert_job(conn, job_id="pub_twice")
    insert_checkpoint(conn, job_id="pub_twice")

    assert sweep(conn)["archived_count"] == 1
    second = sweep(conn)
    assert second["archived_count"] == 0
    assert second["protected_count"] == 0


def test_publish_outbox_row_protects_the_job(conn):
    insert_job(conn, job_id="pub_outbox")
    insert_checkpoint(conn, job_id="pub_outbox")
    conn.execute(
        """
        INSERT INTO public.publish_outbox (
            id, workspace_id, brand_id, platform, decision_id, automation_job_id,
            idempotency_key, status, platform_post_id
        ) VALUES ('ob-1','ws-1','brand-1','facebook','dec','pub_outbox','key-pub_outbox',
                  'published','provider-1')
        """
    )

    result = sweep(conn)

    assert result["archived_count"] == 0
    assert status_of(conn, "pub_outbox") == "STALE"


def test_action_outbox_row_protects_the_job(conn):
    insert_job(conn, job_id="pub_action")
    insert_checkpoint(conn, job_id="pub_action")
    conn.execute(
        """
        INSERT INTO public.action_outbox (intent_id, workspace_id, action_type, parameters, idempotency_key)
        VALUES ('ao-1','ws-1','publish_content','{"automation_job_id":"pub_action"}'::jsonb,'key-pub_action')
        """
    )

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_action") == "STALE"


def test_external_ledger_row_protects_the_job(conn):
    insert_job(conn, job_id="pub_ledger")
    insert_checkpoint(conn, job_id="pub_ledger")
    conn.execute(
        """
        INSERT INTO public.external_execution_ledger (execution_id, workspace_id, action, idempotency_key)
        VALUES ('ex-1', '00000000-0000-0000-0000-000000000000', 'publish', 'key-pub_ledger')
        """
    )

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_ledger") == "STALE"


def test_publish_result_on_the_job_protects(conn):
    insert_job(
        conn, job_id="pub_result",
        result={"publish_result": {"platform_post_id": "x"}},
    )
    insert_checkpoint(conn, job_id="pub_result")

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_result") == "STALE"


def test_platform_post_id_protects(conn):
    insert_job(conn, job_id="pub_postid", platform_post_id="provider-9")
    insert_checkpoint(conn, job_id="pub_postid")

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_postid") == "STALE"


# ── Checkpoint uncertainty ────────────────────────────────────────────────


def test_publish_step_cursor_is_protected(conn):
    insert_job(conn, job_id="pub_at_publish")
    insert_checkpoint(
        conn,
        job_id="pub_at_publish",
        completed_steps=DEFAULT_STEP_ORDER[:5],
        last_completed_step="render_image",
        last_completed_index=4,
        next_step="publish",
        next_step_index=5,
    )

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_at_publish") == "STALE"


def test_started_external_action_is_protected(conn):
    insert_job(conn, job_id="pub_ext")
    insert_checkpoint(
        conn,
        job_id="pub_ext",
        external_action_state={"publish": "starting"},
    )

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_ext") == "STALE"


def test_failed_step_state_is_protected(conn):
    insert_job(conn, job_id="pub_failed_step")
    insert_checkpoint(conn, job_id="pub_failed_step", current_step_state="failed")

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_failed_step") == "STALE"


def test_held_checkpoint_is_protected(conn):
    insert_job(conn, job_id="pub_held")
    insert_checkpoint(conn, job_id="pub_held", status="held", hold_code="external_action_evidence_unavailable")

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_held") == "STALE"


def test_non_restorable_completed_step_is_protected(conn):
    insert_job(conn, job_id="pub_lossy")
    insert_checkpoint(
        conn,
        job_id="pub_lossy",
        completed_steps=("select_topic",),
        last_completed_step="select_topic",
        last_completed_index=0,
        next_step="knowledge_context",
        next_step_index=1,
        step_outputs={"select_topic": {"_checkpoint_restorable": False}},
    )

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_lossy") == "STALE"


def test_cursor_mismatch_is_protected(conn):
    insert_job(conn, job_id="pub_cursor")
    insert_checkpoint(
        conn,
        job_id="pub_cursor",
        completed_steps=("select_topic",),
        last_completed_step="select_topic",
        last_completed_index=0,
        next_step="generate_content",
        next_step_index=2,
    )

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_cursor") == "STALE"


def test_two_matching_checkpoints_are_protected_not_masked(conn):
    # Two checkpoints share the full job identity (only workflow_name differs,
    # which the unique key permits). Selecting one with LIMIT 1 would hide the
    # other and archive a job with ambiguous checkpoint history.
    insert_job(conn, job_id="pub_dup")
    insert_checkpoint(
        conn,
        job_id="pub_dup",
        checkpoint_id="chk_pub_dup_a",
        workflow_name="PostPublishWorkflow",
    )
    insert_checkpoint(
        conn,
        job_id="pub_dup",
        checkpoint_id="chk_pub_dup_b",
        workflow_name="PostPublishRecoveryWorkflow",
    )

    result = sweep(conn)

    assert result["archived_count"] == 0
    assert result["protected_count"] == 1
    assert result["archived"] == []
    assert result["protected"] == ["pub_dup"]
    assert result["reason_counts"]["protected:checkpoint_ambiguous"] == 1
    assert status_of(conn, "pub_dup") == "STALE"
    assert archived_row(conn, "pub_dup") is None
    remaining = conn.execute(
        "SELECT status, count(*) FROM public.workflow_checkpoints "
        "WHERE automation_job_id = 'pub_dup' GROUP BY status"
    ).fetchall()
    assert remaining == [("in_progress", 2)]


# ── Tenant isolation ──────────────────────────────────────────────────────


def test_workspace_mismatch_checkpoint_is_protected(conn):
    insert_job(conn, job_id="pub_ws", workspace_id="ws-1")
    insert_checkpoint(conn, job_id="pub_ws", workspace_id="ws-2")

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_ws") == "STALE"


def test_brand_mismatch_checkpoint_is_protected(conn):
    insert_job(conn, job_id="pub_brand", brand_id="brand-1")
    insert_checkpoint(conn, job_id="pub_brand", brand_id="brand-2")

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_brand") == "STALE"


def test_idempotency_mismatch_checkpoint_is_protected(conn):
    insert_job(conn, job_id="pub_key")
    insert_checkpoint(conn, job_id="pub_key", idempotency_key="other-key")

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_key") == "STALE"


def test_automation_job_pk_mismatch_checkpoint_is_protected(conn):
    insert_job(conn, job_id="pub_pk")
    insert_checkpoint(conn, job_id="pub_pk", automation_job_pk="some-other-pk")

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_pk") == "STALE"


def test_null_automation_job_pk_checkpoint_is_protected(conn):
    # A NULL automation_job_pk cannot prove the checkpoint belongs to this job.
    # It is a distinct, unmatched identity, so the job must be protected (never
    # archived) and the checkpoint must be left exactly as it was.
    insert_job(conn, job_id="pub_pk_null")
    insert_checkpoint(conn, job_id="pub_pk_null", automation_job_pk=None)

    result = sweep(conn)

    assert result["archived_count"] == 0
    assert result["protected_count"] == 1
    assert result["archived"] == []
    assert result["protected"] == ["pub_pk_null"]
    assert result["reason_counts"]["protected:checkpoint_pk_mismatch"] == 1
    assert status_of(conn, "pub_pk_null") == "STALE"
    assert archived_row(conn, "pub_pk_null") is None
    checkpoint = checkpoint_of(conn, "pub_pk_null")
    assert checkpoint[0] == "in_progress"
    assert checkpoint[1] == "running"
    assert checkpoint[2] == "select_topic"
    assert checkpoint[3] == 1
    assert checkpoint[4] is None  # hold_code untouched


def test_empty_automation_job_pk_checkpoint_is_protected(conn):
    # An empty-string automation_job_pk is likewise not an exact match for
    # automation_jobs.id and must fail closed.
    insert_job(conn, job_id="pub_pk_empty")
    insert_checkpoint(conn, job_id="pub_pk_empty", automation_job_pk="")

    result = sweep(conn)

    assert result["archived_count"] == 0
    assert result["protected_count"] == 1
    assert result["archived"] == []
    assert result["protected"] == ["pub_pk_empty"]
    assert result["reason_counts"]["protected:checkpoint_pk_mismatch"] == 1
    assert status_of(conn, "pub_pk_empty") == "STALE"
    assert archived_row(conn, "pub_pk_empty") is None
    checkpoint = checkpoint_of(conn, "pub_pk_empty")
    assert checkpoint[0] == "in_progress"
    assert checkpoint[1] == "running"
    assert checkpoint[2] == "select_topic"
    assert checkpoint[3] == 1
    assert checkpoint[4] is None  # hold_code untouched


def test_matching_checkpoints_are_archived_per_workspace(conn):
    insert_job(conn, job_id="pub_ws1", workspace_id="ws-1", brand_id="brand-1")
    insert_checkpoint(conn, job_id="pub_ws1", workspace_id="ws-1", brand_id="brand-1")
    insert_job(
        conn, job_id="pub_ws2", workspace_id="ws-2", brand_id="brand-2",
        idempotency_key="key2-pub_ws2",
    )
    insert_checkpoint(
        conn, job_id="pub_ws2", workspace_id="ws-2", brand_id="brand-2",
        checkpoint_id="chk2_pub_ws2", idempotency_key="key2-pub_ws2",
    )

    result = sweep(conn)

    assert result["archived_count"] == 2
    rows = conn.execute(
        "SELECT job_id, workspace_id, brand_id FROM public.automation_job_recovery_archive ORDER BY job_id"
    ).fetchall()
    assert rows == [
        ("pub_ws1", "ws-1", "brand-1"),
        ("pub_ws2", "ws-2", "brand-2"),
    ]


# ── Stale vs failed ───────────────────────────────────────────────────────


def test_failed_row_with_same_shape_is_untouched(conn):
    insert_job(conn, job_id="pub_failed", status="FAILED", last_error_code="WORKFLOW_FAILED")
    insert_checkpoint(conn, job_id="pub_failed")

    result = sweep(conn)

    assert result["archived_count"] == 0
    assert status_of(conn, "pub_failed") == "FAILED"
    assert archived_row(conn, "pub_failed") is None


def test_non_stale_statuses_are_untouched(conn):
    insert_job(conn, job_id="pub_running", status="RUNNING", last_error_code=None)
    insert_checkpoint(conn, job_id="pub_running")

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_running") == "RUNNING"


def test_deliberate_hold_code_is_untouched(conn):
    insert_job(conn, job_id="pub_fenced", last_error_code="LEGACY_PUBLISH_FENCED")
    insert_checkpoint(conn, job_id="pub_fenced")

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_fenced") == "STALE"


def test_retry_attempt_is_protected(conn):
    insert_job(conn, job_id="pub_retry", attempt_count=1)
    insert_checkpoint(conn, job_id="pub_retry")

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_retry") == "STALE"


def test_non_content_publish_workflow_is_untouched(conn):
    insert_job(conn, job_id="pub_manual", workflow_type="manual_publish")
    insert_checkpoint(conn, job_id="pub_manual")

    assert sweep(conn)["archived_count"] == 0
    assert status_of(conn, "pub_manual") == "STALE"


# ── Archive conflict ──────────────────────────────────────────────────────


def test_archive_conflict_keeps_the_live_row(conn):
    insert_job(conn, job_id="pub_conflict")
    insert_checkpoint(conn, job_id="pub_conflict")
    conn.execute(
        """
        INSERT INTO public.automation_job_recovery_archive (
            job_id, idempotency_key, workspace_id, brand_id, attempt_count, max_attempts,
            archived_job, archive_reason
        ) VALUES ('pub_conflict','key-pub_conflict','ws-1','brand-1',0,3,
                  '{"job_id":"pub_conflict"}'::jsonb,'preexisting')
        """
    )

    result = sweep(conn)

    assert result["archived_count"] == 0
    assert status_of(conn, "pub_conflict") == "STALE"


# ── Health and pagination ─────────────────────────────────────────────────


def test_sweep_drops_stale_backlog_below_the_degraded_threshold(conn):
    for index in range(9):
        job_id = f"pub_stale_{index}"
        insert_job(conn, job_id=job_id)
        insert_checkpoint(conn, job_id=job_id)

    assert stale_count(conn) == 9
    result = sweep(conn, batch_size=100)
    assert result["archived_count"] == 9
    assert stale_count(conn) == 0


def test_batch_limit_and_has_more(conn):
    for index in range(3):
        job_id = f"pub_page_{index}"
        insert_job(conn, job_id=job_id, updated_at=f"2026-12-20T00:0{index}:00+00:00")
        insert_checkpoint(conn, job_id=job_id)

    first = sweep(conn, batch_size=1)
    assert first["archived_count"] == 1
    assert first["has_more"] is True
    assert stale_count(conn) == 2


def test_service_role_is_required(conn):
    conn.execute("SET request.jwt.claims = '{\"role\":\"authenticated\"}'")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        sweep(conn)
