from pathlib import Path


def test_plan_revision_migration_serializes_revisions_and_mission_admissions():
    migration = Path("migrations/202_director_strategic_plan_revision.sql").read_text()
    assert "ADD COLUMN IF NOT EXISTS revision_number" in migration
    assert "revise_director_strategic_plan" in migration
    assert "current_plan.revision_number IS DISTINCT FROM p_expected_revision" in migration
    assert "FROM public.director_strategic_plans" in migration
    assert "FOR UPDATE" in migration
    assert "FROM public.director_mission_admissions" in migration
    assert "strategic_plan_already_admitted" in migration


def test_mission_admission_rejects_task_payload_from_prior_plan_revision():
    migration = Path("migrations/202_director_strategic_plan_revision.sql").read_text()
    assert "task_row->'payload'->>'condition_fingerprint'" in migration
    assert "strategic_plan_revision_version" in migration
    assert "current_plan.revision_number::TEXT" in migration
    assert "strategic_plan_not_admissible" in migration


def test_revision_rpc_is_service_role_only_and_preserves_advisory_authority():
    migration = Path("migrations/202_director_strategic_plan_revision.sql").read_text()
    assert "REVOKE ALL ON FUNCTION public.revise_director_strategic_plan" in migration
    assert "TO service_role" in migration
    assert "authority = 'none'" in migration
    assert "advisory_only = TRUE" in migration
    assert "execution_started = FALSE" in migration
    assert "tasks_created = FALSE" in migration


def test_revision_migration_defines_each_rpc_once_and_preserves_objective_identity():
    migration = Path("migrations/202_director_strategic_plan_revision.sql").read_text()
    assert migration.count("CREATE OR REPLACE FUNCTION public.revise_director_strategic_plan(") == 1
    assert migration.count("CREATE OR REPLACE FUNCTION public.stage_director_mission(") == 1
    assert "current_plan.objective_id IS DISTINCT FROM p_objective_id" in migration
    assert "COALESCE(task_row->'payload'->>'strategic_plan_revision_version', '0')" in migration
