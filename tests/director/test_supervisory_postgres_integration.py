"""Disposable-PostgreSQL acceptance tests for migration 197.

These tests are intentionally skipped unless DIRECTOR_SUPERVISOR_TEST_DATABASE_URL
points to an isolated test database. CI supplies an ephemeral PostgreSQL service;
they must never point at the live KDO Supabase project.
"""
from __future__ import annotations

import hashlib
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import psycopg
import pytest
from psycopg.types.json import Jsonb


ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations" / "197_director_persistent_supervisor_state.sql"
MIGRATION_FIX = ROOT / "migrations" / "198_director_supervisor_digest_delimiter.sql"
MIGRATION_RECEIPT_IDENTITY = ROOT / "migrations" / "199_director_supervisor_cycle_scoped_receipts.sql"


@pytest.fixture(scope="session")
def supervisor_pg_dsn():
    dsn = os.getenv("DIRECTOR_SUPERVISOR_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("isolated_supervisor_postgres_not_configured")

    with psycopg.connect(dsn, autocommit=True) as conn:
        for role in ("anon", "authenticated"):
            exists = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
            ).fetchone()
            if not exists:
                conn.execute(f"CREATE ROLE {role} NOLOGIN")
        exists = conn.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = 'service_role'"
        ).fetchone()
        if not exists:
            conn.execute("CREATE ROLE service_role NOLOGIN BYPASSRLS")
        else:
            conn.execute("ALTER ROLE service_role BYPASSRLS")

        # The database is an ephemeral PostgreSQL service owned by the CI job.
        # Applying the migration here tests real DDL/RPC behavior, not SQL text.
        conn.execute(MIGRATION.read_text(encoding="utf-8"))
        conn.execute(MIGRATION_FIX.read_text(encoding="utf-8"))
        conn.execute(MIGRATION_RECEIPT_IDENTITY.read_text(encoding="utf-8"))

    return dsn


def _reserve(
    conn,
    *,
    supervisor_id: str,
    scope_type: str,
    scope_id: str,
    workspace_id: str | None,
    expected_version: int,
    cycle_id: str,
    idempotency_key: str,
    fingerprint: str,
):
    return conn.execute(
        """
        SELECT public.reserve_director_supervisor_cycle(
            %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        """,
        (
            supervisor_id, scope_type, scope_id, workspace_id, "test-policy/v1",
            expected_version, cycle_id, idempotency_key, fingerprint,
        ),
    ).fetchone()[0]


def _reconcile(
    conn,
    *,
    supervisor_id: str,
    scope_type: str,
    scope_id: str,
    cycle_id: str,
    expected_version: int,
    idempotency_key: str,
    actor_id: str,
    evidence_refs: list[str],
    reason_code: str = "operator_confirmed_cycle_not_committed",
):
    return conn.execute(
        """
        SELECT public.reconcile_director_supervisor_unknown_cycle(
            %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        """,
        (
            supervisor_id, scope_type, scope_id, cycle_id, expected_version,
            idempotency_key, actor_id, Jsonb(evidence_refs), reason_code,
        ),
    ).fetchone()[0]


def _digest(receipt_ids: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(receipt_ids)).encode("utf-8")).hexdigest()


def _receipt(
    receipt_id: str,
    *,
    source_scope_type: str = "platform",
    source_scope_id: str = "platform",
    source_workspace_id: str | None = None,
) -> dict:
    return {
        "receipt_id": receipt_id,
        "source_scope_type": source_scope_type,
        "source_scope_id": source_scope_id,
        "source_workspace_id": source_workspace_id,
        "producer_id": "test-platform-reader",
        "contract_name": "platform.snapshot/v1",
        "source_version": "revision:1",
        "observed_at": "2026-12-03T00:00:00+00:00",
        "disposition": "accepted",
        "evidence_ref": f"test-evidence:{receipt_id}",
        "correlation_id": f"test-correlation:{receipt_id}",
        "metadata": {},
    }


