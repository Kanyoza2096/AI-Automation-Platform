"""Safety contract for the PK-aware lifecycle recovery evidence migration.

The Director publish handoff records ``automation_jobs.id`` (primary key) on the
durable outbox rows, but the historical sweep/recovery evidence predicates only
matched the public ``automation_jobs.job_id``. A PK-bound hand-off row was
therefore invisible to the "does this job already have evidence?" checks.

These static assertions pin the additive migration so it cannot drift into a
schema change, a data mutation, or a widened lifecycle filter. The migration is
proposed for review and is not applied by the test suite.
"""

import re
from pathlib import Path

MIGRATION = Path(
    "migrations/20261222120000_pk_aware_lifecycle_recovery_evidence.sql"
)

FUNCTIONS = (
    "failed_job_checkpoint_resume_block_reason",
    "sweep_expired_unstarted_scheduled_jobs",
    "sweep_unrestorable_held_publish_jobs",
    "sweep_abandoned_pre_side_effect_stale_jobs",
)


def _sql() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def _body(sql: str, name: str) -> str:
    match = re.search(
        rf"CREATE OR REPLACE FUNCTION public\.{name}\(.*?\n\$\$;",
        sql,
        re.S,
    )
    assert match, f"function {name} not found"
    return match.group(0)


def test_migration_is_additive_only():
    # Function bodies legitimately mutate the archive when invoked. The
    # migration script itself must only replace functions and re-grant access.
    script = re.sub(
        r"CREATE OR REPLACE FUNCTION public\.\w+\(.*?\n\$\$;", "", _sql(), flags=re.S
    )
    for forbidden in (
        "ALTER TABLE",
        "DROP TABLE",
        "DROP FUNCTION",
        "CREATE TABLE",
        "INSERT INTO",
        "UPDATE public.automation_jobs",
        "DELETE FROM",
        "TRUNCATE",
    ):
        assert forbidden not in script, forbidden


def test_every_affected_function_is_recreated():
    sql = _sql()
    for name in FUNCTIONS:
        assert f"CREATE OR REPLACE FUNCTION public.{name}(" in sql, name


def test_publish_outbox_evidence_matches_primary_key_and_public_id():
    sql = _sql()
    # The job-row variables used across the four functions.
    assert "o.automation_job_id IN (p_job->>'job_id', p_job->>'id')" in sql
    assert "p.automation_job_id IN (j.job_id, j.id)" in sql
    assert "p.automation_job_id IN (v_job.job_id, v_job.id)" in sql


def test_action_outbox_evidence_matches_primary_key_and_public_id():
    sql = _sql()
    assert "a.parameters->>'automation_job_id' IN (j.job_id, j.id)" in sql
    assert "a.parameters->>'automation_job_id' IN (v_job.job_id, v_job.id)" in sql


def test_lifecycle_filters_are_unchanged():
    sql = _sql()
    # The migration must not add DELEGATED to any sweep eligibility filter.
    for body_name in FUNCTIONS:
        body = _body(sql, body_name)
        assert "'DELEGATED'" not in body, body_name
    expired = _body(sql, "sweep_expired_unstarted_scheduled_jobs")
    assert "j.status IN ('CREATED', 'QUEUED')" in expired
    abandoned = _body(sql, "sweep_abandoned_pre_side_effect_stale_jobs")
    assert "j.status = 'STALE'" in abandoned


def test_service_role_grants_are_preserved():
    sql = _sql()
    for signature in (
        "public.failed_job_checkpoint_resume_block_reason(JSONB, JSONB)",
        "public.sweep_expired_unstarted_scheduled_jobs(INTEGER, INTEGER)",
        "public.sweep_unrestorable_held_publish_jobs(INTEGER)",
        "public.sweep_abandoned_pre_side_effect_stale_jobs(INTEGER, TIMESTAMPTZ, TEXT)",
    ):
        assert f"GRANT EXECUTE ON FUNCTION {signature}" in sql, signature
        assert f"REVOKE ALL ON FUNCTION {signature}" in sql, signature
