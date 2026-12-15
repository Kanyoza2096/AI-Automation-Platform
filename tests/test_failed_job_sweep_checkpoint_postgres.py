"""Disposable PostgreSQL contract for the checkpoint-safe failed-job sweep.

The sweep is the only code path that may remove a FAILED automation job, so its
transactional behaviour is verified against a real PostgreSQL server rather than a
mock. Skipped unless a disposable DSN is configured, e.g.::

    KDO_FAILED_JOB_SWEEP_TEST_POSTGRES_DSN=postgresql://postgres@localhost:5432/kdo_test
"""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from services.job_stats_service import JobStatsService

DSN = os.environ.get("KDO_FAILED_JOB_SWEEP_TEST_POSTGRES_DSN")
REPO = Path(__file__).resolve().parents[1]

# Applied in order; each is a real repository migration except the two evidence
# tables that 027/045 create together with Supabase-only RLS policies. Those two
# are created here with the columns the sweep reads (verified against the source
# migrations by tests/test_failed_job_sweep_migration.py).
PREREQUISITE_MIGRATIONS = (
    "migrations/009_automation_jobs.sql",
    "migrations/017_publish_outbox.sql",
    "migrations/018_external_side_effect_idempotency.sql",
    "migrations/021_phase1_publish_spine.sql",
    "migrations/20261121081943_bounded_failed_job_sweep.sql",
    "migrations/231_workflow_checkpoints.sql",
    "migrations/20261215130000_checkpoint_safe_failed_job_sweep.sql",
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
        pytest.skip("KDO_FAILED_JOB_SWEEP_TEST_POSTGRES_DSN is not configured")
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


# ── Fixtures builders ─────────────────────────────────────────────────────


def insert_job(
    conn,
    *,
    job_id,
    status="FAILED",
    source="scheduled",
    workflow_type="content_publish",
    attempt_count=1,
    max_attempts=3,
    last_error_code="WORKFLOW_FAILED",
    result=None,
    platform_post_id=None,
    workspace_id="ws-1",
    brand_id="brand-1",
    updated_at="2026-01-01T00:00:00+00:00",
):
    conn.execute(
        """
        INSERT INTO public.automation_jobs (
            id, job_id, idempotency_key, workspace_id, brand_id, workflow_type,
            source, status, attempt_count, max_attempts, last_error_code, last_error,
            result, platform_post_id, updated_at
        ) VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'failed',
            %s, %s, %s
        )
        """,
        (
            f"id_{job_id}",
            job_id,
            f"key-{job_id}",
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
    current_step_state="failed",
    step_order=("select_topic", "generate_content", "publish"),
    completed_steps=("select_topic",),
    last_completed_step="select_topic",
    last_completed_index=0,
    next_step="generate_content",
    next_step_index=1,
    step_outputs=None,
    external_action_state=None,
    checkpoint_version=1,
    version=2,
    attempt_count=1,
    hold_code=None,
    automation_job_pk=None,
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
            automation_job_pk if automation_job_pk is not None else f"id_{job_id}",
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
            idempotency_key,
        ),
    )


def sweep(conn, batch_size=25, after=None):
    if after:
        return conn.execute(
            "SELECT public.sweep_failed_automation_jobs(%s, %s, %s)",
            (batch_size, after["updated_at"], after["id"]),
        ).fetchone()[0]
    return conn.execute(
        "SELECT public.sweep_failed_automation_jobs(%s)", (batch_size,)
    ).fetchone()[0]


def status_of(conn, job_id):
    row = conn.execute(
        "SELECT status FROM public.automation_jobs WHERE job_id = %s", (job_id,)
    ).fetchone()
    return row[0] if row else None


def archived_row(conn, job_id):
    return conn.execute(
        """
        SELECT archive_reason_code, checkpoint_id, archived_job, archived_checkpoint
          FROM public.automation_job_recovery_archive
         WHERE job_id = %s
        """,
        (job_id,),
    ).fetchone()


def failed_count(conn):
    return conn.execute(
        "SELECT count(*) FROM public.automation_jobs WHERE status = 'FAILED'"
    ).fetchone()[0]


# ── Archive / remove ──────────────────────────────────────────────────────


def test_failed_row_without_checkpoint_is_archived_and_removed(conn):
    insert_job(conn, job_id="pub_a")

    result = sweep(conn)

    assert status_of(conn, "pub_a") is None
    reason, checkpoint_id, archived_job, archived_checkpoint = archived_row(conn, "pub_a")
    assert reason == "checkpoint_absent"
    assert checkpoint_id is None
    assert archived_checkpoint is None
    assert archived_job["job_id"] == "pub_a"
    assert archived_job["status"] == "FAILED"
    assert archived_job["idempotency_key"] == "key-pub_a"
    assert result["archived_count"] == 1
    assert result["requeued_count"] == 0
    assert result["reason_counts"]["archived:checkpoint_absent"] == 1


def test_archived_job_snapshot_is_immutable_evidence(conn):
    insert_job(conn, job_id="pub_a", result={"failed_steps": [{"step": "generate_content"}]})
    insert_checkpoint(conn, job_id="pub_a", completed_steps=("generate_content",))

    sweep(conn)
    reason, checkpoint_id, archived_job, archived_checkpoint = archived_row(conn, "pub_a")

    assert reason == "completed_steps_not_prefix"
    assert checkpoint_id == "chk_pub_a"
    assert archived_checkpoint["checkpoint_id"] == "chk_pub_a"
    assert archived_job["result"]["failed_steps"][0]["step"] == "generate_content"


# ── Exact-step resume ─────────────────────────────────────────────────────


def test_manual_job_with_exact_step_checkpoint_is_queued_not_restarted(conn):
    insert_job(conn, job_id="pub_manual", source="manual", workflow_type="manual_publish")
    insert_checkpoint(conn, job_id="pub_manual")

    result = sweep(conn)

    row = conn.execute(
        "SELECT status, attempt_count, last_error_code FROM public.automation_jobs WHERE job_id = 'pub_manual'"
    ).fetchone()
    assert row == ("QUEUED", 1, "CHECKPOINT_RESUME")
    # The checkpoint is preserved unchanged so the worker resumes at the same cursor.
    checkpoint = conn.execute(
        "SELECT status, next_step_index, next_step, version FROM public.workflow_checkpoints WHERE automation_job_id = 'pub_manual'"
    ).fetchone()
    assert checkpoint == ("in_progress", 1, "generate_content", 2)
    assert result["requeued"] == ["pub_manual"]
    assert result["reason_counts"]["queued:checkpoint_resume"] == 1
    assert archived_row(conn, "pub_manual") is None


def test_resume_requires_attempt_count_so_the_worker_uses_resume_mode(conn):
    insert_job(
        conn,
        job_id="pub_zero",
        source="manual",
        workflow_type="manual_publish",
        attempt_count=0,
    )
    insert_checkpoint(conn, job_id="pub_zero", attempt_count=0)

    result = sweep(conn)

    assert status_of(conn, "pub_zero") == "FAILED"
    assert archived_row(conn, "pub_zero") is None
    assert result["reason_counts"]["protected:job_attempt_count_missing"] == 1


def test_attempt_budget_exhaustion_archives_instead_of_requeueing(conn):
    insert_job(
        conn,
        job_id="pub_budget",
        source="manual",
        workflow_type="manual_publish",
        attempt_count=3,
        max_attempts=3,
    )
    insert_checkpoint(conn, job_id="pub_budget", attempt_count=3)

    sweep(conn)

    assert status_of(conn, "pub_budget") is None
    assert archived_row(conn, "pub_budget")[0] == "job_attempt_budget_exhausted"


def test_scheduled_checkpoint_is_preserved_because_no_claim_path_executes_it(conn):
    insert_job(conn, job_id="pub_sched")
    insert_checkpoint(conn, job_id="pub_sched")

    result = sweep(conn)

    assert status_of(conn, "pub_sched") == "FAILED"
    assert archived_row(conn, "pub_sched") is None
    assert result["protected_resume_without_claim_path"] == ["pub_sched"]
    assert result["requeued_count"] == 0


# ── Protected ambiguity ───────────────────────────────────────────────────


def test_uncertain_external_action_is_protected(conn):
    insert_job(conn, job_id="pub_e", source="manual", workflow_type="manual_publish")
    insert_checkpoint(
        conn,
        job_id="pub_e",
        status="held",
        hold_code="external_action_ambiguous",
        step_order=("select_topic", "publish"),
        next_step="publish",
        external_action_state={"publish": "uncertain"},
    )

    sweep(conn)

    assert status_of(conn, "pub_e") == "FAILED"
    assert archived_row(conn, "pub_e") is None


def test_handed_off_external_action_is_protected_even_for_a_valid_cursor(conn):
    insert_job(conn, job_id="pub_h", source="manual", workflow_type="manual_publish")
    insert_checkpoint(
        conn,
        job_id="pub_h",
        step_order=("select_topic", "publish", "record"),
        completed_steps=("select_topic",),
        last_completed_step="select_topic",
        last_completed_index=0,
        next_step="publish",
        next_step_index=1,
        external_action_state={"publish": "handed_off"},
    )

    sweep(conn)

    assert status_of(conn, "pub_h") == "FAILED"
    assert archived_row(conn, "pub_h") is None


def test_ambiguous_in_flight_step_is_protected(conn):
    insert_job(conn, job_id="pub_run", source="manual", workflow_type="manual_publish")
    insert_checkpoint(conn, job_id="pub_run", current_step_state="running")

    sweep(conn)

    assert status_of(conn, "pub_run") == "FAILED"
    assert archived_row(conn, "pub_run") is None


def test_publish_receipt_on_the_job_is_protected(conn):
    insert_job(conn, job_id="pub_p", result={"publish_result": {"platform_post_id": "x"}})

    sweep(conn)

    assert status_of(conn, "pub_p") == "FAILED"
    assert archived_row(conn, "pub_p") is None


def test_durable_outbox_evidence_blocks_resume(conn):
    insert_job(conn, job_id="pub_o", source="manual", workflow_type="manual_publish")
    insert_checkpoint(conn, job_id="pub_o")
    conn.execute(
        """
        INSERT INTO public.publish_outbox (id, workspace_id, decision_id, idempotency_key, automation_job_id)
        VALUES ('outbox-1', 'ws-1', 'd1', 'key-pub_o', 'pub_o')
        """
    )

    sweep(conn)

    assert status_of(conn, "pub_o") == "FAILED"
    assert archived_row(conn, "pub_o") is None


def test_confirmed_side_effect_on_a_completed_step_is_allowed(conn):
    """A confirmed action belongs to a step that is already durable and never replayed."""
    insert_job(conn, job_id="pub_confirmed", source="manual", workflow_type="manual_publish")
    insert_checkpoint(
        conn,
        job_id="pub_confirmed",
        step_order=("select_topic", "publish", "record_metrics"),
        completed_steps=("select_topic", "publish"),
        last_completed_step="publish",
        last_completed_index=1,
        next_step="record_metrics",
        next_step_index=2,
        external_action_state={"publish": "confirmed"},
    )

    sweep(conn)

    assert status_of(conn, "pub_confirmed") == "QUEUED"


# ── Identity / corruption ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "overrides, expected_reason",
    [
        # Tenant-scoped lookups never load a cross-workspace/brand checkpoint, so the
        # row is treated as having no usable checkpoint at all.
        ({"workspace_id": "ws-other"}, "checkpoint_absent"),
        ({"brand_id": "brand-other"}, "checkpoint_absent"),
        ({"automation_job_pk": "id_other"}, "automation_job_pk_mismatch"),
        ({"idempotency_key": "key-other"}, "idempotency_key_mismatch"),
        ({"current_step_state": "completed"}, "checkpoint_step_state_not_failed"),
        ({"next_step_index": 2, "next_step": "publish"}, "cursor_not_contiguous"),
        ({"last_completed_index": 2, "last_completed_step": "publish", "completed_steps": ["select_topic", "generate_content", "publish"], "next_step_index": 3, "next_step": None}, "checkpoint_cursor_at_end"),
        ({"completed_steps": ["generate_content"]}, "completed_steps_not_prefix"),
        ({"next_step": "publish"}, "next_step_mismatch"),
        ({"step_outputs": {"generate_content": {"output": {}}}}, "step_outputs_for_incomplete_step"),
        ({"external_action_state": {"unknown_step": "none"}}, "external_action_state_for_unknown_step"),
    ],
)
def test_structurally_invalid_checkpoint_is_archived(conn, overrides, expected_reason):
    insert_job(conn, job_id="pub_bad")
    insert_checkpoint(conn, job_id="pub_bad", **overrides)

    sweep(conn)

    if expected_reason == "idempotency_key_mismatch":
        # A contaminated identity is held, never deleted.
        assert status_of(conn, "pub_bad") == "FAILED"
        assert archived_row(conn, "pub_bad") is None
        return

    assert status_of(conn, "pub_bad") is None
    assert archived_row(conn, "pub_bad")[0] == expected_reason