def _commit(
    conn,
    *,
    supervisor_id: str,
    scope_type: str,
    scope_id: str,
    cycle_id: str,
    expected_version: int,
    checkpoint_id: str,
    assessment_id: str,
    receipts: list[dict],
    receipt_ids: list[str],
    assessment_status: str = "complete",
    assessment_payload: dict | None = None,
    source_cursors: dict | None = None,
):
    if assessment_payload is None:
        assessment_payload = {"reason_codes": [], "unknowns": [], "authority": "untrusted"}
    if source_cursors is None:
        source_cursors = {"platform_state": "revision:1"}
    return conn.execute(
        """
        SELECT public.commit_director_supervisor_cycle(
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        """,
        (
            supervisor_id, scope_type, scope_id, cycle_id, expected_version,
            checkpoint_id, assessment_id, assessment_status, _digest(receipt_ids),
            Jsonb(receipts), Jsonb(receipt_ids), Jsonb(assessment_payload),
            Jsonb(source_cursors),
        ),
    ).fetchone()[0]


def test_reservation_idempotency_cas_and_running_fence(supervisor_pg_dsn):
    supervisor_id = f"supervisor-{uuid.uuid4().hex}"
    cycle_id = f"cycle-{uuid.uuid4().hex}"
    fingerprint = "a" * 64

    with psycopg.connect(supervisor_pg_dsn) as conn:
        first = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", workspace_id="ws-a", expected_version=0,
            cycle_id=cycle_id, idempotency_key="same-key", fingerprint=fingerprint,
        )
        conn.commit()
        assert first == {
            "replayed": False, "cycle_id": cycle_id, "status": "running", "version": 1
        }

        replay = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", workspace_id="ws-a", expected_version=0,
            cycle_id=f"{cycle_id}-replay", idempotency_key="same-key",
            fingerprint=fingerprint,
        )
        conn.commit()
        assert replay["replayed"] is True
        assert replay["cycle_id"] == cycle_id

        with pytest.raises(psycopg.Error, match="director_supervisor_cycle_idempotency_conflict"):
            _reserve(
                conn, supervisor_id=supervisor_id, scope_type="workspace",
                scope_id="ws-a", workspace_id="ws-a", expected_version=0,
                cycle_id=f"{cycle_id}-conflict", idempotency_key="same-key",
                fingerprint="b" * 64,
            )
        conn.rollback()

        stale = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", workspace_id="ws-a", expected_version=0,
            cycle_id=f"{cycle_id}-stale", idempotency_key="new-key",
            fingerprint="c" * 64,
        )
        conn.commit()
        assert stale["conflict"] is True
        assert stale["actual_version"] == 1

        concurrent = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", workspace_id="ws-a", expected_version=1,
            cycle_id=f"{cycle_id}-second", idempotency_key="second-key",
            fingerprint="d" * 64,
        )
        conn.commit()
        assert concurrent == {
            "conflict": True, "reason": "supervisor_cycle_already_running"
        }


