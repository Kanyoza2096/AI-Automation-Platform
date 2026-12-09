"""Disposable-PostgreSQL contract for the lease-fenced Action Outbox RPCs."""
from __future__ import annotations

import os
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


def test_action_outbox_migrations_drop_unfenced_claim_and_issue_per_intent_tokens():
    dsn = (os.getenv("KDO_ENGINEERING_TEST_POSTGRES_DSN") or "").strip()
    if not dsn:
        pytest.skip("KDO_ENGINEERING_TEST_POSTGRES_DSN must point to a disposable PostgreSQL database")

    import psycopg

    with psycopg.connect(dsn) as connection:
        # This contract applies the historical and remediation migrations as a
        # single rollback-only transaction; never run it against a shared DB.
        # Migration files may include their own BEGIN/COMMIT wrappers, so strip
        # only those standalone transaction-control lines in this test harness.
        existing = connection.execute(
            "SELECT to_regclass('public.action_outbox')"
        ).fetchone()[0]
        if existing is not None:
            pytest.skip("requires a clean disposable PostgreSQL database")

        for role in ("service_role", "anon", "authenticated"):
            if not connection.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
            ).fetchone():
                connection.execute(f'CREATE ROLE "{role}" NOLOGIN')

        connection.execute("CREATE SCHEMA IF NOT EXISTS auth")
        connection.execute(
            """
            CREATE OR REPLACE FUNCTION auth.uid()
            RETURNS uuid LANGUAGE sql STABLE AS 'SELECT NULL::uuid'
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS public.workspace_members (
                workspace_id TEXT NOT NULL,
                user_id TEXT NOT NULL
            )
            """
        )

        for name in (
            "045_action_execution_kernel.sql",
            "047_action_outbox_lease_fencing.sql",
            "058_v67_outbox_lease_heartbeat.sql",
            "20261209150100_retire_legacy_unfenced_action_outbox_claim.sql",
            "20261209150200_action_outbox_per_intent_lease_tokens.sql",
        ):
            sql = (ROOT / "migrations" / name).read_text(encoding="utf-8")
            sql = "\n".join(
                line for line in sql.splitlines()
                if line.strip().upper() not in {"BEGIN;", "COMMIT;"}
            )
            connection.execute(sql, prepare=False)

        old_signature = connection.execute(
            "SELECT to_regprocedure('public.claim_action_outbox(integer,integer)')"
        ).fetchone()[0]
        fenced_signature = connection.execute(
            "SELECT to_regprocedure('public.claim_action_outbox(integer,integer,text)')"
        ).fetchone()[0]
        assert old_signature is None
        assert fenced_signature is not None

        workspace = "wp2-lease-contract"
        for index in range(3):
            connection.execute(
                """
                INSERT INTO public.action_outbox
                    (intent_id, workspace_id, action_type, idempotency_key)
                VALUES (%s, %s, %s, %s)
                """,
                (f"intent-{index}", workspace, "send_email", f"idem-{index}"),
            )

        claimed = connection.execute(
            """
            SELECT intent_id, lease_owner, lease_token, lease_expires_at
              FROM public.claim_action_outbox(%s, %s, %s)
            """,
            (3, 120, "ci-wp2-worker"),
        ).fetchall()

        assert len(claimed) == 3
        assert {row[1] for row in claimed} == {"ci-wp2-worker"}
        tokens = [row[2] for row in claimed]
        assert all(tokens)
        assert len(set(tokens)) == 3
        assert all(row[3] is not None for row in claimed)

        # A token from one intent cannot finalize a different intent.
        by_intent = {row[0]: row[2] for row in claimed}
        wrong_token_result = connection.execute(
            """
            SELECT public.finalize_action_outbox(%s, %s, %s, %s)
            """,
            ("intent-1", workspace, by_intent["intent-0"], "succeeded"),
        ).fetchone()[0]
        assert wrong_token_result is False

        right_token_result = connection.execute(
            """
            SELECT public.finalize_action_outbox(%s, %s, %s, %s)
            """,
            ("intent-1", workspace, by_intent["intent-1"], "succeeded"),
        ).fetchone()[0]
        assert right_token_result is True

        # Undo every object and row created by this migration contract.
        connection.rollback()