@pytest.mark.parametrize(
    "overrides, expected_reason",
    [
        ({"checkpoint_version": 2}, "unsupported_checkpoint_version"),
        ({"status": "completed"}, "checkpoint_not_in_progress"),
        ({"status": "held", "hold_code": "external_action_ambiguous"}, "checkpoint_held"),
        ({"current_step_state": "running"}, "checkpoint_ambiguous_in_flight"),
    ],
)
def test_uncertain_checkpoint_state_is_protected(conn, overrides, expected_reason):
    insert_job(conn, job_id="pub_hold", source="manual", workflow_type="manual_publish")
    insert_checkpoint(conn, job_id="pub_hold", **overrides)

    result = sweep(conn)

    assert status_of(conn, "pub_hold") == "FAILED"
    assert archived_row(conn, "pub_hold") is None
    assert result["reason_counts"][f"protected:{expected_reason}"] == 1


def test_multiple_checkpoints_for_one_job_are_held(conn):
    insert_job(conn, job_id="pub_multi", source="manual", workflow_type="manual_publish")
    insert_checkpoint(conn, job_id="pub_multi", checkpoint_id="chk_a")
    insert_checkpoint(conn, job_id="pub_multi", checkpoint_id="chk_b", workflow_name="ArticlePublishWorkflow")

    result = sweep(conn)

    assert status_of(conn, "pub_multi") == "FAILED"
    assert archived_row(conn, "pub_multi") is None
    assert result["reason_counts"]["protected:checkpoint_ambiguous_multiple"] == 1