def test_commit_is_atomic_replayable_and_unknown_blocks_new_cycles(supervisor_pg_dsn):
    supervisor_id = f"supervisor-{uuid.uuid4().hex}"
    first_cycle = f"cycle-{uuid.uuid4().hex}"

    with psycopg.connect(supervisor_pg_dsn) as conn:
        reserved = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", workspace_id="ws-a", expected_version=0,
            cycle_id=first_cycle, idempotency_key="cycle-one", fingerprint="a" * 64,
        )
        conn.commit()
        assert reserved["version"] == 1

        first_receipt = _receipt("receipt-one")
        committed = _commit(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", cycle_id=first_cycle, expected_version=1,
            checkpoint_id=f"checkpoint:{first_cycle}",
            assessment_id=f"assessment:{first_cycle}",
            receipts=[first_receipt], receipt_ids=["receipt-one"],
        )
        conn.commit()
        assert committed["committed"] is True
        assert committed["version"] == 2

        replay = _commit(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", cycle_id=first_cycle, expected_version=1,
            checkpoint_id=f"checkpoint:{first_cycle}",
            assessment_id=f"assessment:{first_cycle}",
            receipts=[first_receipt], receipt_ids=["receipt-one"],
        )
        conn.commit()
        assert replay["replayed"] is True

        # A replay must match the full immutable commit, not only the
        # checkpoint/assessment IDs and receipt-ID digest.
        with pytest.raises(psycopg.Error, match="director_supervisor_cycle_commit_idempotency_conflict"):
            _commit(
                conn, supervisor_id=supervisor_id, scope_type="workspace",
                scope_id="ws-a", cycle_id=first_cycle, expected_version=1,
                checkpoint_id=f"checkpoint:{first_cycle}",
                assessment_id=f"assessment:{first_cycle}",
                receipts=[first_receipt], receipt_ids=["receipt-one"],
                assessment_status="partial",
            )
        conn.rollback()

        changed_receipt = {**first_receipt, "source_version": "revision:tampered"}
        with pytest.raises(psycopg.Error, match="director_supervisor_cycle_commit_idempotency_conflict"):
            _commit(
                conn, supervisor_id=supervisor_id, scope_type="workspace",
                scope_id="ws-a", cycle_id=first_cycle, expected_version=1,
                checkpoint_id=f"checkpoint:{first_cycle}",
                assessment_id=f"assessment:{first_cycle}",
                receipts=[changed_receipt], receipt_ids=["receipt-one"],
            )
        conn.rollback()

        changed_assessment = {
            "reason_codes": ["different"],
            "unknowns": [],
            "authority": "untrusted",
        }
        with pytest.raises(psycopg.Error, match="director_supervisor_cycle_commit_idempotency_conflict"):
            _commit(
                conn, supervisor_id=supervisor_id, scope_type="workspace",
                scope_id="ws-a", cycle_id=first_cycle, expected_version=1,
                checkpoint_id=f"checkpoint:{first_cycle}",
                assessment_id=f"assessment:{first_cycle}",
                receipts=[first_receipt], receipt_ids=["receipt-one"],
                assessment_payload=changed_assessment,
            )
        conn.rollback()

        authority = conn.execute(
            """
            SELECT assessment_payload->>'authority',
                   assessment_payload->>'grants_execution_authority'
              FROM public.director_supervisor_assessments
             WHERE cycle_id = %s
            """,
            (first_cycle,),
        ).fetchone()
        assert authority == ("advisory", "false")

        second_cycle = f"cycle-{uuid.uuid4().hex}"
        second_reservation = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", workspace_id="ws-a", expected_version=2,
            cycle_id=second_cycle, idempotency_key="cycle-two", fingerprint="e" * 64,
        )
        conn.commit()
        assert second_reservation["version"] == 3

        bad_receipt = _receipt("receipt-rolled-back")
        with pytest.raises(psycopg.Error, match="director_supervisor_checkpoint_receipt_set_mismatch"):
            _commit(
                conn, supervisor_id=supervisor_id, scope_type="workspace",
                scope_id="ws-a", cycle_id=second_cycle, expected_version=3,
                checkpoint_id=f"checkpoint:{second_cycle}",
                assessment_id=f"assessment:{second_cycle}",
                receipts=[bad_receipt], receipt_ids=["receipt-not-present"],
            )
        conn.rollback()

        persisted = conn.execute(
            """
            SELECT s.version, s.status, c.status,
                   (SELECT count(*) FROM public.director_supervisor_observation_receipts r
                     WHERE r.cycle_id = c.cycle_id),
                   (SELECT count(*) FROM public.director_supervisor_checkpoints p
                     WHERE p.cycle_id = c.cycle_id),
                   (SELECT count(*) FROM public.director_supervisor_assessments a
                     WHERE a.cycle_id = c.cycle_id)
              FROM public.director_supervisors s
              JOIN public.director_supervisor_cycles c
                ON c.cycle_id = s.last_cycle_id
             WHERE s.supervisor_id = %s AND s.scope_type = 'workspace' AND s.scope_id = 'ws-a'
            """,
            (supervisor_id,),
        ).fetchone()
        assert persisted == (3, "running", "running", 0, 0, 0)

        unknown = conn.execute(
            """
            SELECT public.mark_director_supervisor_cycle_unknown(
                %s, 'workspace', 'ws-a', %s, 3, 'test_interruption'
            )
            """,
            (supervisor_id, second_cycle),
        ).fetchone()[0]
        conn.commit()
        assert unknown["status"] == "outcome_unknown"
        assert unknown["version"] == 4

        unknown_replay = conn.execute(
            """
            SELECT public.mark_director_supervisor_cycle_unknown(
                %s, 'workspace', 'ws-a', %s, 3, 'test_interruption'
            )
            """,
            (supervisor_id, second_cycle),
        ).fetchone()[0]
        conn.commit()
        assert unknown_replay["replayed"] is True

        blocked = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", workspace_id="ws-a", expected_version=4,
            cycle_id=f"{second_cycle}-blocked", idempotency_key="cycle-three",
            fingerprint="f" * 64,
        )
        conn.commit()
        assert blocked["conflict"] is True
        assert blocked["reason"] == "supervisor_outcome_unknown_requires_reconciliation"



