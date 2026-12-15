"""Static contract for autonomous job lifecycle health recovery."""

import re
from pathlib import Path

MIGRATION = Path(
    "migrations/20261215170000_autonomous_job_lifecycle_health_recovery.sql"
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


def test_expired_unstarted_jobs_require_complete_no_execution_proof():
    body = _body(_sql(), "sweep_expired_unstarted_scheduled_jobs")
    for required in (
        "status IN ('CREATED', 'QUEUED')",
        "source",
        "content_publish",
        "attempt_count, 0) = 0",
        "started_at IS NULL",
        "completed_at IS NULL",
        "decision_id IS NULL",
        "platform_post_id IS NULL",
        "result IS NULL",
        "scheduled_for <= now()",
        "workflow_checkpoints",
        "publish_outbox",
        "action_outbox",
        "external_execution_ledger",
        "FOR UPDATE OF j SKIP LOCKED",
        "INSERT INTO public.automation_job_recovery_archive",
        "DELETE FROM public.automation_jobs",
    ):
        assert required in body, required


def test_missing_evidence_surfaces_fail_closed():
    body = _body(_sql(), "sweep_expired_unstarted_scheduled_jobs")
    assert "v_has_evidence_surfaces" in body
    assert "evidence_surface_unavailable" in body
    assert "IF NOT v_has_evidence_surfaces THEN" in body


def test_active_worker_recovery_only_marks_expired_rows_stale():
    body = _body(_sql(), "mark_expired_active_automation_jobs_stale")
    assert "status IN ('RUNNING', 'GENERATING', 'VALIDATING', 'RENDERING', 'PUBLISHING')" in body
    assert "updated_at < now() - make_interval(mins => v_age)" in body
    assert "SET status = 'STALE'" in body
    assert "last_error_code = 'STALE_JOB'" in body
    assert "DELETE FROM" not in body
    assert "status = 'QUEUED'" not in body


def test_job_stats_separates_active_workers_from_stale_and_retry_backlog():
    body = _body(_sql(), "get_job_stats")
    assert "'status_counts'" in body
    assert "'active_jobs'" in body
    active_today = body.split("'active', COUNT(*) FILTER", 1)[1].split("FROM public.automation_jobs", 1)[0]
    active_count = body.split("'active_jobs'", 1)[1].split("FROM public.automation_jobs", 1)[0]
    age_query = body.split("'oldest_active_minutes'", 1)[1]
    for query in (active_today, active_count, age_query):
        assert "'STALE'" not in query
        assert "'RETRY_PENDING'" not in query
        assert "'PUBLISHING'" in query


def test_all_recovery_rpcs_are_service_role_only():
    sql = _sql()
    for name, signature in (
        ("sweep_expired_unstarted_scheduled_jobs", "INTEGER, INTEGER"),
        ("mark_expired_active_automation_jobs_stale", "INTEGER, INTEGER"),
    ):
        assert f"REVOKE ALL ON FUNCTION public.{name}({signature})" in sql
        assert f"GRANT EXECUTE ON FUNCTION public.{name}({signature})" in sql