def test_archive_conflict_keeps_the_live_row(conn):
    insert_job(conn, job_id="pub_live")
    # Another archived job already owns this idempotency key.
    conn.execute(
        """
        INSERT INTO public.automation_job_recovery_archive (
            job_id, idempotency_key, attempt_count, max_attempts, archived_job
        ) VALUES ('pub_previous', 'key-pub_live', 1, 3, '{"job_id":"pub_previous"}'::jsonb)
        """
    )

    result = sweep(conn)

    assert status_of(conn, "pub_live") == "FAILED"
    assert result["archive_conflicts"] == ["pub_live"]
    assert result["reason_counts"]["protected:archive_conflict"] == 1


# ── Scope, pagination, concurrency ────────────────────────────────────────


def test_only_failed_rows_are_touched(conn):
    for job_id, status in (
        ("pub_created", "CREATED"),
        ("pub_queued", "QUEUED"),
        ("pub_stale", "STALE"),
        ("pub_published", "PUBLISHED"),
        ("pub_retry", "RETRY_PENDING"),
    ):
        insert_job(conn, job_id=job_id, status=status)
    insert_job(conn, job_id="pub_failed")

    sweep(conn)

    assert status_of(conn, "pub_created") == "CREATED"
    assert status_of(conn, "pub_queued") == "QUEUED"
    assert status_of(conn, "pub_stale") == "STALE"
    assert status_of(conn, "pub_published") == "PUBLISHED"
    assert status_of(conn, "pub_retry") == "RETRY_PENDING"
    assert status_of(conn, "pub_failed") is None


