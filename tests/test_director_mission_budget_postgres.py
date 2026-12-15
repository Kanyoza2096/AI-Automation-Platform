"""PostgreSQL integration tests for durable Director mission-token reservations."""
from __future__ import annotations

import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from hashlib import md5
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

DSN = os.environ.get("DIRECTOR_ADMISSION_TEST_DSN")
ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "230_director_durable_mission_budget_reservations.sql"


@pytest.mark.skipif(not DSN, reason="DIRECTOR_ADMISSION_TEST_DSN is not configured")
def test_director_mission_budget_postgres_enforcement_and_recovery():
    workspace = f"budget-test-{uuid4().hex}"
    policy = {
        "enabled": True,
        "max_estimated_tokens": 1000,
    }
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("""
            DO $$ BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='anon') THEN CREATE ROLE anon NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='service_role') THEN CREATE ROLE service_role NOLOGIN BYPASSRLS; END IF;
              ALTER ROLE service_role BYPASSRLS;
            END $$;
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS public.director_workspace_admission_policies (
                workspace_id TEXT PRIMARY KEY,
                policy JSONB NOT NULL
            )
        """)
        conn.execute(MIGRATION.read_text(encoding="utf-8"), prepare=False)
        conn.execute(
            """
            INSERT INTO public.director_workspace_admission_policies
                (workspace_id, policy, revision, updated_by)
            VALUES (%s, %s, 1, 'postgres-budget-integration-test')
            """,
            (workspace, Jsonb(policy)),
        )

        grants = conn.execute("""
            SELECT
              (SELECT relrowsecurity FROM pg_class
                WHERE oid='public.director_workspace_mission_budget_reservations'::regclass),
              has_table_privilege('anon', 'public.director_workspace_mission_budget_reservations', 'SELECT'),
              has_table_privilege('authenticated', 'public.director_workspace_mission_budget_reservations', 'SELECT'),
              has_table_privilege('service_role', 'public.director_workspace_mission_budget_reservations', 'SELECT'),
              has_function_privilege('service_role',
                'public.reserve_director_mission_budget(text,text,bigint,text,integer)', 'EXECUTE'),
              has_function_privilege('authenticated',
                'public.reserve_director_mission_budget(text,text,bigint,text,integer)', 'EXECUTE')
        """).fetchone()
        assert grants == (True, False, False, True, True, False)

        def reserve(mission: str, tokens: int):
            claim = secrets.token_urlsafe(32)
            with psycopg.connect(DSN, autocommit=True) as worker:
                worker.execute("SET ROLE service_role")
                return worker.execute("""
                    SELECT public.reserve_director_mission_budget(%s,%s,%s,%s,%s)
                """, (workspace, mission, tokens, claim, 900)).fetchone()[0]

        # Two independent sessions race for a 1,000-token workspace envelope.
        # The policy-row lock must serialize them so only one 700-token claim wins.
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda mission: reserve(mission, 700),
                ("mission-concurrent-a", "mission-concurrent-b"),
            ))
        assert sum(result.get("reserved") is True for result in results) == 1
        assert any(result.get("error") == "director_mission_budget_capacity_exceeded" for result in results)

        winner = next(result for result in results if result.get("reserved") is True)
        winner_mission = next(
            mission for mission in ("mission-concurrent-a", "mission-concurrent-b")
            if winner["reservation_id"] == "dmb_" + md5(
                f"{workspace}|{mission}".encode()
            ).hexdigest()
        )

        # Exact replay is idempotent; changing the estimate is rejected.
        replay = reserve(winner_mission, 700)
        assert replay["reserved"] is True and replay["replayed"] is True
        mismatch = reserve(winner_mission, 600)
        assert mismatch["error"] == "director_mission_budget_replay_mismatch"

        # Expiry is not treated as a release: recovery marks it uncertain and
        # keeps it consuming capacity until a claim-token holder reconciles it.
        conn.execute("""
            UPDATE public.director_workspace_mission_budget_reservations
               SET lease_until = clock_timestamp() - interval '1 second'
             WHERE workspace_id=%s AND mission_id=%s
        """, (workspace, winner_mission))
        with psycopg.connect(DSN, autocommit=True) as worker:
            worker.execute("SET ROLE service_role")
            recovered = worker.execute("""
                SELECT public.recover_director_mission_budget_reservations(100)
            """).fetchone()[0]
            assert recovered == 1
            uncertain = worker.execute("""
                SELECT status, claim_token
                  FROM public.director_workspace_mission_budget_reservations
                 WHERE workspace_id=%s AND mission_id=%s
            """, (workspace, winner_mission)).fetchone()
            assert uncertain[0] == "uncertain"

            # Same mission cannot be dispatched again while outcome is uncertain.
            held = worker.execute("""
                SELECT public.reserve_director_mission_budget(%s,%s,700,%s,900)
            """, (workspace, winner_mission, secrets.token_urlsafe(32))).fetchone()[0]
            assert held["status"] == "uncertain" and held["reserved"] is False

            finalized = worker.execute("""
                SELECT public.finalize_director_mission_budget(%s,%s,%s,'completed')
            """, (workspace, winner_mission, uncertain[1])).fetchone()[0]
            assert finalized["finalized"] is True
            assert finalized["status"] == "completed"

        # Completed reservations no longer consume concurrent capacity.
        next_reservation = reserve("mission-after-completion", 700)
        assert next_reservation["reserved"] is True

        # An unauthorised role cannot invoke privileged RPCs.
        with psycopg.connect(DSN, autocommit=True) as anon_conn:
            anon_conn.execute("SET ROLE authenticated")
            with pytest.raises(psycopg.Error):
                anon_conn.execute("""
                    SELECT public.reserve_director_mission_budget(%s,%s,10,%s,60)
                """, (workspace, "unauthorised", secrets.token_urlsafe(32)))

        # Keep test rows isolated and clean them up even on repeated CI runs.
        conn.execute(
            "DELETE FROM public.director_workspace_mission_budget_reservations WHERE workspace_id=%s",
            (workspace,),
        )
        conn.execute(
            "DELETE FROM public.director_workspace_admission_policies WHERE workspace_id=%s",
            (workspace,),
        )