def test_digest_uses_newline_between_multiple_receipts(supervisor_pg_dsn):
    supervisor_id = f"supervisor-{uuid.uuid4().hex}"
    cycle_id = f"cycle-{uuid.uuid4().hex}"
    receipts = [_receipt("receipt-z"), _receipt("receipt-a")]
    receipt_ids = ["receipt-z", "receipt-a"]

    with psycopg.connect(supervisor_pg_dsn) as conn:
        reserved = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="platform",
            scope_id="platform", workspace_id=None, expected_version=0,
            cycle_id=cycle_id, idempotency_key="multiple-receipt-digest",
            fingerprint="b" * 64,
        )
        conn.commit()
        assert reserved["version"] == 1

        committed = _commit(
            conn, supervisor_id=supervisor_id, scope_type="platform",
            scope_id="platform", cycle_id=cycle_id, expected_version=1,
            checkpoint_id=f"checkpoint:{cycle_id}",
            assessment_id=f"assessment:{cycle_id}",
            receipts=receipts, receipt_ids=receipt_ids,
        )
        conn.commit()
        assert committed["committed"] is True
        assert committed["version"] == 2

        # The committed replay path performs the same digest validation before
        # comparing the full persisted receipt facts.
        replay = _commit(
            conn, supervisor_id=supervisor_id, scope_type="platform",
            scope_id="platform", cycle_id=cycle_id, expected_version=1,
            checkpoint_id=f"checkpoint:{cycle_id}",
            assessment_id=f"assessment:{cycle_id}",
            receipts=receipts, receipt_ids=receipt_ids,
        )
        conn.commit()
        assert replay["replayed"] is True

def test_cross_workspace_source_receipt_is_rejected_by_database(supervisor_pg_dsn):
    supervisor_id = f"supervisor-{uuid.uuid4().hex}"
    cycle_id = f"cycle-{uuid.uuid4().hex}"

    with psycopg.connect(supervisor_pg_dsn) as conn:
        _reserve(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", workspace_id="ws-a", expected_version=0,
            cycle_id=cycle_id, idempotency_key="cycle-one", fingerprint="a" * 64,
        )
        conn.commit()

        foreign_receipt = _receipt(
            "receipt-from-ws-b", source_scope_type="workspace",
            source_scope_id="ws-b", source_workspace_id="ws-b",
        )
        with pytest.raises(psycopg.errors.CheckViolation, match="director_supervisor_receipts_source_access_scope"):
            _commit(
                conn, supervisor_id=supervisor_id, scope_type="workspace",
                scope_id="ws-a", cycle_id=cycle_id, expected_version=1,
                checkpoint_id=f"checkpoint:{cycle_id}",
                assessment_id=f"assessment:{cycle_id}",
                receipts=[foreign_receipt], receipt_ids=["receipt-from-ws-b"],
            )
        conn.rollback()

        counts = conn.execute(
            """
            SELECT
              (SELECT count(*) FROM public.director_supervisor_observation_receipts WHERE cycle_id = %s),
              (SELECT count(*) FROM public.director_supervisor_checkpoints WHERE cycle_id = %s),
              (SELECT count(*) FROM public.director_supervisor_assessments WHERE cycle_id = %s)
            """,
            (cycle_id, cycle_id, cycle_id),
        ).fetchone()
        assert counts == (0, 0, 0)