def test_batch_drain_processes_more_than_one_page_of_25(conn):
    for index in range(60):
        insert_job(conn, job_id=f"pub_{index:03d}", updated_at=f"2026-01-01T00:{index:02d}:00+00:00")

    first = sweep(conn, batch_size=25)
    assert first["scanned_count"] == 25
    assert first["archived_count"] == 25
    assert first["has_more"] is True
    cursor = first["next_cursor"]

    second = sweep(conn, batch_size=25, after=cursor)
    assert second["scanned_count"] == 25
    assert second["archived_count"] == 25
    assert second["has_more"] is True

    third = sweep(conn, batch_size=25, after=second["next_cursor"])
    assert third["scanned_count"] == 10
    assert third["archived_count"] == 10
    assert third["has_more"] is False
    assert failed_count(conn) == 0


def test_protected_prefix_does_not_starve_older_rows(conn):
    # 30 protected rows are older than the archivable row, so a naive
    # ORDER BY updated_at LIMIT n sweep would never reach it.
    for index in range(30):
        insert_job(
            conn,
            job_id=f"pub_protected_{index:02d}",
            result={"publish_result": {"platform_post_id": "x"}},
            updated_at=f"2026-01-01T00:{index:02d}:00+00:00",
        )
    insert_job(conn, job_id="pub_archivable", updated_at="2026-01-02T00:00:00+00:00")

    first = sweep(conn, batch_size=25)
    assert first["archived_count"] == 0
    assert first["has_more"] is True

    second = sweep(conn, batch_size=25, after=first["next_cursor"])
    assert second["archived_and_removed"] == ["pub_archivable"]
    assert second["has_more"] is False


