"""Safety contract for abandoned pre-side-effect STALE-job reconciliation.

The recovery lane may terminalise a STALE scheduled job only when the durable
checkpoint proves the vanished worker never reached an external action. These
static assertions pin the SQL shape so a future edit cannot silently widen it
into a replay or a publish.
"""

import re
from pathlib import Path

MIGRATION = Path(
    "migrations/20261222090000_sweep_abandoned_pre_side_effect_stale_jobs.sql"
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


def test_only_stale_heartbeat_jobs_are_eligible():
    body = _body(_sql(), "sweep_abandoned_pre_side_effect_stale_jobs")
    for required in (
        "j.status = 'STALE'",
        "lower(COALESCE(j.source, '')) = 'scheduled'",
        "lower(COALESCE(j.workflow_type, '')) = 'content_publish'",
        "j.last_error_code = 'STALE_JOB'",
        "j.attempt_count = 0",
        "j.platform_post_id IS NULL",
    ):
        assert required in body, required


def test_stale_and_failed_are_not_conflated():
    body = _body(_sql(), "sweep_abandoned_pre_side_effect_stale_jobs")
    assert "status = 'FAILED'" not in body
    assert "FROM public.automation_jobs" in body
    # The only mutation targets are the checkpoint, the archive and the STALE row.
    assert "DELETE FROM public.automation_jobs" in body
    assert "DELETE FROM public.workflow_checkpoints" not in body
    assert "UPDATE public.automation_jobs" not in body
    assert "status = 'QUEUED'" not in body
    assert "status = 'RUNNING'" not in body
    assert "status = 'RETRY_PENDING'" not in body


def test_checkpoint_must_be_pre_external_action():
    body = _body(_sql(), "sweep_abandoned_pre_side_effect_stale_jobs")
    for required in (
        "c.status = 'in_progress'",
        "c.current_step_state = 'running'",
        "COALESCE(c.external_action_state, '{}'::jsonb) = '{}'::jsonb",
        "c.next_step <> 'publish'",
        "NOT (COALESCE(c.completed_steps, '[]'::jsonb) ? 'publish')",
        "NOT (COALESCE(c.step_outputs, '{}'::jsonb) ? 'publish')",
    ):
        assert required in body, required


def test_checkpoint_cursor_must_be_a_restorable_prefix():
    body = _body(_sql(), "sweep_abandoned_pre_side_effect_stale_jobs")
    for required in (
        "v_checkpoint.last_completed_index <> v_last_idx",
        "v_checkpoint.next_step_index <> v_last_idx + 1",
        "v_completed IS DISTINCT FROM v_step_order[1:v_last_idx + 1]",
        "v_checkpoint.next_step <> v_step_order[v_last_idx + 2]",
        "_checkpoint_restorable' = 'false'",
        "step_outputs_for_incomplete_step",
    ):
        assert required in body, required


def test_all_dispatch_surfaces_must_be_queryable_and_empty():
    body = _body(_sql(), "sweep_abandoned_pre_side_effect_stale_jobs")
    for required in (
        "v_has_evidence_surfaces",
        "evidence_surface_unavailable",
        "public.publish_outbox",
        "public.action_outbox",
        "public.external_execution_ledger",
        "p.automation_job_id = j.job_id",
        "a.parameters->>'automation_job_id' = j.job_id",
        "e.idempotency_key = j.idempotency_key",
        "IF NOT v_has_evidence_surfaces THEN",
    ):
        assert required in body, required


def test_publish_evidence_on_the_job_is_excluded():
    body = _body(_sql(), "sweep_abandoned_pre_side_effect_stale_jobs")
    for required in (
        "jsonb_typeof(j.result) = 'object'",
        "'publish_result'",
        "'publish_action'",
        "'platform_post_id'",
        "'action_execution_id'",
        "(publish|publishing|action_kernel|social_api)",
    ):
        assert required in body, required


def test_archive_preserves_evidence_and_fences_old_worker():
    body = _body(_sql(), "sweep_abandoned_pre_side_effect_stale_jobs")
    assert "to_jsonb(v_job)" in body
    assert "to_jsonb(v_checkpoint)" in body
    assert "abandoned_before_external_action_no_dispatch_evidence" in body
    assert "version = version + 1" in body
    assert "next_step = NULL" in body
    assert "current_step_state = 'failed'" in body
    assert "recovery_archived_pre_side_effect" in body
    assert "FOR UPDATE OF j SKIP LOCKED" in body
    assert "FOR UPDATE;" in body


def test_rpc_is_service_role_only():
    sql = _sql()
    signature = "sweep_abandoned_pre_side_effect_stale_jobs(INTEGER, TIMESTAMPTZ, TEXT)"
    assert f"REVOKE ALL ON FUNCTION public.{signature}" in sql
    assert f"GRANT EXECUTE ON FUNCTION public.{signature}" in sql
    assert "service_role_required" in sql


def test_rpc_is_bounded_and_paginated():
    body = _body(_sql(), "sweep_abandoned_pre_side_effect_stale_jobs")
    assert "p_after_updated_at TIMESTAMPTZ DEFAULT NULL" in body
    assert "p_after_id TEXT DEFAULT NULL" in body
    assert "(j.updated_at, j.id) > (p_after_updated_at, COALESCE(p_after_id, ''))" in body
    assert "'next_cursor'" in body
    assert "LIMIT v_limit" in body


def test_exactly_one_checkpoint_identity_is_enforced_under_lock():
    body = _body(_sql(), "sweep_abandoned_pre_side_effect_stale_jobs")
    # Ambiguity is resolved under lock: every identity-matching checkpoint is
    # locked, then counted, and anything other than exactly one is protected.
    assert "PERFORM 1" in body
    assert "SELECT count(*)" in body
    assert "INTO v_checkpoint_count" in body
    assert "IF v_checkpoint_count <> 1 THEN" in body
    assert "protected:checkpoint_ambiguous" in body
    # A single-row lookup must not mask duplicate matching checkpoints.
    assert "LIMIT 1" not in body
    assert "ORDER BY c.updated_at DESC" not in body


def test_checkpoint_identity_requires_exact_automation_job_pk():
    body = _body(_sql(), "sweep_abandoned_pre_side_effect_stale_jobs")
    # The authoritative checkpoint identity binds to the job by its exact
    # primary key. A NULL or empty automation_job_pk is a distinct, unmatched
    # identity: it must never be treated as a wildcard match for the job.
    assert "c.automation_job_pk IS NULL" not in body
    assert "c.automation_job_pk = ''" not in body
    # The exact match is enforced under lock in both the count and the
    # single-row revalidation, so a missing/empty/mismatched key is protected.
    assert "count(*) FILTER (WHERE c.automation_job_pk = v_job.id)" in body
    assert "AND c.automation_job_pk = v_job.id" in body
    assert "protected:checkpoint_pk_mismatch" in body
    # Candidate selection is deliberately coarse on the primary key so a job
    # whose only checkpoint has a missing/mismatched pk is still surfaced and
    # reported as protected rather than silently skipped.
    assert "c.automation_job_pk = j.id" not in body
