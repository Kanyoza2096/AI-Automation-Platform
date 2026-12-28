from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations" / "197_director_persistent_supervisor_state.sql"


def test_supervisor_relations_are_private_and_rls_enabled():
    sql = MIGRATION.read_text(encoding="utf-8")
    for table in (
        "director_supervisors",
        "director_supervisor_cycles",
        "director_supervisor_cycle_transitions",
        "director_supervisor_observation_receipts",
        "director_supervisor_checkpoints",
        "director_supervisor_assessments",
    ):
        assert f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY" in sql
        assert f"REVOKE ALL ON TABLE public.{table} FROM PUBLIC, anon, authenticated, service_role" in sql
        assert f"GRANT SELECT ON TABLE public.{table} TO service_role" in sql


def test_supervisor_rpc_surface_is_narrow_and_service_role_only():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.count("SECURITY DEFINER") == 4
    assert sql.count("SET search_path = pg_catalog, public, pg_temp") == 4
    assert "GRANT EXECUTE ON FUNCTION public.reserve_director_supervisor_cycle" in sql
    assert "GRANT EXECUTE ON FUNCTION public.commit_director_supervisor_cycle" in sql
    assert "GRANT EXECUTE ON FUNCTION public.mark_director_supervisor_cycle_unknown" in sql
    assert "GRANT EXECUTE ON FUNCTION public.reconcile_director_supervisor_unknown_cycle" in sql
    assert "FROM PUBLIC, anon, authenticated" in sql


def test_cycle_reservation_is_idempotent_and_uses_compare_and_swap():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "director_supervisor_cycle_idempotency_conflict" in sql
    assert "supervisor_row.version <> p_expected_version" in sql
    assert "FOR UPDATE" in sql
    assert "supervisor_cycle_already_running" in sql


def test_commit_is_atomic_and_binds_exact_receipt_set_to_checkpoint():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "jsonb_to_recordset(p_receipts)" in sql
    assert "director_supervisor_checkpoint_receipt_set_mismatch" in sql
    assert "extensions.digest(" in sql
    assert "director_supervisor_checkpoint_evidence_digest_mismatch" in sql
    assert "director_supervisor_checkpoints" in sql
    assert "director_supervisor_assessments" in sql
    assert "SET status = 'committed', finished_at = NOW()" in sql
    assert "SET version = next_version, status = p_assessment_status" in sql


def test_workspace_and_platform_source_scopes_are_not_conflated():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "source_scope_type" in sql
    assert "source_workspace_id IS NOT NULL AND source_workspace_id = source_scope_id" in sql
    assert "source_scope_type = 'platform' AND source_scope_id = 'platform' AND source_workspace_id IS NULL" in sql


def test_assessment_is_forced_to_advisory_authority():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "CHECK (authority = 'advisory')" in sql
    assert "jsonb_build_object('authority', 'advisory', 'grants_execution_authority', false)" in sql


def test_unknown_cycle_is_terminal_and_never_replayed_by_reservation():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "status = 'outcome_unknown'" in sql
    assert "director_supervisor_cycle_not_running" in sql
    assert "status <> 'running'" in sql



def test_supervisor_latest_cycle_and_checkpoint_pointers_are_scope_bound():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "director_supervisors_last_cycle_fk" in sql
    assert "director_supervisors_latest_checkpoint_fk" in sql
    assert "FOREIGN KEY (last_cycle_id, supervisor_id, scope_type, scope_id)" in sql
    assert "FOREIGN KEY (latest_checkpoint_id, supervisor_id, scope_type, scope_id)" in sql

def test_workspace_supervisor_source_scope_cannot_cross_tenants():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "director_supervisor_receipts_source_access_scope" in sql
    assert "(scope_type = 'platform' AND source_scope_type = 'platform')" in sql
    assert "source_scope_type = 'workspace' AND source_scope_id = scope_id" in sql

def test_unknown_cycle_operator_reconciliation_is_evidence_bound_and_idempotent():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "reconcile_director_supervisor_unknown_cycle" in sql
    assert "p_evidence_refs JSONB" in sql
    assert "reconciliation_evidence_refs" in sql
    assert "director_supervisor_reconciliation_idempotency_conflict" in sql
    assert "director_supervisor_reconciliation_version_conflict" in sql
    assert "director_supervisor_reconciliation_partial_commit_artifacts" in sql
    assert "pg_advisory_xact_lock(hashtextextended(transition_key, 0))" in sql


def test_receipt_primary_key_is_scoped_to_supervision_cycle():
    sql = (ROOT / "migrations" / "199_director_supervisor_cycle_scoped_receipts.sql").read_text(encoding="utf-8")
    assert "DROP CONSTRAINT IF EXISTS director_supervisor_observation_receipts_pkey" in sql
    assert "DROP CONSTRAINT IF EXISTS director_supervisor_receipts_cycle_id_unique" in sql
    assert "PRIMARY KEY (cycle_id, receipt_id)" in sql
