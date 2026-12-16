"""PostgreSQL contract tests for Director publish-handoff receipt/audit migrations."""
from __future__ import annotations

from pathlib import Path
import os

import pytest


@pytest.fixture
def connection():
    dsn = os.getenv("DIRECTOR_PUBLISH_HANDOFF_TEST_DSN")
    if not dsn:
        pytest.skip("DIRECTOR_PUBLISH_HANDOFF_TEST_DSN is not configured")
    psycopg = pytest.importorskip("psycopg")
    conn = psycopg.connect(dsn, autocommit=True)
    try:
        conn.execute("""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon; END IF;
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated; END IF;
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN CREATE ROLE service_role; END IF;
        END $$;
        """)
        conn.execute("DROP TABLE IF EXISTS public.director_scheduled_mission_requests CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.agent_workload_identity_audit CASCADE")
        conn.execute("""
        CREATE TABLE public.director_scheduled_mission_requests (
          request_id text NOT NULL, workspace_id text NOT NULL, brand_id text NOT NULL,
          idempotency_key text NOT NULL, request_fingerprint text NOT NULL,
          correlation_id text NOT NULL, trigger_source text NOT NULL, status text NOT NULL,
          payload jsonb NOT NULL
        )
        """)
        conn.execute("""
        CREATE TABLE public.agent_workload_identity_audit (
          workspace_id text NOT NULL, agent_id text NOT NULL, actor_id text NOT NULL,
          event_type text NOT NULL, reason text NOT NULL, details jsonb NOT NULL
        )
        """)
        root = Path(__file__).resolve().parents[1]
        for migration in (
            root / "migrations/230_director_manual_mission_receipt_lookup.sql",
            root / "migrations/231_director_publish_handoff_audit_event.sql",
        ):
            conn.execute(migration.read_text(encoding="utf-8"), prepare=False)
        yield conn
    finally:
        conn.execute("DROP TABLE IF EXISTS public.director_scheduled_mission_requests CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.agent_workload_identity_audit CASCADE")
        conn.close()


def test_manual_receipt_lookup_requires_exact_tenant_brand_request_and_fingerprint(connection):
    payload = {
        "request_id": "request-1", "workspace_id": "workspace-a", "brand_id": "brand-a",
        "idempotency_key": "manual-content:request-1", "request_fingerprint": "a" * 64,
        "correlation_id": "correlation-1", "trigger_source": "manual", "platform": "facebook",
    }
    connection.execute(
        """INSERT INTO public.director_scheduled_mission_requests
           (request_id, workspace_id, brand_id, idempotency_key, request_fingerprint, correlation_id, trigger_source, status, payload)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)""",
        ("request-1", "workspace-a", "brand-a", "manual-content:request-1", "a" * 64,
         "correlation-1", "manual", "admitted", __import__("json").dumps(payload)),
    )
    found = connection.execute(
        "SELECT public.get_director_manual_mission_request(%s, %s, %s, %s, %s)",
        ("workspace-a", "request-1", "brand-a", "manual-content:request-1", "a" * 64),
    ).fetchone()[0]
    assert found["request_id"] == "request-1"
    assert found["payload"]["platform"] == "facebook"
    mismatch = connection.execute(
        "SELECT public.get_director_manual_mission_request(%s, %s, %s, %s, %s)",
        ("workspace-b", "request-1", "brand-a", "manual-content:request-1", "a" * 64),
    ).fetchone()[0]
    assert mismatch is None


def test_manual_receipt_lookup_is_service_role_only(connection):
    allowed = connection.execute(
        "SELECT has_function_privilege('service_role', 'public.get_director_manual_mission_request(text,text,text,text,text)', 'EXECUTE')"
    ).fetchone()[0]
    anon_allowed = connection.execute(
        "SELECT has_function_privilege('anon', 'public.get_director_manual_mission_request(text,text,text,text,text)', 'EXECUTE')"
    ).fetchone()[0]
    assert allowed is True
    assert anon_allowed is False


def test_publish_handoff_audit_event_is_allowed(connection):
    connection.execute(
        """INSERT INTO public.agent_workload_identity_audit
           (workspace_id, agent_id, actor_id, event_type, reason, details)
           VALUES (%s, %s, %s, %s, %s, %s::jsonb)""",
        ("workspace-a", "director-a", "operator-a",
         "director_publish_handoff_authority_granted", "approved separately", "{}"),
    )
    count = connection.execute(
        "SELECT count(*) FROM public.agent_workload_identity_audit WHERE event_type = %s",
        ("director_publish_handoff_authority_granted",),
    ).fetchone()[0]
    assert count == 1
