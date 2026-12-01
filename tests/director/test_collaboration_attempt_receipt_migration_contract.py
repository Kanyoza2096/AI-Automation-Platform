from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations" / "194_director_collaboration_attempt_receipts.sql"


def test_attempt_receipt_ledger_is_private_and_workspace_scoped():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "ALTER TABLE public.director_collaboration_attempt_receipts ENABLE ROW LEVEL SECURITY" in sql
    assert "FROM PUBLIC, anon, authenticated" in sql
    assert "GRANT SELECT, INSERT, UPDATE ON TABLE public.director_collaboration_attempt_receipts TO service_role" in sql
    assert "WHERE id = p_run_id" in sql
    assert "AND workspace_id = p_workspace_id" in sql
    assert "FOR UPDATE" in sql


def test_receipt_rpcs_are_invoker_scoped_not_definer_authority():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.count("SECURITY INVOKER") == 3
    assert "SECURITY DEFINER" not in sql
    assert "TO service_role" in sql
    assert "FROM PUBLIC, anon, authenticated" in sql


def test_recovery_lookup_cannot_create_a_missing_attempt():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "p_allow_create BOOLEAN DEFAULT TRUE" in sql
    assert "IF p_allow_create THEN" in sql
    assert "RAISE EXCEPTION 'director_collaboration_attempt_not_found'" in sql


def test_receipt_state_machine_never_transitions_unknown_back_to_dispatching():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "state IN ('dispatching', 'result_persisted', 'outcome_unknown')" in sql
    assert "AND state = 'dispatching'" in sql
    assert "SET state = 'outcome_unknown'" in sql
    assert "SET state = 'result_persisted'" in sql
    assert "SET state = 'dispatching'" not in sql


def test_provider_result_is_bounded_and_fingerprint_bound():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "octet_length(result_payload::TEXT) <= 180000" in sql
    assert "result_fingerprint" in sql
    assert "director_collaboration_attempt_result_conflict" in sql
    assert "director_collaboration_attempt_idempotency_conflict" in sql


def test_attempt_run_foreign_key_has_leading_index():
    sql = (ROOT / "migrations" / "195_director_collaboration_attempt_run_fk_index.sql").read_text(encoding="utf-8")
    assert "ON public.director_collaboration_attempt_receipts (run_id, workspace_id)" in sql


def test_attempt_receipt_transition_guard_is_invoker_and_terminal_immutable():
    sql = (ROOT / "migrations" / "196_director_collaboration_attempt_receipt_transition_guard.sql").read_text(encoding="utf-8")
    assert "SECURITY INVOKER" in sql
    assert "OLD.state <> 'dispatching'" in sql
    assert "NEW.state NOT IN ('result_persisted', 'outcome_unknown')" in sql
    assert "director_collaboration_attempt_terminal_immutable" in sql
    assert "director_collaboration_attempt_delete_forbidden" in sql
