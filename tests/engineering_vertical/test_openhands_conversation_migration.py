"""Migration 243 contract tests for the OpenHands conversation-link table.

Static assertions always run. The live PostgreSQL assertions are opt-in through
``KDO_ENGINEERING_TEST_POSTGRES_DSN`` where the migration has been applied.
"""
from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

import pytest

MIGRATION = Path("migrations/243_kdo_engineering_openhands_conversations.sql")
PG_DSN = os.getenv("KDO_ENGINEERING_TEST_POSTGRES_DSN")
TABLE = "public.kdo_engineering_openhands_conversations"
BASE_REVISION = "b" * 40
START_TASK_ID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(scope="module")
def sql() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def test_migration_exists_and_is_numbered_after_242(sql):
    assert MIGRATION.is_file()
    assert int(MIGRATION.name.split("_", 1)[0]) == 243


def test_table_is_keyed_by_tenant_workspace_and_task(sql):
    assert f"CREATE TABLE IF NOT EXISTS {TABLE}" in sql
    assert "PRIMARY KEY (tenant_id, workspace_id, task_id)" in sql
    # The provider publishes no idempotency contract, so KDO's key is the task.
    assert "openhands_conversation_link" not in sql  # no duplicate bookkeeping table


def test_table_binds_to_the_persisted_task_scope(sql):
    assert "FOREIGN KEY (tenant_id, workspace_id, task_id)" in sql
    assert "REFERENCES public.kdo_engineering_tasks (tenant_id, workspace_id, task_id)" in sql
    assert "ON DELETE RESTRICT" in sql


def test_plan_digest_base_revision_and_provider_are_constrained(sql):
    assert "CHECK (plan_digest ~ '^[0-9a-f]{64}$')" in sql
    assert "CHECK (base_revision ~ '^[0-9a-f]{40,64}$')" in sql
    assert "CHECK (provider = 'openhands_cloud')" in sql
    assert "CHECK (task_revision >= 1)" in sql


def test_migration_contains_no_credential_or_authority_columns(sql):
    create_statement = sql.split("CREATE TABLE IF NOT EXISTS", 1)[1].split(");", 1)[0]
    columns = {
        line.strip().split(" ", 1)[0].lower()
        for line in create_statement.splitlines()
        if line.strip() and not line.strip().startswith(("CONSTRAINT", "CHECK", "PRIMARY", "FOREIGN"))
    }
    for forbidden in ("api_key", "token", "secret", "credential", "session_key", "prompt"):
        assert not any(forbidden in column for column in columns), forbidden
    for authority in ("authoritative", "verification_status", "publish_authorized", "approved"):
        assert authority not in columns


def test_table_is_service_role_only_and_rls_enabled(sql):
    assert f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY;" in sql
    assert "REVOKE ALL ON TABLE public.kdo_engineering_openhands_conversations" in sql
    assert "FROM PUBLIC, anon, authenticated;" in sql
    assert "GRANT SELECT, INSERT, UPDATE ON TABLE public.kdo_engineering_openhands_conversations" in sql
    assert "TO service_role;" in sql
    assert "DELETE" not in sql.split("GRANT", 1)[1].split(";", 1)[0]


def test_migration_documents_its_rollback(sql):
    assert "-- Rollback:" in sql
    assert f"-- DROP TABLE IF EXISTS {TABLE};" in sql


pg_only = pytest.mark.skipif(
    not PG_DSN, reason="requires disposable PostgreSQL integration database"
)


@pg_only
def test_live_table_privileges_match_the_contract():
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(PG_DSN) as conn:
        row = conn.execute(
            """SELECT c.relrowsecurity,
                      has_table_privilege('service_role', %s, 'SELECT'),
                      has_table_privilege('service_role', %s, 'INSERT'),
                      has_table_privilege('service_role', %s, 'UPDATE'),
                      has_table_privilege('service_role', %s, 'DELETE'),
                      has_table_privilege('anon', %s, 'SELECT'),
                      has_table_privilege('authenticated', %s, 'INSERT')
               FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE n.nspname = 'public' AND c.relname = 'kdo_engineering_openhands_conversations'""",
            (TABLE, TABLE, TABLE, TABLE, TABLE, TABLE),
        ).fetchone()
    assert row == (True, True, True, True, False, False, False)


@pg_only
def test_live_constraints_reject_bad_digest_unknown_task_and_duplicates():
    psycopg = pytest.importorskip("psycopg")
    suffix = uuid.uuid4().hex
    tenant = f"oh-mig-tenant-{suffix}"
    workspace = f"oh-mig-workspace-{suffix}"
    task_id = f"oh-mig-task-{suffix}"
    connect = lambda: psycopg.connect(PG_DSN)
    with connect() as conn:
        conn.execute(
            """INSERT INTO public.kdo_engineering_tasks
               (task_id, tenant_id, workspace_id, objective, acceptance_criteria,
                idempotency_key, status, revision, metadata, evidence, fingerprint)
               VALUES (%s,%s,%s,'migration test','["tests pass"]'::jsonb,%s,
                       'planned',3,'{}'::jsonb,'{}'::jsonb,%s)""",
            (task_id, tenant, workspace, f"idem-{suffix}", "f" * 64),
        )
        conn.commit()
    insert = """INSERT INTO public.kdo_engineering_openhands_conversations
        (tenant_id, workspace_id, task_id, task_revision, plan_digest,
         repository_full_name, base_revision, start_task_id, start_task_status)
        VALUES (%s,%s,%s,3,%s,'Kanyoza2096/AI-Automation-Platform',%s,%s,'WORKING')"""
    try:
        with connect() as conn:
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(insert, (tenant, workspace, task_id, "not-a-digest", BASE_REVISION, START_TASK_ID))
        with connect() as conn:
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                conn.execute(
                    insert, (tenant, workspace, "no-such-task", "a" * 64, BASE_REVISION, START_TASK_ID)
                )
        with connect() as conn:
            conn.execute(insert, (tenant, workspace, task_id, "a" * 64, BASE_REVISION, START_TASK_ID))
            conn.commit()
        with connect() as conn:
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(insert, (tenant, workspace, task_id, "a" * 64, BASE_REVISION, START_TASK_ID))
    finally:
        with connect() as conn:
            conn.execute(
                f"DELETE FROM {TABLE} WHERE tenant_id=%s AND workspace_id=%s",
                (tenant, workspace),
            )
            conn.execute(
                "DELETE FROM public.kdo_engineering_tasks WHERE tenant_id=%s AND workspace_id=%s",
                (tenant, workspace),
            )
            conn.commit()


@pg_only
def test_live_table_has_no_credential_columns():
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(PG_DSN) as conn:
        columns = [
            row[0]
            for row in conn.execute(
                """SELECT column_name FROM information_schema.columns
                   WHERE table_schema='public'
                     AND table_name='kdo_engineering_openhands_conversations'"""
            ).fetchall()
        ]
    assert columns
    joined = " ".join(columns).lower()
    for forbidden in ("key", "token", "secret", "credential", "prompt", "password"):
        assert forbidden not in joined
    assert re.search(r"^(?!.*(authoritative|approved)).*$", joined)
