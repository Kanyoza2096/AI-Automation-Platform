import json
import os
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb


@pytest.fixture()
def revision_database():
    dsn = os.environ.get("DIRECTOR_PLAN_REVISION_TEST_DSN")
    if not dsn:
        pytest.skip("DIRECTOR_PLAN_REVISION_TEST_DSN is not configured")

    migration = Path("migrations/202_director_strategic_plan_revision.sql").read_text()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS public.director_tasks CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.director_mission_admissions CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.director_strategic_plans CASCADE")
        conn.execute("""
            CREATE TABLE public.director_strategic_plans (
                plan_id TEXT PRIMARY KEY,
                objective_id TEXT NOT NULL,
                status TEXT NOT NULL,
                authority TEXT NOT NULL,
                advisory_only BOOLEAN NOT NULL,
                execution_started BOOLEAN NOT NULL,
                tasks_created BOOLEAN NOT NULL,
                source_context_fingerprint TEXT NOT NULL,
                payload JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        conn.execute("""
            CREATE TABLE public.director_mission_admissions (
                workspace_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                plan_id TEXT NOT NULL,
                mission_id TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL,
                task_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (workspace_id, idempotency_key)
            )
        """)
        conn.execute("""
            CREATE TABLE public.director_tasks (
                id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                scope_type TEXT NOT NULL,
                status TEXT NOT NULL,
                payload JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        for role in ("anon", "authenticated", "service_role"):
            exists = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
            ).fetchone()
            if not exists:
                conn.execute(f'CREATE ROLE "{role}" NOLOGIN')
        conn.execute(migration, prepare=False)
        yield conn


def _plan_payload(plan_id, objective_id, fingerprint, revision, criteria=None):
    return {
        "plan_id": plan_id,
        "objective": {
            "objective_id": objective_id,
            "success_criteria": criteria or ["A task lifecycle is independently verifiable."],
            "constraints": ["Remain proposed and advisory-only."],
        },
        "status": "proposed",
        "authority": "none",
        "advisory_only": True,
        "execution_started": False,
        "tasks_created": False,
        "source_context_fingerprint": fingerprint,
        "revision_version": revision,
        "revision_history": [],
    }


def _insert_plan(conn, plan_id, objective_id, fingerprint):
    payload = _plan_payload(plan_id, objective_id, fingerprint, 0)
    conn.execute(
        """
        INSERT INTO public.director_strategic_plans (
            plan_id, objective_id, status, authority, advisory_only,
            execution_started, tasks_created, source_context_fingerprint, payload
        ) VALUES (%s, %s, 'proposed', 'none', TRUE, FALSE, FALSE, %s, %s)
        """,
        (plan_id, objective_id, fingerprint, Jsonb(payload)),
    )


def test_revision_rpc_updates_existing_plan_and_rejects_stale_or_admitted_records(revision_database):
    conn = revision_database
    plan_id = "dplan-revision-test"
    objective_id = "obj-revision-test"
    old_fingerprint = "a" * 64
    new_fingerprint = "b" * 64
    _insert_plan(conn, plan_id, objective_id, old_fingerprint)

    payload = _plan_payload(
        plan_id, objective_id, new_fingerprint, 1,
        ["Task submission persists a durable ID.", "Results retain source provenance."],
    )
    receipt = conn.execute(
        """
        SELECT public.revise_director_strategic_plan(%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            plan_id, old_fingerprint, new_fingerprint, objective_id,
            0, 1, Jsonb(payload),
        ),
    ).fetchone()[0]
    assert receipt["updated"] is True
    assert receipt["plan_id"] == plan_id

    row = conn.execute(
        """
        SELECT plan_id, objective_id, status, authority, advisory_only,
               execution_started, tasks_created, source_context_fingerprint,
               revision_number, payload
          FROM public.director_strategic_plans
         WHERE plan_id = %s
        """,
        (plan_id,),
    ).fetchone()
    assert row[:9] == (
        plan_id, objective_id, "proposed", "none", True, False, False,
        new_fingerprint, 1,
    )
    assert row[9]["revision_version"] == 1
    assert len(row[9]["objective"]["success_criteria"]) == 2

    stale = conn.execute(
        """
        SELECT public.revise_director_strategic_plan(%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            plan_id, old_fingerprint, "c" * 64, objective_id,
            0, 1, Jsonb(_plan_payload(plan_id, objective_id, "c" * 64, 1)),
        ),
    ).fetchone()[0]
    assert stale == {"updated": False, "error": "strategic_plan_revision_conflict"}

    conn.execute(
        """
        INSERT INTO public.director_mission_admissions (
            workspace_id, idempotency_key, plan_id, mission_id, request_fingerprint
        ) VALUES ('ws-test', 'admission-test', %s, 'mission-test', %s)
        """,
        (plan_id, "d" * 64),
    )
    admitted = conn.execute(
        """
        SELECT public.revise_director_strategic_plan(%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            plan_id, new_fingerprint, "e" * 64, objective_id,
            1, 2, Jsonb(_plan_payload(plan_id, objective_id, "e" * 64, 2)),
        ),
    ).fetchone()[0]
    assert admitted == {"updated": False, "error": "strategic_plan_already_admitted"}


def test_mission_staging_locks_current_plan_and_rejects_old_revision_payload(revision_database):
    conn = revision_database
    plan_id = "dplan-stage-test"
    objective_id = "obj-stage-test"
    fingerprint = "f" * 64
    _insert_plan(conn, plan_id, objective_id, fingerprint)

    task = {
        "id": "task-stage-test",
        "workspace_id": "ws-stage-test",
        "status": "approval_required",
        "created_at": "2026-12-04T00:00:00+00:00",
        "payload": {
            "id": "task-stage-test",
            "workspace_id": "ws-stage-test",
            "scope_type": "workspace",
            "status": "approval_required",
            "mission_id": "mission-stage-test",
            "condition_fingerprint": fingerprint,
            "strategic_plan_revision_version": 0,
        },
    }
    result = conn.execute(
        """
        SELECT public.stage_director_mission(%s, %s, %s, %s, %s, %s)
        """,
        (
            "ws-stage-test", "stage-idempotency-1", plan_id, "mission-stage-test",
            "1" * 64, Jsonb([task]),
        ),
    ).fetchone()[0]
    assert result["replayed"] is False
    assert result["task_ids"] == ["task-stage-test"]

    replay = conn.execute(
        """
        SELECT public.stage_director_mission(%s, %s, %s, %s, %s, %s)
        """,
        (
            "ws-stage-test", "stage-idempotency-1", plan_id, "mission-stage-test",
            "1" * 64, Jsonb([task]),
        ),
    ).fetchone()[0]
    assert replay["replayed"] is True
    assert replay["task_ids"] == ["task-stage-test"]

    assert conn.execute(
        "SELECT count(*) FROM public.director_tasks WHERE id = %s",
        ("task-stage-test",),
    ).fetchone()[0] == 1

    stale_plan_id = "dplan-stage-stale-test"
    stale_objective_id = "obj-stage-stale-test"
    old_fingerprint = "2" * 64
    new_fingerprint = "3" * 64
    _insert_plan(conn, stale_plan_id, stale_objective_id, old_fingerprint)
    revised_payload = _plan_payload(
        stale_plan_id, stale_objective_id, new_fingerprint, 1
    )
    receipt = conn.execute(
        """
        SELECT public.revise_director_strategic_plan(%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            stale_plan_id, old_fingerprint, new_fingerprint,
            stale_objective_id, 0, 1, Jsonb(revised_payload),
        ),
    ).fetchone()[0]
    assert receipt["updated"] is True

    stale_task = {
        **task,
        "id": "task-stage-stale-test",
        "payload": {
            **task["payload"],
            "id": "task-stage-stale-test",
            "mission_id": "mission-stage-stale-test",
            "condition_fingerprint": old_fingerprint,
            "strategic_plan_revision_version": 0,
        },
    }
    with pytest.raises(psycopg.errors.RaiseException, match="mission_task_contract_invalid"):
        conn.execute(
            """
            SELECT public.stage_director_mission(%s, %s, %s, %s, %s, %s)
            """,
            (
                "ws-stage-stale-test", "stage-stale-idempotency",
                stale_plan_id, "mission-stage-stale-test",
                "4" * 64, Jsonb([stale_task]),
            ),
        )
    assert conn.execute(
        "SELECT count(*) FROM public.director_mission_admissions WHERE plan_id = %s",
        (stale_plan_id,),
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM public.director_tasks WHERE id = %s",
        ("task-stage-stale-test",),
    ).fetchone()[0] == 0


def test_revision_rpc_is_service_role_only_and_migration_is_repeatable(revision_database):
    conn = revision_database
    assert conn.execute(
        """
        SELECT has_function_privilege(
            'service_role',
            'public.revise_director_strategic_plan(text,text,text,text,integer,integer,jsonb)',
            'EXECUTE'
        )
        """
    ).fetchone()[0] is True
    for role in ("anon", "authenticated"):
        assert conn.execute(
            """
            SELECT has_function_privilege(
                %s,
                'public.revise_director_strategic_plan(text,text,text,text,integer,integer,jsonb)',
                'EXECUTE'
            )
            """,
            (role,),
        ).fetchone()[0] is False

    migration = Path("migrations/202_director_strategic_plan_revision.sql").read_text()
    conn.execute(migration, prepare=False)
    assert conn.execute(
        "SELECT count(*) FROM pg_proc WHERE proname = 'revise_director_strategic_plan'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT count(*) FROM pg_proc WHERE proname = 'stage_director_mission'"
    ).fetchone()[0] == 1
