"""PostgreSQL contract for the append-only decision outcome evidence schema."""
from __future__ import annotations

import os
from pathlib import Path
import uuid

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
import pytest

DSN = (os.getenv("KDO_ENGINEERING_TEST_POSTGRES_DSN") or "").strip()
if not DSN:
    pytest.skip(
        "KDO_ENGINEERING_TEST_POSTGRES_DSN must target disposable PostgreSQL",
        allow_module_level=True,
    )
_DSN_PARTS = conninfo_to_dict(DSN)
if (
    _DSN_PARTS.get("dbname") != "kdo_engineering_test"
    or _DSN_PARTS.get("host") not in {"localhost", "127.0.0.1", "::1"}
):
    pytest.skip(
        "Refusing decision outcome migrations outside local kdo_engineering_test",
        allow_module_level=True,
    )

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = (
    "029_decision_outcomes_and_learning.sql",
    "030_production_tenant_security.sql",
    "20261209150400_decision_outcome_evidence_classification.sql",
)


def test_decision_outcomes_schema_classifies_execution_receipts_separately():
    """Apply the legacy schema and verify the additive evidence classification."""
    with psycopg.connect(DSN, row_factory=dict_row) as conn:
        with conn.transaction():
            conn.execute("CREATE SCHEMA IF NOT EXISTS auth")
            conn.execute(
                """
                CREATE OR REPLACE FUNCTION auth.uid()
                RETURNS uuid
                LANGUAGE sql STABLE
                AS $$ SELECT NULL::uuid $$
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS public.workspace_members (
                    user_id TEXT,
                    workspace_id TEXT,
                    accepted_at TIMESTAMPTZ
                )
                """
            )
            conn.execute(
                "ALTER TABLE public.workspace_members "
                "ADD COLUMN IF NOT EXISTS accepted_at TIMESTAMPTZ"
            )
            for name in MIGRATIONS:
                sql = (ROOT / "migrations" / name).read_text(encoding="utf-8")
                conn.execute(sql, prepare=False)

            columns = {
                row["column_name"]
                for row in conn.execute(
                    """
                    SELECT column_name
                      FROM information_schema.columns
                     WHERE table_schema = 'public'
                       AND table_name = 'decision_outcomes'
                    """
                ).fetchall()
            }
            assert {"verified", "outcome_kind", "evidence_refs", "provenance"} <= columns

            rls = conn.execute(
                """
                SELECT relrowsecurity
                  FROM pg_class
                 WHERE oid = 'public.decision_outcomes'::regclass
                """
            ).fetchone()
            assert rls["relrowsecurity"] is True

            policies = {
                row["policyname"]
                for row in conn.execute(
                    """
                    SELECT policyname
                      FROM pg_policies
                     WHERE schemaname = 'public'
                       AND tablename = 'decision_outcomes'
                    """
                ).fetchall()
            }
            assert "decision_outcomes_workspace_select" in policies
            assert "decision_outcomes_workspace_insert" not in policies

            legacy_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO public.decision_outcomes
                    (decision_id, workspace_id, outcome, source)
                VALUES (%s, %s, 'success', 'legacy-fixture')
                """,
                (f"decision-{legacy_id}", f"workspace-{legacy_id}"),
            )
            legacy = conn.execute(
                """
                SELECT verified, outcome_kind, evidence_refs, provenance
                  FROM public.decision_outcomes
                 WHERE decision_id = %s
                """,
                (f"decision-{legacy_id}",),
            ).fetchone()
            assert legacy == {
                "verified": False,
                "outcome_kind": "legacy",
                "evidence_refs": [],
                "provenance": {},
            }

            receipt_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO public.decision_outcomes
                    (decision_id, workspace_id, outcome, source, verified,
                     outcome_kind, evidence_refs, provenance)
                VALUES (%s, %s, 'success', 'receipt-test', TRUE,
                        'execution_receipt', '["execution_ledger:exec-1"]'::jsonb,
                        '{"execution_id":"exec-1"}'::jsonb)
                """,
                (f"decision-{receipt_id}", f"workspace-{receipt_id}"),
            )

            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        """
                        INSERT INTO public.decision_outcomes
                            (decision_id, workspace_id, outcome, score, source,
                             verified, outcome_kind, evidence_refs)
                        VALUES (%s, %s, 'success', 0.95, 'receipt-test',
                                TRUE, 'execution_receipt', '["execution_ledger:exec-2"]'::jsonb)
                        """,
                        (f"decision-invalid-score-{receipt_id}", f"workspace-{receipt_id}"),
                    )

            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        """
                        INSERT INTO public.decision_outcomes
                            (decision_id, workspace_id, outcome, source,
                             verified, outcome_kind, evidence_refs)
                        VALUES (%s, %s, 'success', 'receipt-test',
                                TRUE, 'execution_receipt', '[]'::jsonb)
                        """,
                        (f"decision-no-evidence-{receipt_id}", f"workspace-{receipt_id}"),
                    )

            business_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO public.decision_outcomes
                    (decision_id, workspace_id, outcome, source, verified,
                     outcome_kind, evidence_refs, provenance)
                VALUES (%s, %s, 'success', 'server-business-verifier', TRUE,
                        'business_outcome', '["analytics:outcome-1"]'::jsonb,
                        '{"verified_by":"server_business_outcome_verifier"}'::jsonb)
                """,
                (f"decision-business-{business_id}", f"workspace-{business_id}"),
            )

            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        """
                        INSERT INTO public.decision_outcomes
                            (decision_id, workspace_id, outcome, source, verified,
                             outcome_kind, evidence_refs, provenance)
                        VALUES (%s, %s, 'success', 'caller-claimed', TRUE,
                                'business_outcome', '["caller:outcome"]'::jsonb,
                                '{"verified_by":"caller"}'::jsonb)
                        """,
                        (f"decision-forged-business-{business_id}", f"workspace-{business_id}"),
                    )

            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        """
                        INSERT INTO public.decision_outcomes
                            (decision_id, workspace_id, outcome, source, verified,
                             outcome_kind, evidence_refs, provenance)
                        VALUES (%s, 'platform', 'success', 'server-business-verifier', TRUE,
                                'business_outcome', '["analytics:platform-outcome"]'::jsonb,
                                '{"verified_by":"server_business_outcome_verifier"}'::jsonb)
                        """,
                        (f"decision-platform-business-{business_id}",),
                    )
            # This test targets an ephemeral, loopback-only CI database.
