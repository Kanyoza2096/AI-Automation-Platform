"""PostgreSQL contract for workspace admission policy storage."""
from __future__ import annotations

import json
import os
from pathlib import Path

import psycopg
import pytest

DSN = os.environ.get("DIRECTOR_ADMISSION_TEST_DSN")
MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "214_director_workspace_admission_policy.sql"


@pytest.mark.skipif(not DSN, reason="DIRECTOR_ADMISSION_TEST_DSN is not configured")
def test_workspace_admission_policy_migration_and_revision_rpc():
    policy = {
        "schema_version": "kdo.director.mission-admission-policy.v1",
        "enabled": True,
        "auto_admit_actions": ["scheduled_content_research"],
        "approval_modes": {"scheduled_content_research": "none", "content_publish": "dual"},
        "max_estimated_tokens": 5000,
        "max_tasks": 5,
        "allowed_specialists": [
            {"engine_id": "content_intelligence", "capability": "research.analyze"}
        ],
    }
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon NOLOGIN; END IF;
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN CREATE ROLE service_role NOLOGIN; END IF;
            END $$;
        """)
        conn.execute(MIGRATION.read_text(encoding="utf-8"), prepare=False)

        privileges = conn.execute("""
            SELECT
              (SELECT relrowsecurity FROM pg_class WHERE oid='public.director_workspace_admission_policies'::regclass),
              (SELECT relrowsecurity FROM pg_class WHERE oid='public.director_workspace_admission_policy_audit'::regclass),
              has_table_privilege('anon', 'public.director_workspace_admission_policies', 'SELECT'),
              has_table_privilege('authenticated', 'public.director_workspace_admission_policy_audit', 'SELECT'),
              has_table_privilege('service_role', 'public.director_workspace_admission_policies', 'SELECT'),
              has_table_privilege('service_role', 'public.director_workspace_admission_policies', 'INSERT'),
              has_function_privilege('service_role', 'public.save_director_workspace_admission_policy(text,jsonb,text,text,bigint)', 'EXECUTE'),
              has_function_privilege('authenticated', 'public.save_director_workspace_admission_policy(text,jsonb,text,text,bigint)', 'EXECUTE')
        """).fetchone()
        assert privileges == (True, True, False, False, True, False, True, False)

        args = ("workspace-policy-test", json.dumps(policy), "human-owner", "routine research scope", 0)
        conn.execute("SET ROLE service_role")
        first = conn.execute("""
            SELECT public.save_director_workspace_admission_policy(%s, %s::jsonb, %s, %s, %s)
        """, args).fetchone()[0]
        assert first["saved"] is True
        assert first["revision"] == 1

        current = conn.execute("""
            SELECT public.get_director_workspace_admission_policy(%s)
        """, ("workspace-policy-test",)).fetchone()[0]
        assert current["found"] is True
        assert current["revision"] == 1
        assert current["policy"]["schema_version"] == policy["schema_version"]

        conflict = conn.execute("""
            SELECT public.save_director_workspace_admission_policy(%s, %s::jsonb, %s, %s, %s)
        """, args).fetchone()[0]
        assert conflict["saved"] is False
        assert conflict["error"] == "policy_revision_conflict"
        assert conflict["current_revision"] == 1

        with pytest.raises(psycopg.Error):
            conn.execute("""
                INSERT INTO public.director_workspace_admission_policies
                    (workspace_id, policy, updated_by)
                VALUES ('direct-write-denied', %s::jsonb, 'service')
            """, (json.dumps(policy),))
        conn.execute("RESET ROLE")

        trigger_present = conn.execute("""
            SELECT EXISTS (
                SELECT 1 FROM pg_trigger
                 WHERE tgrelid = 'public.director_workspace_admission_policy_audit'::regclass
                   AND tgname = 'director_workspace_admission_policy_audit_append_only_guard'
                   AND NOT tgisinternal
            )
        """).fetchone()[0]
        assert trigger_present
        with pytest.raises(psycopg.Error, match="director_workspace_admission_policy_audit_append_only"):
            conn.execute("""
                UPDATE public.director_workspace_admission_policy_audit
                   SET reason = 'tampered'
                 WHERE workspace_id = 'workspace-policy-test'
            """)

        audit = conn.execute("""
            SELECT revision, actor_id, reason
              FROM public.director_workspace_admission_policy_audit
             WHERE workspace_id = 'workspace-policy-test'
        """).fetchall()
        assert audit == [(1, "human-owner", "routine research scope")]
