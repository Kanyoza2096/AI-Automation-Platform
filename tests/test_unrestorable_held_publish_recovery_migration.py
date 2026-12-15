"""Safety contract for stale, unrestorable publish checkpoint recovery."""

import re
from pathlib import Path

MIGRATION = Path(
    "migrations/20261215190000_reconcile_unrestorable_held_publish_jobs.sql"
)


def _body() -> str:
    sql = MIGRATION.read_text(encoding="utf-8")
    match = re.search(
        r"CREATE OR REPLACE FUNCTION public\\.sweep_unrestorable_held_publish_jobs\\(.*?\\n\\$\\$;",
        sql,
        re.S,
    )
    assert match, "reconciliation function not found"
    return match.group(0)


def test_only_stale_pending_publish_checkpoints_are_eligible():
    body = _body()
    for required in (
        "j.status = 'STALE'",
        "c.status = 'held'",
        "c.hold_code = 'external_action_evidence_unavailable'",
        "c.next_step = 'publish'",
        "c.current_step_state = 'pending'",
        "c.last_completed_step = 'render_image'",
        "external_action_state, '{}'::jsonb) = '{}'::jsonb",
        "completed_steps",
        "step_outputs",
        "_checkpoint_restorable' = 'false'",
        "media_bytes_not_persisted",
        "NOT (COALESCE(c.step_outputs, '{}'::jsonb) ? 'publish')",
    ):
        assert required in body, required


def test_all_dispatch_surfaces_must_be_queryable_and_empty():
    body = _body()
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


def test_archive_preserves_checkpoint_and_invalidates_old_worker_cas():
    body = _body()
    assert "to_jsonb(v_job)" in body
    assert "to_jsonb(v_checkpoint)" in body
    assert "version = version + 1" in body
    assert "next_step = NULL" in body
    assert "current_step_state = 'failed'" in body
    assert "recovery_archived_no_dispatch" in body
    assert "FOR UPDATE OF j SKIP LOCKED" in body
    assert "FOR UPDATE;" in body
    assert "DELETE FROM public.automation_jobs" in body


def test_recovery_rpc_is_service_role_only():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "REVOKE ALL ON FUNCTION public.sweep_unrestorable_held_publish_jobs(INTEGER)" in sql
    assert "GRANT EXECUTE ON FUNCTION public.sweep_unrestorable_held_publish_jobs(INTEGER)" in sql