def test_table_and_rpc_privileges_are_least_privilege(supervisor_pg_dsn):
    with psycopg.connect(supervisor_pg_dsn) as conn:
        functions = (
            "public.reserve_director_supervisor_cycle(text,text,text,text,text,bigint,text,text,text)",
            "public.commit_director_supervisor_cycle(text,text,text,text,bigint,text,text,text,text,jsonb,jsonb,jsonb,jsonb)",
            "public.mark_director_supervisor_cycle_unknown(text,text,text,text,bigint,text)",
            "public.reconcile_director_supervisor_unknown_cycle(text,text,text,text,bigint,text,text,jsonb,text)",
        )
        table_names = (
            "public.director_supervisors",
            "public.director_supervisor_cycles",
            "public.director_supervisor_cycle_transitions",
            "public.director_supervisor_observation_receipts",
            "public.director_supervisor_checkpoints",
            "public.director_supervisor_assessments",
        )
        table_owner = conn.execute(
            "SELECT relowner FROM pg_class WHERE oid = 'public.director_supervisors'::regclass"
        ).fetchone()[0]

        # SECURITY DEFINER RPCs must run as the migration/table owner. This
        # makes the privileged write boundary explicit and catches migrations
        # accidentally created under a role that cannot own the private tables.
        # The fixed search_path keeps caller-controlled schemas out of name
        # resolution while the table/function names remain schema-qualified.
        for signature in functions:
            security = conn.execute(
                """
                SELECT proowner, prosecdef, COALESCE(proconfig, ARRAY[]::text[])
                  FROM pg_proc
                 WHERE oid = %s::regprocedure
                """,
                (signature,),
            ).fetchone()
            assert security is not None
            function_owner, security_definer, settings = security
            assert function_owner == table_owner
            assert security_definer is True
            assert "search_path=pg_catalog, public, pg_temp" in settings
            assert conn.execute(
                "SELECT has_function_privilege('service_role', %s, 'EXECUTE')",
                (signature,),
            ).fetchone()[0] is True
            for role in ("anon", "authenticated"):
                assert conn.execute(
                    "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                    (role, signature),
                ).fetchone()[0] is False

        for table in table_names:
            row_security, force_row_security = conn.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = %s::regclass",
                (table,),
            ).fetchone()
            assert row_security is True
            assert force_row_security is False
            assert conn.execute(
                "SELECT has_table_privilege('service_role', %s, 'SELECT')",
                (table,),
            ).fetchone()[0] is True
            for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                assert conn.execute(
                    "SELECT has_table_privilege('service_role', %s, %s)",
                    (table, privilege),
                ).fetchone()[0] is False
            for role in ("anon", "authenticated"):
                assert conn.execute(
                    "SELECT has_table_privilege(%s, %s, 'SELECT')",
                    (role, table),
                ).fetchone()[0] is False

def test_service_role_can_execute_all_supervisor_rpcs(supervisor_pg_dsn):
    supervisor_id = f"supervisor-{uuid.uuid4().hex}"
    first_cycle = f"cycle-{uuid.uuid4().hex}"
    second_cycle = f"cycle-{uuid.uuid4().hex}"

    with psycopg.connect(supervisor_pg_dsn) as conn:
        conn.execute("SET ROLE service_role")
        reserved = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-service", workspace_id="ws-service", expected_version=0,
            cycle_id=first_cycle, idempotency_key="service-role-one",
            fingerprint="a" * 64,
        )
        assert reserved["status"] == "running"
        conn.commit()

        receipt = _receipt("service-role-receipt")
        committed = _commit(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-service", cycle_id=first_cycle, expected_version=1,
            checkpoint_id=f"checkpoint:{first_cycle}",
            assessment_id=f"assessment:{first_cycle}",
            receipts=[receipt], receipt_ids=["service-role-receipt"],
        )
        assert committed["committed"] is True
        conn.commit()

        reserved_again = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-service", workspace_id="ws-service", expected_version=2,
            cycle_id=second_cycle, idempotency_key="service-role-two",
            fingerprint="b" * 64,
        )
        assert reserved_again["status"] == "running"
        conn.commit()

        unknown = conn.execute(
            """
            SELECT public.mark_director_supervisor_cycle_unknown(
                %s, 'workspace', 'ws-service', %s, 3, 'service_role_test'
            )
            """,
            (supervisor_id, second_cycle),
        ).fetchone()[0]
        assert unknown["status"] == "outcome_unknown"
        conn.commit()
        reconciled = _reconcile(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-service", cycle_id=second_cycle, expected_version=4,
            idempotency_key="service-role-reconcile", actor_id="trusted-owner",
            evidence_refs=["operator:service-role-review"],
        )
        assert reconciled["status"] == "failed"
        assert reconciled["version"] == 5
        conn.commit()