def test_concurrent_sweepers_skip_locked_rows(conn):
    insert_job(conn, job_id="pub_locked", updated_at="2026-01-01T00:00:00+00:00")
    insert_job(conn, job_id="pub_free", updated_at="2026-01-01T00:01:00+00:00")

    with _connect() as other:
        other.execute("BEGIN")
        other.execute(
            "SELECT 1 FROM public.automation_jobs WHERE job_id = 'pub_locked' FOR UPDATE"
        )
        result = sweep(conn, batch_size=25)
        other.execute("ROLLBACK")

    assert result["archived_and_removed"] == ["pub_free"]
    assert status_of(conn, "pub_locked") == "FAILED"
    assert status_of(conn, "pub_free") is None


def test_second_sweeper_does_not_reprocess_an_archived_row(conn):
    insert_job(conn, job_id="pub_once")

    first = sweep(conn)
    second = sweep(conn)

    assert first["archived_count"] == 1
    assert second["archived_count"] == 0
    assert second["scanned_count"] == 0
    assert second["has_more"] is False


# ── Privileges and health ─────────────────────────────────────────────────


def test_anon_cannot_execute_the_sweep(conn):
    insert_job(conn, job_id="pub_a")

    with pytest.raises(psycopg.Error):
        conn.execute("SET ROLE anon")
        try:
            conn.execute("SELECT public.sweep_failed_automation_jobs(25)").fetchone()
        finally:
            conn.execute("RESET ROLE")

    assert status_of(conn, "pub_a") == "FAILED"


def test_sweep_clears_the_failed_backlog_below_the_degraded_threshold(conn):
    for index in range(JobStatsService.HEALTH_DEGRADED_FAILED + 5):
        insert_job(conn, job_id=f"pub_{index:03d}", updated_at=f"2026-01-01T00:{index:02d}:00+00:00")

    before = failed_count(conn)
    assert before >= JobStatsService.HEALTH_DEGRADED_FAILED

    sweep(conn)

    after = failed_count(conn)
    assert after < JobStatsService.HEALTH_DEGRADED_FAILED
    # The exact predicate the Job service health check uses (see
    # services/job_stats_service.py: health_check) is now below its threshold.
    assert after == 0
