from pathlib import Path


def test_scheduled_claim_migration_has_atomic_claim_and_outbox_aware_recovery():
    sql = Path("migrations/109_v70_8_scheduled_post_claim_reconciliation.sql").read_text()
    assert "claim_scheduled_post" in sql
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "s.outbox_id IS NOT NULL THEN 'outbox_pending'" in sql
    assert "status = 'processing'" in sql
    assert "lease_expires_at" in sql


def test_scheduled_posts_queue_is_flag_gated_and_uses_identity_bound_director_intake():
    src = Path("scheduler/brand_scheduler.py").read_text()
    start = src.index("    def _check_scheduled_posts(self) -> None:")
    end = src.index("    def _get_or_create_automation_job(", start)
    method = src[start:end]
    assert "KDO_DIRECTOR_SCHEDULED_POST_INTAKE_ENABLED" in method
    assert '"list_due_scheduled_posts_for_director"' in method
    assert '"claim_scheduled_post_for_director"' in method
    assert '"recover_scheduled_post_claims"' not in method
    assert 'rpc("claim_scheduled_post"' not in method
    assert "scheduled_post_director_intake_disabled" in method
    assert "_trigger_workflow" not in method
    assert "scheduled_post_id=source_id" in method


def test_scheduled_publish_uses_stable_idempotency_identity():
    src = Path("workflows/post_workflow.py").read_text()
    assert 'f"scheduled:{context.get(\'scheduled_post_id\')}"' in src
    assert 'idempotency_key=' in src


def test_scheduled_finalizer_handles_director_pending_and_confirms_outbox_identity():
    src = Path("core/publish_outbox.py").read_text()
    assert '"director_pending"' in src
    assert 'update = {"status": status, "outbox_id": item.id}' in src
    assert 'outbox_id.is.null,outbox_id.eq.' in src
    assert 'reconciliation_required' in src