def test_anon_and_authenticated_cannot_invoke_supervisor_rpcs(supervisor_pg_dsn):
    calls = (
        (
            "SELECT public.reserve_director_supervisor_cycle(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            ("forbidden", "workspace", "ws-forbidden", "ws-forbidden", "v1", 0, "cycle-forbidden", "idem", "a" * 64),
        ),
        (
            "SELECT public.commit_director_supervisor_cycle(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            ("forbidden", "workspace", "ws-forbidden", "cycle-forbidden", 0,
             "checkpoint-forbidden", "assessment-forbidden", "complete", "a" * 64,
             Jsonb([]), Jsonb([]), Jsonb({}), Jsonb({})),
        ),
        (
            "SELECT public.mark_director_supervisor_cycle_unknown(%s,%s,%s,%s,%s,%s)",
            ("forbidden", "workspace", "ws-forbidden", "cycle-forbidden", 0, "forbidden"),
        ),
        (
            "SELECT public.reconcile_director_supervisor_unknown_cycle(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            ("forbidden", "workspace", "ws-forbidden", "cycle-forbidden", 0,
             "reconciliation-key", "attacker", Jsonb(["forged:evidence"]), "forged"),
        ),
    )
    for role in ("anon", "authenticated"):
        for statement, params in calls:
            with psycopg.connect(supervisor_pg_dsn) as conn:
                conn.execute(f"SET ROLE {role}")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(statement, params)
                conn.rollback()

def test_operator_reconciliation_is_evidence_bound_cas_and_idempotent(supervisor_pg_dsn):
    supervisor_id = f"supervisor-{uuid.uuid4().hex}"
    cycle_id = f"cycle-{uuid.uuid4().hex}"
    evidence_refs = ["audit:cycle-checked", "operator:decision-42"]

    with psycopg.connect(supervisor_pg_dsn) as conn:
        reserved = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", workspace_id="ws-a", expected_version=0,
            cycle_id=cycle_id, idempotency_key="cycle-start", fingerprint="a" * 64,
        )
        conn.commit()
        assert reserved["version"] == 1

        unknown = conn.execute(
            """
            SELECT public.mark_director_supervisor_cycle_unknown(
                %s, 'workspace', 'ws-a', %s, 1, 'worker_interrupted'
            )
            """,
            (supervisor_id, cycle_id),
        ).fetchone()[0]
        conn.commit()
        assert unknown["status"] == "outcome_unknown"
        assert unknown["version"] == 2

        with pytest.raises(psycopg.Error, match="director_supervisor_reconciliation_version_conflict"):
            _reconcile(
                conn, supervisor_id=supervisor_id, scope_type="workspace",
                scope_id="ws-a", cycle_id=cycle_id, expected_version=1,
                idempotency_key="operator-decision-1", actor_id="owner-1",
                evidence_refs=evidence_refs,
            )
        conn.rollback()

        resolved = _reconcile(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", cycle_id=cycle_id, expected_version=2,
            idempotency_key="operator-decision-1", actor_id="owner-1",
            evidence_refs=evidence_refs,
        )
        conn.commit()
        assert resolved == {
            "cycle_id": cycle_id, "status": "failed", "version": 3, "replayed": False
        }

        replay = _reconcile(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", cycle_id=cycle_id, expected_version=2,
            idempotency_key="operator-decision-1", actor_id="owner-1",
            evidence_refs=evidence_refs,
        )
        conn.commit()
        assert replay == {
            "cycle_id": cycle_id, "status": "failed", "version": 3, "replayed": True
        }

        with pytest.raises(psycopg.Error, match="director_supervisor_reconciliation_idempotency_conflict"):
            _reconcile(
                conn, supervisor_id=supervisor_id, scope_type="workspace",
                scope_id="ws-a", cycle_id=cycle_id, expected_version=2,
                idempotency_key="operator-decision-1", actor_id="owner-1",
                evidence_refs=["audit:changed"],
            )
        conn.rollback()

        rows = conn.execute(
            """
            SELECT c.status, s.status, s.version, t.sequence_number,
                   t.from_status, t.to_status, t.actor_type, t.actor_id,
                   t.reason_code, t.reconciliation_evidence_refs
              FROM public.director_supervisor_cycles c
              JOIN public.director_supervisors s
                ON s.supervisor_id = c.supervisor_id
               AND s.scope_type = c.scope_type AND s.scope_id = c.scope_id
              JOIN public.director_supervisor_cycle_transitions t
                ON t.cycle_id = c.cycle_id
             WHERE c.cycle_id = %s AND t.sequence_number = 4
            """,
            (cycle_id,),
        ).fetchone()
        assert rows == (
            "failed", "failed", 3, 4, "outcome_unknown", "failed",
            "operator", "owner-1", "operator_confirmed_cycle_not_committed",
            Jsonb(evidence_refs).obj,
        )


