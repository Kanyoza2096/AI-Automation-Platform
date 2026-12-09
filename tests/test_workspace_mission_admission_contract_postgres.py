"""PostgreSQL contract tests for workspace-native Director mission references."""
from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest


DSN = os.environ.get("DIRECTOR_ADMISSION_TEST_DSN")
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "215_director_workspace_mission_admission_contract.sql"
)


@pytest.mark.skipif(not DSN, reason="DIRECTOR_ADMISSION_TEST_DSN is not configured")
def test_workspace_native_plan_and_receipt_are_separate_from_strategic_plans():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon NOLOGIN; END IF;
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN CREATE ROLE service_role NOLOGIN; END IF;
            END $$;
        """)
        conn.execute("""
            CREATE TABLE public.director_strategic_plans (
                plan_id TEXT PRIMARY KEY
            );
            CREATE TABLE public.director_mission_admissions (
                workspace_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                PRIMARY KEY (workspace_id, idempotency_key)
            );
            CREATE TABLE public.director_missions (
                mission_id TEXT PRIMARY KEY,
                scope_type TEXT NOT NULL,
                workspace_id TEXT,
                plan_id TEXT REFERENCES public.director_strategic_plans(plan_id),
                admission_idempotency_key TEXT,
                CONSTRAINT director_missions_scope_contract CHECK (
                    (scope_type = 'workspace' AND workspace_id IS NOT NULL
                     AND admission_idempotency_key IS NOT NULL AND plan_id IS NOT NULL)
                    OR
                    (scope_type = 'platform' AND workspace_id IS NULL
                     AND admission_idempotency_key IS NULL AND plan_id IS NULL)
                ),
                CONSTRAINT director_missions_workspace_admission_fk
                    FOREIGN KEY (workspace_id, admission_idempotency_key)
                    REFERENCES public.director_mission_admissions(workspace_id, idempotency_key)
            );
        """)
        conn.execute(MIGRATION.read_text(encoding="utf-8"), prepare=False)

        # Existing strategic-plan mission shape remains valid.
        conn.execute("INSERT INTO public.director_strategic_plans VALUES ('legacy-plan')")
        conn.execute("INSERT INTO public.director_mission_admissions VALUES ('ws-a', 'legacy-receipt')")
        conn.execute("""
            INSERT INTO public.director_missions
                (mission_id, scope_type, workspace_id, plan_id, admission_idempotency_key)
            VALUES ('legacy-mission', 'workspace', 'ws-a', 'legacy-plan', 'legacy-receipt')
        """)

        plan_payload = {
            "schema_version": "kdo.director.workspace-mission-plan.v1",
            "workspace_id": "ws-a",
            "proposal_id": "proposal-a",
            "request_id": "request-a",
            "brand_id": "brand-a",
            "plan_fingerprint": "a" * 64,
            "execution_started": False,
            "agents_spawned": False,
            "external_actions_authorized": False,
        }
        conn.execute("""
            INSERT INTO public.director_workspace_mission_plans (
                workspace_id, plan_id, proposal_id, request_id, brand_id,
                schema_version, objective, plan_fingerprint, plan_payload
            ) VALUES (
                'ws-a', 'workspace-plan-a', 'proposal-a', 'request-a', 'brand-a',
                'kdo.director.workspace-mission-plan.v1', 'Research the brand',
                %s, %s
            )
        """, ("a" * 64, psycopg.types.json.Jsonb(plan_payload)))
        conn.execute("""
            INSERT INTO public.director_workspace_mission_admissions (
                workspace_id, idempotency_key, plan_id, mission_id, proposal_id,
                request_fingerprint, policy_revision, decision, approval_mode, provenance
            ) VALUES (
                'ws-a', 'workspace-admit-a', 'workspace-plan-a', 'workspace-mission-a',
                'proposal-a', %s, 3, 'auto_admit', 'none',
                '{"source":"workspace_policy"}'::jsonb
            )
        """, ("b" * 64,))
        conn.execute("""
            INSERT INTO public.director_missions (
                mission_id, scope_type, workspace_id, plan_id, admission_idempotency_key,
                workspace_plan_id, workspace_admission_idempotency_key
            ) VALUES (
                'workspace-mission-a', 'workspace', 'ws-a', NULL, NULL,
                'workspace-plan-a', 'workspace-admit-a'
            )
        """)
        conn.execute("""
            INSERT INTO public.director_missions
                (mission_id, scope_type, workspace_id, plan_id, admission_idempotency_key)
            VALUES ('platform-mission', 'platform', NULL, NULL, NULL)
        """)

        # A workspace cannot point at another tenant's plan or receipt.
        with pytest.raises(psycopg.Error):
            conn.execute("""
                INSERT INTO public.director_missions (
                    mission_id, scope_type, workspace_id, workspace_plan_id,
                    workspace_admission_idempotency_key
                ) VALUES (
                    'cross-tenant-mission', 'workspace', 'ws-b',
                    'workspace-plan-a', 'workspace-admit-a'
                )
            """)

        # Admission records cannot be mutated by browser roles.
        grants = conn.execute("""
            SELECT
              has_table_privilege('anon', 'public.director_workspace_mission_plans', 'SELECT'),
              has_table_privilege('authenticated', 'public.director_workspace_mission_admissions', 'INSERT'),
              has_table_privilege('service_role', 'public.director_workspace_mission_plans', 'SELECT')
        """).fetchone()
        assert grants == (False, False, True)

        # The existing strategic-plan admission trigger/ledger is not replaced
        # by this schema migration; only the new receipt FK is added.
        assert conn.execute("""
            SELECT count(*) FROM pg_constraint
             WHERE conrelid = 'public.director_missions'::regclass
               AND conname = 'director_missions_workspace_admission_fk'
        """).fetchone()[0] == 1
