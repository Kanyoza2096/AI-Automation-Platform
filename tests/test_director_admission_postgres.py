"""PostgreSQL integration contract for durable Director admission authority."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest


DSN = os.environ.get("DIRECTOR_ADMISSION_TEST_DSN")
MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "205_director_durable_admission_authority.sql"


@pytest.mark.skipif(not DSN, reason="DIRECTOR_ADMISSION_TEST_DSN is not configured")
def test_durable_admission_migration_and_database_enforcement():
    sql = MIGRATION.read_text(encoding="utf-8")
    now = datetime.now(timezone.utc)

    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon NOLOGIN; END IF;
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN CREATE ROLE service_role NOLOGIN; END IF;
            END $$;
        """)
        conn.execute("""
            CREATE TABLE public.director_mission_admissions (
                workspace_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                plan_id TEXT NOT NULL
            )
        """)
        conn.execute(sql, prepare=False)

        # The new ledger is private to the backend service role.
        privileges = conn.execute("""
            SELECT
              has_table_privilege('anon', 'public.director_admission_approvals', 'SELECT'),
              has_table_privilege('authenticated', 'public.director_admission_audit', 'SELECT'),
              has_table_privilege('service_role', 'public.director_admission_approvals', 'SELECT'),
              has_table_privilege('service_role', 'public.director_admission_audit', 'INSERT')
        """).fetchone()
        assert privileges == (False, False, True, True)

        def grant(scope: str, workspace: str, subject: str, requester: str = "creator", approver: str = "reviewer"):
            result = conn.execute("""
                SELECT public.grant_director_admission_approval(
                    %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
            """, (
                uuid.uuid4(), scope, workspace, subject, requester, approver,
                "integration test approval", now, now + timedelta(hours=1),
            )).fetchone()[0]
            return result

        # Missing approvals fail closed at the database staging boundary.
        with pytest.raises(psycopg.Error, match="strategic_plan_approval_required"):
            conn.execute("""
                INSERT INTO public.director_mission_admissions
                    (workspace_id, idempotency_key, plan_id)
                VALUES ('ws-a', 'missing-approval', 'plan-a')
            """)

        plan = grant("strategic_plan_approval", "ws-a", "plan-a")
        mission = grant("mission_admission", "ws-a", "plan-a")
        assert plan["approved_by"] == "reviewer"
        assert mission["requested_by"] == "creator"

        decision = conn.execute("""
            SELECT public.check_director_admission_approval('mission_admission', 'ws-a', 'plan-a')
        """).fetchone()[0]
        assert decision["allowed"] is True
        assert decision["execution_authority_granted"] is False

        other_workspace = conn.execute("""
            SELECT public.check_director_admission_approval('mission_admission', 'ws-b', 'plan-a')
        """).fetchone()[0]
        assert other_workspace["allowed"] is False
        assert other_workspace["reason"] == "approval_missing"

        # Both approvals are mandatory and workspace scoped in the trigger.
        with pytest.raises(psycopg.Error, match="strategic_plan_approval_required"):
            conn.execute("""
                INSERT INTO public.director_mission_admissions
                    (workspace_id, idempotency_key, plan_id)
                VALUES ('ws-b', 'cross-workspace', 'plan-a')
            """)
        conn.execute("""
            INSERT INTO public.director_mission_admissions
                (workspace_id, idempotency_key, plan_id)
            VALUES ('ws-a', 'approved', 'plan-a')
        """)

        revoked = conn.execute("""
            SELECT public.revoke_director_admission_approval(%s, 'ws-a', 'reviewer-2', 'scope changed')
        """, (mission["approval_id"],)).fetchone()[0]
        assert revoked["revoked_at"] is not None

        post_revoke = conn.execute("""
            SELECT public.check_director_admission_approval('mission_admission', 'ws-a', 'plan-a')
        """).fetchone()[0]
        assert post_revoke["allowed"] is False
        assert post_revoke["reason"] == "approval_revoked"

        with pytest.raises(psycopg.Error, match="mission_admission_approval_required"):
            conn.execute("""
                INSERT INTO public.director_mission_admissions
                    (workspace_id, idempotency_key, plan_id)
                VALUES ('ws-a', 'after-revocation', 'plan-a')
            """)

        audit = conn.execute("""
            SELECT payload->>'event'
              FROM public.director_admission_audit
             WHERE workspace_id = 'ws-a'
             ORDER BY id
        """).fetchall()
        events = [row[0] for row in audit]
        assert events.count("approval.granted") == 2
        assert events.count("admission.checked") >= 2
        assert events.count("approval.revoked") == 1

        # Subject revocation invalidates every approval for the selected plan.
        conn.execute("""
            SELECT public.revoke_director_admission_subject(
                'strategic_plan_approval', 'ws-a', 'plan-a', 'reviewer-2', 'plan revised'
            )
        """)
        plan_check = conn.execute("""
            SELECT public.check_director_admission_approval('strategic_plan_approval', 'ws-a', 'plan-a')
        """).fetchone()[0]
        assert plan_check["allowed"] is False
        assert plan_check["reason"] == "approval_revoked"

        audit_count = conn.execute("""
            SELECT count(*) FROM public.director_admission_audit WHERE workspace_id = 'ws-a'
        """).fetchone()[0]
        assert audit_count >= 7
