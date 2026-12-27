from pathlib import Path


MIGRATION = Path("migrations/20261227170000_scheduled_post_director_atomic_intake.sql")


def test_scheduled_post_director_claim_is_workspace_brand_bound_and_fail_closed():
    sql = MIGRATION.read_text()
    assert "claim_scheduled_post_for_director" in sql
    assert "v_workspace TEXT := NULLIF(btrim(p_workspace_id), '')" in sql
    assert "v_brand TEXT := NULLIF(btrim(p_brand_id), '')" in sql
    assert "s.workspace_id = v_workspace" in sql
    assert "s.brand_id = v_brand" in sql
    assert "b.workspace_id::text = s.workspace_id" in sql
    assert "lower(COALESCE(b.status::text, '')) = 'active'" in sql
    assert "s.status = 'queued'" in sql
    assert sql.count("s.outbox_id IS NULL") >= 2
    assert "FROM PUBLIC, anon, authenticated" in sql
    assert "TO service_role" in sql


def test_scheduled_post_inbox_receipt_and_source_transition_share_one_transaction():
    sql = MIGRATION.read_text()
    assert "record_director_scheduled_mission_request(p_request)" in sql
    assert "record_director_scheduled_post_mission_request" in sql
    assert "v_post.lease_token IS DISTINCT FROM p_lease_token" in sql
    assert "v_post.caption IS DISTINCT FROM v_caption" in sql
    assert "v_post.scheduled_for IS DISTINCT FROM v_scheduled_for" in sql
    assert "status = 'director_pending'" in sql
    assert "director_request_id = v_request_id" in sql
    assert "RAISE EXCEPTION 'scheduled_post_claim_lease_invalid'" in sql
    assert "RAISE EXCEPTION 'scheduled_post_source_identity_conflict'" in sql
    assert "RAISE EXCEPTION 'scheduled_post_source_row_missing'" in sql
    assert "RAISE EXCEPTION 'scheduled_post_replay_identity_conflict'" in sql


def test_scheduled_post_director_rpc_is_service_role_only():
    sql = MIGRATION.read_text()
    assert "REVOKE ALL ON FUNCTION public.claim_scheduled_post_for_director" in sql
    assert "REVOKE ALL ON FUNCTION public.record_director_scheduled_post_mission_request" in sql
    assert "GRANT EXECUTE ON FUNCTION public.claim_scheduled_post_for_director" in sql
    assert "GRANT EXECUTE ON FUNCTION public.record_director_scheduled_post_mission_request" in sql


def test_scheduled_post_identity_failures_are_in_the_durable_hold_allowlist():
    sql = MIGRATION.read_text()
    assert "DROP CONSTRAINT IF EXISTS director_scheduled_mission_intake_holds_reason_code_check" in sql
    assert "ADD CONSTRAINT director_scheduled_mission_intake_holds_reason_code_check" in sql
    for reason in (
        "scheduled_post_source_or_lease_invalid",
        "scheduled_post_source_identity_invalid",
        "scheduled_post_source_timestamp_invalid",
        "scheduled_post_request_identity_invalid",
        "scheduled_post_source_row_missing",
        "scheduled_post_source_identity_conflict",
        "scheduled_post_replay_identity_conflict",
    ):
        assert sql.count(f"'{reason}'") >= 2
    assert "CREATE OR REPLACE FUNCTION public.record_director_scheduled_mission_intake_hold" in sql


def test_scheduled_post_recovery_rpc_is_service_role_only_and_scope_bound():
    sql = MIGRATION.read_text()
    assert "recover_scheduled_post_director_claims" in sql
    assert "s.workspace_id = v_workspace" in sql
    assert "s.brand_id = v_brand" in sql
    assert "FOR UPDATE OF s SKIP LOCKED" in sql
    assert "REVOKE ALL ON FUNCTION public.recover_scheduled_post_director_claims" in sql
    assert "GRANT EXECUTE ON FUNCTION public.recover_scheduled_post_director_claims" in sql


def test_due_candidate_listing_is_bounded_scoped_and_service_role_only():
    sql = MIGRATION.read_text()
    assert "list_due_scheduled_posts_for_director" in sql
    assert "PERFORM public.recover_scheduled_post_director_claims(v_workspace, v_brand, 5)" in sql
    assert "s.workspace_id = v_workspace" in sql
    assert "s.brand_id = v_brand" in sql
    assert "NULLIF(btrim(s.caption), '') IS NOT NULL" in sql
    assert "LIMIT GREATEST(1, LEAST(COALESCE(p_limit, 5), 50))" in sql
    assert "REVOKE ALL ON FUNCTION public.list_due_scheduled_posts_for_director" in sql
    assert "GRANT EXECUTE ON FUNCTION public.list_due_scheduled_posts_for_director" in sql


def test_permanent_source_conflicts_quarantine_the_exact_queue_row():
    sql = MIGRATION.read_text()
    assert "status = 'held_for_reconciliation'" in sql
    assert "error = p_reason_code" in sql
    assert "s.workspace_id = v_workspace" in sql
    assert "s.brand_id = v_brand" in sql
    assert "s.outbox_id IS NULL" in sql
    assert "lease_token = NULL" in sql
    assert "lease_expires_at = NULL" in sql