def test_operator_reconciliation_requires_evidence_and_current_scope(supervisor_pg_dsn):
    supervisor_id = f"supervisor-{uuid.uuid4().hex}"
    cycle_id = f"cycle-{uuid.uuid4().hex}"
    with psycopg.connect(supervisor_pg_dsn) as conn:
        _reserve(
            conn, supervisor_id=supervisor_id, scope_type="workspace",
            scope_id="ws-a", workspace_id="ws-a", expected_version=0,
            cycle_id=cycle_id, idempotency_key="cycle-start", fingerprint="a" * 64,
        )
        conn.commit()
        conn.execute(
            """
            SELECT public.mark_director_supervisor_cycle_unknown(
                %s, 'workspace', 'ws-a', %s, 1, 'interrupted'
            )
            """,
            (supervisor_id, cycle_id),
        )
        conn.commit()

        with pytest.raises(psycopg.Error, match="director_supervisor_reconciliation_evidence_count_invalid"):
            _reconcile(
                conn, supervisor_id=supervisor_id, scope_type="workspace",
                scope_id="ws-a", cycle_id=cycle_id, expected_version=2,
                idempotency_key="operator-decision-2", actor_id="owner-1",
                evidence_refs=[],
            )
        conn.rollback()

        with pytest.raises(psycopg.Error, match="director_supervisor_reconciliation_scope_not_found"):
            _reconcile(
                conn, supervisor_id=supervisor_id, scope_type="workspace",
                scope_id="ws-b", cycle_id=cycle_id, expected_version=2,
                idempotency_key="operator-decision-2", actor_id="owner-1",
                evidence_refs=["audit:confirmed"],
            )
        conn.rollback()

        current = conn.execute(
            "SELECT status, version FROM public.director_supervisors WHERE supervisor_id = %s",
            (supervisor_id,),
        ).fetchone()
        assert current == ("outcome_unknown", 2)


def test_operator_reconciliation_rpc_requires_service_role(supervisor_pg_dsn):
    statement = """
        SELECT public.reconcile_director_supervisor_unknown_cycle(
            %s,%s,%s,%s,%s,%s,%s,%s,%s
        )
    """
    params = (
        "forbidden", "workspace", "ws-forbidden", "cycle-forbidden", 0,
        "reconciliation-key", "attacker", Jsonb(["forged:evidence"]), "forged",
    )
    for role in ("anon", "authenticated"):
        with psycopg.connect(supervisor_pg_dsn) as conn:
            conn.execute(f"SET ROLE {role}")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement, params)
            conn.rollback()


def test_concurrent_supervisor_instances_share_one_idempotent_reservation(supervisor_pg_dsn):
    """Two Director instances racing the same cycle key create one durable cycle."""
    supervisor_id = f"supervisor-{uuid.uuid4().hex}"
    fingerprint = "a" * 64
    barrier = Barrier(2)

    def reserve(instance: int):
        with psycopg.connect(supervisor_pg_dsn) as conn:
            barrier.wait(timeout=5)
            result = _reserve(
                conn,
                supervisor_id=supervisor_id,
                scope_type="workspace",
                scope_id="ws-concurrent",
                workspace_id="ws-concurrent",
                expected_version=0,
                cycle_id=f"cycle-{instance}-{uuid.uuid4().hex}",
                idempotency_key="same-time-window-cycle-key",
                fingerprint=fingerprint,
            )
            conn.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, (1, 2)))

    assert len(results) == 2
    assert all(result["status"] == "running" for result in results)
    assert all(result["version"] == 1 for result in results)
    assert len({result["cycle_id"] for result in results}) == 1
    assert sorted(result["replayed"] for result in results) == [False, True]

    with psycopg.connect(supervisor_pg_dsn) as conn:
        persisted = conn.execute(
            """
            SELECT version, status, last_cycle_id,
                   (SELECT count(*) FROM public.director_supervisor_cycles c
                     WHERE c.supervisor_id = s.supervisor_id
                       AND c.scope_type = s.scope_type AND c.scope_id = s.scope_id)
              FROM public.director_supervisors s
             WHERE supervisor_id = %s AND scope_type = 'workspace'
               AND scope_id = 'ws-concurrent'
            """,
            (supervisor_id,),
        ).fetchone()
    assert persisted[0:2] == (1, "running")
    assert persisted[2] == results[0]["cycle_id"]
    assert persisted[3] == 1


