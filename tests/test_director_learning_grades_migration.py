from pathlib import Path

MIGRATION = Path("migrations/243_director_ooda_learning_grades.sql")


def _sql() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def test_migration_exists_and_is_transactional():
    sql = _sql()
    assert "BEGIN;" in sql and "COMMIT;" in sql


def test_grades_table_never_holds_authority():
    sql = _sql()
    assert "(payload->>'verification_status') = 'not_verified'" in sql
    assert "(payload->>'grants_publish_authority') = 'false'" in sql


def test_table_is_locked_down():
    sql = _sql()
    assert "ENABLE ROW LEVEL SECURITY" in sql
    assert "FROM PUBLIC, anon, authenticated, service_role" in sql


def test_rpc_rejects_any_authority_claim():
    sql = _sql()
    assert "p_grade->>'verification_status' IS DISTINCT FROM 'not_verified'" in sql
    assert "p_grade->>'grants_publish_authority' IS DISTINCT FROM 'false'" in sql


def test_rpc_is_workspace_scoped():
    sql = _sql()
    assert "scope_type = 'workspace'" in sql
    assert "director_ooda_grade_mission_scope_not_found" in sql
    assert "director_ooda_grade_task_outside_mission" in sql


def test_rpc_is_idempotent_and_detects_replay_conflict():
    sql = _sql()
    assert "ON CONFLICT (workspace_id, cycle_id) DO NOTHING" in sql
    assert "director_ooda_grade_replay_conflict" in sql
