"""Static contract for the checkpoint-safe failed-job sweep migration."""

import re
from pathlib import Path

MIGRATION = Path(
    "migrations/20261215130000_checkpoint_safe_failed_job_sweep.sql"
)


def _sql() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def _function_body(sql: str, name: str) -> str:
    """Return the text of one CREATE OR REPLACE FUNCTION block."""
    match = re.search(
        rf"CREATE OR REPLACE FUNCTION public\.{name}\(.*?\n\$\$;",
        sql,
        re.S,
    )
    assert match, f"function {name} not found"
    return match.group(0)


def test_sweep_replaces_the_requeue_definition():
    sql = _sql()
    # The old single-argument definition would contradict the operator policy, so it
    # must be dropped rather than left as an overload.
    assert "DROP FUNCTION IF EXISTS public.sweep_failed_automation_jobs(INTEGER);" in sql
    assert "p_after_updated_at TIMESTAMPTZ DEFAULT NULL" in sql
    assert "p_after_id TEXT DEFAULT NULL" in sql


def test_sweep_never_requeues_without_checkpoint_proof():
    body = _function_body(_sql(), "sweep_failed_automation_jobs")
    # Exactly one status write, and it is guarded by the resume proof.
    assert body.count("status = 'QUEUED'") == 1
    assert "IF v_block_reason IS NULL THEN" in body
    assert "failed_job_checkpoint_resume_block_reason(" in body
    # No attempt-count based retry ladder survives.
    assert "attempt_count >= 3" not in body
    assert "attempt_count < 3" not in body


def test_sweep_archives_and_removes_in_one_transaction():
    body = _function_body(_sql(), "sweep_failed_automation_jobs")
    assert "INSERT INTO public.automation_job_recovery_archive" in body
    assert "DELETE FROM public.automation_jobs" in body
    assert "to_jsonb(v_job)" in body
    assert "archived_checkpoint" in body
    assert "archive_reason_code" in body
    assert "ON CONFLICT (job_id) DO NOTHING" in body
    assert "EXCEPTION WHEN unique_violation" in body


def test_sweep_preserves_publish_and_action_evidence():
    body = _function_body(_sql(), "sweep_failed_automation_jobs")
    assert "STALE_JOB" in body
    assert "platform_post_id" in body
    assert "publish_result" in body
    assert "publish_action" in body
    assert "action_execution_id" in body
    assert "decision_authorization_invalid" in body
    assert "step->'detail'->>'raw_status'" in body
    assert "protected_for_publish_reconciliation" in body


def test_sweep_is_bounded_and_paginated():
    body = _function_body(_sql(), "sweep_failed_automation_jobs")
    assert "FOR UPDATE SKIP LOCKED" in body
    assert "LIMIT v_limit" in body
    assert "ORDER BY updated_at ASC, id ASC" in body
    assert "(updated_at, id) > (p_after_updated_at, COALESCE(p_after_id, ''))" in body
    assert "GREATEST(1, LEAST(COALESCE(p_batch_size, 25), 100))" in body
    assert "'has_more', v_has_more" in body
    assert "'next_cursor'" in body
    assert "'scanned_count', v_scanned" in body
    assert "'reason_counts', v_reasons" in body


def test_sweep_keeps_service_role_only_execution():
    sql = _sql()
    assert "auth.jwt() ->> 'role'" in sql
    assert "service_role_required" in sql
    assert "SECURITY DEFINER" in sql
    assert "REVOKE ALL ON FUNCTION public.sweep_failed_automation_jobs(INTEGER, TIMESTAMPTZ, TEXT)" in sql
    assert "GRANT EXECUTE ON FUNCTION public.sweep_failed_automation_jobs(INTEGER, TIMESTAMPTZ, TEXT)" in sql
    assert "REVOKE ALL ON FUNCTION public.failed_job_checkpoint_resume_block_reason(JSONB, JSONB)" in sql


def test_checkpoint_proof_requires_exact_step_resume_evidence():
    body = _function_body(_sql(), "failed_job_checkpoint_resume_block_reason")
    for required in (
        "automation_job_id_mismatch",
        "workspace_id_mismatch",
        "brand_id_mismatch",
        "automation_job_pk_mismatch",
        "unsupported_checkpoint_version",
        "checkpoint_held",
        "checkpoint_ambiguous_in_flight",
        "checkpoint_step_state_not_failed",
        "cursor_not_contiguous",
        "completed_steps_not_prefix",
        "next_step_mismatch",
        "step_outputs_for_incomplete_step",
        "external_action_state_for_unknown_step",
        "checkpoint_not_restorable",
        "external_action_ambiguous",
        "external_action_evidence_present",
        "job_attempt_count_missing",
        "job_attempt_budget_exhausted",
    ):
        assert required in body, required

    # Ambiguity is evaluated before any archive-eligible structural failure.
    assert body.index("external_action_ambiguous") < body.index("automation_job_id_mismatch")
    assert body.index("external_action_evidence_present") < body.index("unsupported_checkpoint_version")

    # A step may only be re-executed when the durable state proves no side effect.
    assert "NOT IN ('none', 'failed_not_executed')" in body
    # Confirmed side effects are tolerated only for steps that are already complete.
    assert "e.name = ANY (v_completed)" in body


def test_archive_table_gains_checkpoint_audit_columns():
    sql = _sql()
    assert "ADD COLUMN IF NOT EXISTS archive_reason_code TEXT" in sql
    assert "ADD COLUMN IF NOT EXISTS archived_checkpoint JSONB" in sql
    assert "ADD COLUMN IF NOT EXISTS checkpoint_id TEXT" in sql
