from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest


@pytest.mark.integration
def test_personal_gmail_cleanup_migration_is_private_and_leases_are_exclusive():
    dsn = os.getenv("KDO_EMAIL_CLEANUP_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("disposable PostgreSQL DSN not configured")

    repo_root = Path(__file__).resolve().parents[1]
    with psycopg.connect(dsn, autocommit=True) as connection:
        for role in ("service_role", "anon", "authenticated"):
            exists = connection.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
            ).fetchone()
            if not exists:
                connection.execute(f"CREATE ROLE {role} NOLOGIN")
        connection.execute("ALTER ROLE service_role BYPASSRLS")

        for migration in (
            "migrations/206_personal_gmail_email_triage.sql",
            "migrations/207_personal_gmail_safe_auto_cleanup.sql",
        ):
            sql = (repo_root / migration).read_text(encoding="utf-8")
            connection.execute(sql, prepare=False)

        owner_id = uuid4()
        account_id = uuid4()
        lease_a = uuid4()
        lease_b = uuid4()
        connection.execute(
            """
            INSERT INTO public.email_triage_accounts (
                id, owner_id, workspace_id, google_subject, email,
                access_token_ciphertext, refresh_token_ciphertext,
                token_expires_at, scopes, status, auto_cleanup_enabled
            )
            VALUES (%s, %s, 'workspace-test', %s, 'cleanup@example.test',
                    'encrypted-access', 'encrypted-refresh', now() + interval '1 hour',
                    ARRAY['https://www.googleapis.com/auth/gmail.modify'], 'connected', TRUE)
            """,
            (account_id, owner_id, str(uuid4())),
        )

        first_claim = connection.execute(
            "SELECT public.claim_email_triage_cleanup_lease(%s, %s, %s, 600)",
            (owner_id, account_id, lease_a),
        ).fetchone()[0]
        second_claim = connection.execute(
            "SELECT public.claim_email_triage_cleanup_lease(%s, %s, %s, 600)",
            (owner_id, account_id, lease_b),
        ).fetchone()[0]
        released = connection.execute(
            "SELECT public.release_email_triage_cleanup_lease(%s, %s)",
            (account_id, lease_a),
        ).fetchone()[0]
        reclaimed = connection.execute(
            "SELECT public.claim_email_triage_cleanup_lease(%s, %s, %s, 600)",
            (owner_id, account_id, lease_b),
        ).fetchone()[0]
        wrong_owner = connection.execute(
            "SELECT public.claim_email_triage_cleanup_lease(%s, %s, %s, 600)",
            (uuid4(), account_id, uuid4()),
        ).fetchone()[0]

        assert first_claim is True
        assert second_claim is False
        assert released is True
        assert reclaimed is True
        assert wrong_owner is False

        security = connection.execute(
            """
            SELECT
                (SELECT relrowsecurity FROM pg_class WHERE oid = 'public.email_triage_cleanup_actions'::regclass),
                has_table_privilege('anon', 'public.email_triage_cleanup_actions', 'SELECT'),
                has_table_privilege('authenticated', 'public.email_triage_cleanup_actions', 'SELECT'),
                has_table_privilege('service_role', 'public.email_triage_cleanup_actions', 'SELECT'),
                has_function_privilege('anon', 'public.claim_email_triage_cleanup_lease(uuid,uuid,uuid,integer)', 'EXECUTE'),
                has_function_privilege('service_role', 'public.claim_email_triage_cleanup_lease(uuid,uuid,uuid,integer)', 'EXECUTE')
            """
        ).fetchone()
        assert security == (True, False, False, True, False, True)
