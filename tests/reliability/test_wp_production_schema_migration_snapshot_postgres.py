"""Production-shaped disposable PostgreSQL rehearsal for the WP migration chain.

The fixture mirrors the observed KDO production schema shape and row counts.
It is loopback/disposable-only and always rolls back its schema and fixture rows.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = (
    "20261209150000_business_outcome_measurement_contracts.sql",
    "20261209150100_retire_legacy_unfenced_action_outbox_claim.sql",
    "20261209150200_action_outbox_per_intent_lease_tokens.sql",
    "20261209150300_decision_gate_atomic_action_consumption.sql",
    "20261209150400_decision_outcome_evidence_classification.sql",
)


def _migration_sql(name: str) -> str:
    sql = (ROOT / "migrations" / name).read_text(encoding="utf-8")
    return "\n".join(
        line for line in sql.splitlines()
        if line.strip().upper() not in {"BEGIN;", "COMMIT;"}
    )


def test_wp_migrations_rehearse_against_production_shaped_schema():
    dsn = (os.getenv("KDO_ENGINEERING_TEST_POSTGRES_DSN") or "").strip()
    if not dsn:
        pytest.skip("requires disposable KDO_ENGINEERING_TEST_POSTGRES_DSN")

    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    parts = conninfo_to_dict(dsn)
    if parts.get("dbname") != "kdo_engineering_test" or parts.get("host") not in {
        "localhost", "127.0.0.1", "::1"
    }:
        pytest.skip("refusing to run production-schema rehearsal outside loopback kdo_engineering_test")

    conn = psycopg.connect(dsn)
    try:
        if any(
            conn.execute("SELECT to_regclass(%s)", (f"public.{name}",)).fetchone()[0]
            is not None
            for name in ("decisions", "action_outbox", "decision_outcomes")
        ):
            pytest.skip("requires a clean disposable PostgreSQL database")

        for role in ("service_role", "anon", "authenticated"):
            conn.execute(
                f'DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = \'{role}\') '
                f'THEN CREATE ROLE "{role}" NOLOGIN; END IF; END $$;'
            )

        conn.execute("CREATE SCHEMA auth")
        conn.execute(
            """
            CREATE FUNCTION auth.uid() RETURNS uuid
            LANGUAGE sql STABLE AS $$ SELECT NULL::uuid $$
            """
        )
        conn.execute(
            """
            CREATE TABLE public.workspace_members (
                workspace_id text NOT NULL,
                user_id text NOT NULL,
                accepted_at timestamptz
            )
            """
        )

        # Exact public.decisions shape observed in KDO production before WP1.
        conn.execute(
            """
            CREATE TABLE public.decisions (
                decision_id text PRIMARY KEY,
                workspace_id text NOT NULL,
                source text NOT NULL,
                action_name text NOT NULL,
                approved boolean NOT NULL,
                correlation_id text NOT NULL,
                risk_level text NOT NULL DEFAULT 'unknown',
                reason text NOT NULL DEFAULT '',
                votes jsonb NOT NULL DEFAULT '[]'::jsonb,
                metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
                outcome text,
                outcome_at timestamptz,
                outcome_score double precision,
                outcome_source text,
                platform_post_id text,
                created_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        conn.execute("CREATE INDEX decisions_workspace_created_idx ON public.decisions(workspace_id, created_at DESC)")
        conn.execute("CREATE INDEX decisions_correlation_idx ON public.decisions(correlation_id)")
        conn.execute("ALTER TABLE public.decisions ENABLE ROW LEVEL SECURITY")
        conn.execute(
            "CREATE POLICY decisions_service_role_all ON public.decisions FOR ALL TO service_role "
            "USING (true) WITH CHECK (true)"
        )
        conn.execute(
            """
            CREATE POLICY decisions_workspace_isolation ON public.decisions FOR ALL
            USING (workspace_id IN (SELECT workspace_id FROM public.workspace_members
                                    WHERE user_id = auth.uid()::text))
            WITH CHECK (workspace_id IN (SELECT workspace_id FROM public.workspace_members
                                         WHERE user_id = auth.uid()::text))
            """
        )
        conn.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON public.decisions TO service_role")

        # Exact public.action_outbox shape, indexes, status/risk checks and
        # tenant policies observed in KDO production before WP2.
        conn.execute(
            """
            CREATE TABLE public.action_outbox (
                intent_id text PRIMARY KEY,
                workspace_id text NOT NULL,
                action_type text NOT NULL,
                parameters jsonb NOT NULL DEFAULT '{}'::jsonb,
                risk_level text NOT NULL DEFAULT 'low',
                decision_id text,
                correlation_id text,
                idempotency_key text NOT NULL,
                source text NOT NULL DEFAULT 'unknown',
                status text NOT NULL DEFAULT 'pending',
                execution_id text,
                provider_object_id text,
                output jsonb NOT NULL DEFAULT '{}'::jsonb,
                error text,
                attempts integer NOT NULL DEFAULT 0,
                available_at timestamptz NOT NULL DEFAULT now(),
                created_at timestamptz NOT NULL DEFAULT now(),
                updated_at timestamptz NOT NULL DEFAULT now(),
                approved boolean NOT NULL DEFAULT false,
                recovery_plan_id text,
                lease_owner text,
                lease_token text,
                lease_expires_at timestamptz,
                CONSTRAINT action_outbox_risk_level_check
                    CHECK (risk_level IN ('low','medium','high','critical')),
                CONSTRAINT action_outbox_status_check
                    CHECK (status IN ('pending','processing','succeeded','failed',
                                      'reconciliation_required','cancelled','approval_required')),
                CONSTRAINT uq_action_outbox_workspace_idempotency
                    UNIQUE (workspace_id, idempotency_key)
            )
            """
        )
        conn.execute("CREATE INDEX idx_action_outbox_due ON public.action_outbox(status, available_at, created_at) WHERE status IN ('pending','processing')")
        conn.execute("CREATE INDEX idx_action_outbox_workspace ON public.action_outbox(workspace_id, created_at DESC)")
        conn.execute("CREATE INDEX idx_action_outbox_approval_due ON public.action_outbox(status, approved, available_at, created_at) WHERE status IN ('pending','approval_required')")
        conn.execute("CREATE INDEX idx_action_outbox_recovery_plan ON public.action_outbox(recovery_plan_id) WHERE recovery_plan_id IS NOT NULL")
        conn.execute("CREATE INDEX idx_action_outbox_lease ON public.action_outbox(status, lease_expires_at)")
        conn.execute("ALTER TABLE public.action_outbox ENABLE ROW LEVEL SECURITY")
        conn.execute(
            """
            CREATE POLICY action_outbox_workspace_insert ON public.action_outbox FOR INSERT
            WITH CHECK (workspace_id IN (SELECT workspace_id FROM public.workspace_members
                                         WHERE user_id = auth.uid()::text))
            """
        )
        conn.execute(
            """
            CREATE POLICY action_outbox_workspace_select ON public.action_outbox FOR SELECT
            USING (workspace_id IN (SELECT workspace_id FROM public.workspace_members
                                    WHERE user_id = auth.uid()::text))
            """
        )
        conn.execute(
            """
            CREATE POLICY action_outbox_workspace_update ON public.action_outbox FOR UPDATE
            USING (workspace_id IN (SELECT workspace_id FROM public.workspace_members
                                    WHERE user_id = auth.uid()::text))
            WITH CHECK (workspace_id IN (SELECT workspace_id FROM public.workspace_members
                                         WHERE user_id = auth.uid()::text))
            """
        )
        conn.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON public.action_outbox TO service_role")

        # Production's old two-argument unfenced overload.
        conn.execute(
            """
            CREATE FUNCTION public.claim_action_outbox(
                p_limit integer DEFAULT 25, p_lease_seconds integer DEFAULT 120
            ) RETURNS SETOF public.action_outbox
            LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
            BEGIN
                RETURN QUERY
                WITH candidates AS (
                    SELECT intent_id FROM public.action_outbox
                    WHERE (status='pending' AND available_at <= now())
                       OR (status='processing' AND updated_at < now() - make_interval(secs => GREATEST(p_lease_seconds,1)))
                    ORDER BY available_at, created_at
                    LIMIT LEAST(GREATEST(p_limit,1),100) FOR UPDATE SKIP LOCKED
                )
                UPDATE public.action_outbox a SET status='processing', attempts=attempts+1, updated_at=now()
                WHERE a.intent_id IN (SELECT intent_id FROM candidates) RETURNING a.*;
            END; $$
            """
        )
        # Production's three-argument overload before WP2: one token shared by
        # the entire batch, which the per-intent migration must correct.
        conn.execute(
            """
            CREATE FUNCTION public.claim_action_outbox(
                p_limit integer DEFAULT 25, p_lease_seconds integer DEFAULT 120,
                p_worker_id text DEFAULT NULL
            ) RETURNS SETOF public.action_outbox
            LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
            DECLARE v_worker text := COALESCE(NULLIF(p_worker_id,''),'action:'||gen_random_uuid()::text);
            DECLARE v_token text := gen_random_uuid()::text;
            BEGIN
                RETURN QUERY
                WITH candidates AS (
                    SELECT intent_id FROM public.action_outbox
                    WHERE (status='pending' AND available_at <= now())
                       OR (status='processing' AND lease_expires_at IS NOT NULL AND lease_expires_at < now())
                    ORDER BY available_at, created_at
                    LIMIT LEAST(GREATEST(p_limit,1),100) FOR UPDATE SKIP LOCKED
                )
                UPDATE public.action_outbox a
                   SET status='processing', attempts=attempts+1, updated_at=now(),
                       lease_owner=v_worker, lease_token=v_token,
                       lease_expires_at=now()+make_interval(secs=>GREATEST(p_lease_seconds,30))
                WHERE a.intent_id IN (SELECT intent_id FROM candidates) RETURNING a.*;
            END; $$
            """
        )
        conn.execute(
            """
            CREATE FUNCTION public.finalize_action_outbox(
                p_intent_id text, p_workspace_id text, p_lease_token text,
                p_status text, p_execution_id text DEFAULT NULL,
                p_provider_object_id text DEFAULT NULL, p_output jsonb DEFAULT '{}'::jsonb,
                p_error text DEFAULT NULL
            ) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
            BEGIN
                UPDATE public.action_outbox
                   SET status=p_status, execution_id=p_execution_id,
                       provider_object_id=p_provider_object_id, output=COALESCE(p_output,'{}'::jsonb),
                       error=p_error, updated_at=now(), lease_owner=NULL, lease_token=NULL,
                       lease_expires_at=NULL
                 WHERE intent_id=p_intent_id AND workspace_id=p_workspace_id
                   AND status='processing' AND lease_token=p_lease_token;
                RETURN FOUND;
            END; $$
            """
        )
        conn.execute(
            """
            CREATE FUNCTION public.renew_action_outbox_lease(
                p_intent_id text, p_workspace_id text, p_lease_token text,
                p_lease_seconds integer DEFAULT 120
            ) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
            BEGIN
                UPDATE public.action_outbox
                   SET lease_expires_at=now()+make_interval(secs=>p_lease_seconds), updated_at=now()
                 WHERE intent_id=p_intent_id AND workspace_id=p_workspace_id
                   AND status='processing' AND lease_token=p_lease_token
                   AND lease_expires_at IS NOT NULL AND lease_expires_at>now();
                RETURN FOUND;
            END; $$
            """
        )
        for signature in (
            "public.claim_action_outbox(integer,integer)",
            "public.claim_action_outbox(integer,integer,text)",
            "public.finalize_action_outbox(text,text,text,text,text,text,jsonb,text)",
            "public.renew_action_outbox_lease(text,text,text,integer)",
        ):
            conn.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC, anon, authenticated")
            conn.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO service_role")

        # Exact baseline decision_outcomes shape observed in KDO production.
        conn.execute(
            """
            CREATE TABLE public.decision_outcomes (
                id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                decision_id text NOT NULL,
                workspace_id text NOT NULL,
                correlation_id text,
                outcome text NOT NULL CHECK (outcome IN ('success','failure','partial')),
                score numeric CHECK (score IS NULL OR (score >= 0 AND score <= 1)),
                source text NOT NULL DEFAULT 'system',
                platform_post_id text,
                metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
                created_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        conn.execute("CREATE INDEX idx_decision_outcomes_workspace_created ON public.decision_outcomes(workspace_id, created_at DESC)")
        conn.execute("CREATE INDEX idx_decision_outcomes_decision ON public.decision_outcomes(decision_id, created_at DESC)")
        conn.execute("CREATE INDEX idx_decision_outcomes_correlation ON public.decision_outcomes(correlation_id) WHERE correlation_id IS NOT NULL")
        conn.execute("ALTER TABLE public.decision_outcomes ENABLE ROW LEVEL SECURITY")
        conn.execute(
            """
            CREATE POLICY decision_outcomes_workspace_select ON public.decision_outcomes FOR SELECT
            USING (workspace_id IN (SELECT workspace_id FROM public.workspace_members
                                    WHERE user_id = auth.uid()::text AND accepted_at IS NOT NULL))
            """
        )
        conn.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON public.decision_outcomes TO service_role")

        # Match the observed production row counts and status distribution.
        conn.execute(
            """
            INSERT INTO public.action_outbox
                (intent_id, workspace_id, action_type, idempotency_key, status)
            SELECT 'snapshot-intent-'||n::text, 'ws-snapshot', 'publish',
                   'snapshot-idem-'||n::text,
                   CASE WHEN n <= 588 THEN 'succeeded' ELSE 'failed' END
            FROM generate_series(1,591) AS n
            """
        )
        conn.execute(
            """
            INSERT INTO public.decisions
                (decision_id, workspace_id, source, action_name, approved, correlation_id)
            SELECT 'snapshot-decision-'||n::text, 'ws-snapshot', 'director_auto',
                   'publish', true, 'snapshot-correlation-'||n::text
            FROM generate_series(1,133) AS n
            """
        )

        assert conn.execute("SELECT count(*) FROM public.action_outbox").fetchone()[0] == 591
        assert conn.execute("SELECT count(*) FROM public.decisions").fetchone()[0] == 133
        assert conn.execute("SELECT count(*) FROM public.decision_outcomes").fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM public.action_outbox WHERE status='succeeded'"
        ).fetchone()[0] == 588
        assert conn.execute(
            "SELECT count(*) FROM public.action_outbox WHERE status='failed'"
        ).fetchone()[0] == 3

        # Rehearse the exact ordered chain without touching any persistent DB.
        for name in MIGRATIONS:
            conn.execute(_migration_sql(name), prepare=False)

        assert conn.execute("SELECT count(*) FROM public.action_outbox").fetchone()[0] == 591
        assert conn.execute("SELECT count(*) FROM public.decisions").fetchone()[0] == 133
        assert conn.execute("SELECT count(*) FROM public.decision_outcomes").fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM public.action_outbox WHERE lease_token IS NOT NULL OR lease_expires_at IS NOT NULL"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM public.decisions WHERE consumed_at IS NOT NULL"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT to_regprocedure('public.claim_action_outbox(integer,integer)')"
        ).fetchone()[0] is None
        assert conn.execute(
            "SELECT to_regprocedure('public.claim_action_outbox(integer,integer,text)')"
        ).fetchone()[0] is not None
        assert conn.execute(
            "SELECT has_function_privilege('service_role', "
            "'public.consume_decision_for_action(text,text,text,text,text)', 'EXECUTE'), "
            "has_function_privilege('anon', "
            "'public.consume_decision_for_action(text,text,text,text,text)', 'EXECUTE'), "
            "has_function_privilege('authenticated', "
            "'public.consume_decision_for_action(text,text,text,text,text)', 'EXECUTE')"
        ).fetchone() == (True, False, False)

        # The new objective-contract table is service-only and RLS protected.
        assert conn.execute(
            "SELECT relrowsecurity FROM pg_class WHERE oid='public.business_outcome_measurement_contracts'::regclass"
        ).fetchone()[0] is True
        assert conn.execute(
            "SELECT has_table_privilege('service_role','public.business_outcome_measurement_contracts','SELECT'), "
            "has_table_privilege('anon','public.business_outcome_measurement_contracts','SELECT'), "
            "has_table_privilege('authenticated','public.business_outcome_measurement_contracts','SELECT')"
        ).fetchone() == (True, False, False)

        # WP2 must now issue one fencing token per claimed intent.
        for index in range(3):
            conn.execute(
                """
                INSERT INTO public.action_outbox
                    (intent_id, workspace_id, action_type, idempotency_key)
                VALUES (%s, 'ws-snapshot', 'publish', %s)
                """,
                (f"post-migration-pending-{index}", f"post-migration-idem-{index}"),
            )
        claimed = conn.execute(
            "SELECT intent_id, lease_token FROM public.claim_action_outbox(3,120,'snapshot-worker')"
        ).fetchall()
        assert len(claimed) == 3
        assert all(row[1] for row in claimed)
        assert len({row[1] for row in claimed}) == 3

        # WP1 atomic consumption remains tenant/action/parameter-bound.
        conn.execute(
            """
            INSERT INTO public.decisions
                (decision_id, workspace_id, source, action_name, approved,
                 correlation_id, risk_level, metadata)
            VALUES ('snapshot-consume', 'ws-snapshot', 'director_auto',
                    'publish', true, 'snapshot-consume-corr', 'high',
                    '{"action_parameter_digest":"snapshot-digest"}'::jsonb)
            """
        )
        conn.execute("SET ROLE service_role")
        consumed = conn.execute(
            "SELECT public.consume_decision_for_action("
            "'snapshot-consume','ws-snapshot','publish','snapshot-digest','snapshot-intent')"
        ).fetchone()[0]
        replayed = conn.execute(
            "SELECT public.consume_decision_for_action("
            "'snapshot-consume','ws-snapshot','publish','snapshot-digest','snapshot-intent')"
        ).fetchone()[0]
        conn.execute("RESET ROLE")
        assert consumed["allowed"] is True and consumed["replayed"] is False
        assert replayed["allowed"] is True and replayed["replayed"] is True

        # WP11 defaults existing rows to legacy/unverified and rejects forged
        # business-verifier provenance at the database constraint boundary.
        legacy = conn.execute(
            """
            INSERT INTO public.decision_outcomes
                (decision_id, workspace_id, outcome)
            VALUES ('snapshot-legacy-outcome','ws-snapshot','success')
            RETURNING verified, outcome_kind, evidence_refs, provenance
            """
        ).fetchone()
        assert legacy == (False, "legacy", [], {})
        with pytest.raises(psycopg.errors.CheckViolation):
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO public.decision_outcomes
                        (decision_id, workspace_id, outcome, verified, outcome_kind,
                         evidence_refs, provenance)
                    VALUES ('snapshot-forged-outcome','ws-snapshot','success',true,
                            'business_outcome','["caller:evidence"]'::jsonb,
                            '{"verified_by":"caller"}'::jsonb)
                    """
                )
    finally:
        # Always undo the snapshot schema, roles, and fixture data.
        conn.rollback()
        conn.close()