def test_concurrent_supervisor_instances_cannot_reserve_distinct_cycles_at_same_version(supervisor_pg_dsn):
    """CAS fencing serializes independent cycles even when their requests race."""
    supervisor_id = f"supervisor-{uuid.uuid4().hex}"
    barrier = Barrier(2)

    def reserve(instance: int):
        with psycopg.connect(supervisor_pg_dsn) as conn:
            barrier.wait(timeout=5)
            result = _reserve(
                conn,
                supervisor_id=supervisor_id,
                scope_type="workspace",
                scope_id="ws-concurrent-cas",
                workspace_id="ws-concurrent-cas",
                expected_version=0,
                cycle_id=f"cycle-cas-{instance}-{uuid.uuid4().hex}",
                idempotency_key=f"independent-cycle-key-{instance}",
                fingerprint=(str(instance) * 64),
            )
            conn.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, (1, 2)))

    created = [result for result in results if result.get("status") == "running"]
    conflicts = [result for result in results if result.get("conflict") is True]
    assert len(created) == 1
    assert len(conflicts) == 1
    assert conflicts[0]["expected_version"] == 0
    assert conflicts[0]["actual_version"] == 1

    with psycopg.connect(supervisor_pg_dsn) as conn:
        persisted = conn.execute(
            """
            SELECT version, status,
                   (SELECT count(*) FROM public.director_supervisor_cycles c
                     WHERE c.supervisor_id = s.supervisor_id
                       AND c.scope_type = s.scope_type AND c.scope_id = s.scope_id)
              FROM public.director_supervisors s
             WHERE supervisor_id = %s AND scope_type = 'workspace'
               AND scope_id = 'ws-concurrent-cas'
            """,
            (supervisor_id,),
        ).fetchone()
    assert persisted == (1, "running", 1)


def test_same_stable_observation_can_be_committed_in_distinct_cycles(supervisor_pg_dsn):
    """Stable source observation IDs may recur across cycle-scoped receipt journals."""
    supervisor_id = f"supervisor-{uuid.uuid4().hex}"
    first_cycle = f"cycle-{uuid.uuid4().hex}"
    second_cycle = f"cycle-{uuid.uuid4().hex}"
    stable_receipt_id = "platform-service-observation-stable-revision-7"

    with psycopg.connect(supervisor_pg_dsn) as conn:
        first_reservation = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="platform",
            scope_id="platform", workspace_id=None, expected_version=0,
            cycle_id=first_cycle, idempotency_key="observation-cycle-one",
            fingerprint="1" * 64,
        )
        conn.commit()
        assert first_reservation["status"] == "running"

        first_receipt = _receipt(stable_receipt_id)
        first_commit = _commit(
            conn, supervisor_id=supervisor_id, scope_type="platform",
            scope_id="platform", cycle_id=first_cycle, expected_version=1,
            checkpoint_id=f"checkpoint:{first_cycle}",
            assessment_id=f"assessment:{first_cycle}",
            receipts=[first_receipt], receipt_ids=[stable_receipt_id],
        )
        conn.commit()
        assert first_commit["committed"] is True

        second_reservation = _reserve(
            conn, supervisor_id=supervisor_id, scope_type="platform",
            scope_id="platform", workspace_id=None, expected_version=2,
            cycle_id=second_cycle, idempotency_key="observation-cycle-two",
            fingerprint="2" * 64,
        )
        conn.commit()
        assert second_reservation["status"] == "running"

        second_receipt = _receipt(stable_receipt_id)
        second_commit = _commit(
            conn, supervisor_id=supervisor_id, scope_type="platform",
            scope_id="platform", cycle_id=second_cycle, expected_version=3,
            checkpoint_id=f"checkpoint:{second_cycle}",
            assessment_id=f"assessment:{second_cycle}",
            receipts=[second_receipt], receipt_ids=[stable_receipt_id],
        )
        conn.commit()
        assert second_commit["committed"] is True

        persisted = conn.execute(
            """
            SELECT cycle_id, receipt_id
              FROM public.director_supervisor_observation_receipts
             WHERE supervisor_id = %s
               AND scope_type = 'platform'
               AND scope_id = 'platform'
               AND receipt_id = %s
             ORDER BY cycle_id
            """,
            (supervisor_id, stable_receipt_id),
        ).fetchall()
        assert set(persisted) == {
            (first_cycle, stable_receipt_id),
            (second_cycle, stable_receipt_id),
        }
