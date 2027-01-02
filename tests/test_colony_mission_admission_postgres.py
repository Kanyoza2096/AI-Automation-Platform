"""Planless Colony mission admission, proven against a disposable PostgreSQL.

Opt-in: set ``KDO_COLONY_TEST_DSN`` to a *disposable* database (the name must
contain "test"). Nothing here touches a shared or production database; the
fixture refuses any other name.

The schema is a faithful subset of the real one for the objects this migration
touches - the mission runtime migration chain is not contiguous from zero (it
stops at 022), so applying the whole chain is not an option. The subset copies
the exact NOT NULL constraints, the FK, the scope check and the admissions
primary key from migrations 177/176, because those are the constraints whose
relaxation is under test.
"""
from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")

MIGRATION = Path("migrations/20270101000000_colony_mission_admission.sql")

BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS public.director_strategic_plans (
    plan_id TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS public.director_mission_admissions (
    workspace_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    mission_id TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    task_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS public.director_missions (
    mission_id TEXT PRIMARY KEY,
    scope_type TEXT NOT NULL CHECK (scope_type IN ('workspace', 'platform')),
    workspace_id TEXT,
    plan_id TEXT NOT NULL REFERENCES public.director_strategic_plans(plan_id) ON DELETE RESTRICT,
    admission_idempotency_key TEXT,
    task_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    status TEXT NOT NULL DEFAULT 'admitted',
    phase TEXT NOT NULL DEFAULT 'admission',
    version BIGINT NOT NULL DEFAULT 1,
    state_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT director_missions_scope_contract CHECK (
        (scope_type = 'workspace' AND workspace_id IS NOT NULL AND admission_idempotency_key IS NOT NULL)
        OR
        (scope_type = 'platform' AND workspace_id IS NULL AND admission_idempotency_key IS NULL)
    ),
    CONSTRAINT director_missions_workspace_admission_fk
        FOREIGN KEY (workspace_id, admission_idempotency_key)
        REFERENCES public.director_mission_admissions(workspace_id, idempotency_key)
        ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS public.director_mission_events (
    event_id TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
    mission_id TEXT NOT NULL REFERENCES public.director_missions(mission_id) ON DELETE RESTRICT,
    scope_type TEXT NOT NULL,
    workspace_id TEXT,
    sequence_number BIGINT NOT NULL CHECK (sequence_number > 0),
    event_type TEXT NOT NULL,
    actor_type TEXT NOT NULL,
    actor_id TEXT,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        CREATE ROLE service_role;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        CREATE ROLE anon;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        CREATE ROLE authenticated;
    END IF;
END
$$;
"""


def dsn() -> str:
    value = os.environ.get("KDO_COLONY_TEST_DSN", "").strip()
    if not value:
        pytest.skip("KDO_COLONY_TEST_DSN not set; disposable PostgreSQL required")
    if "test" not in value.rsplit("/", 1)[-1]:
        pytest.skip("refusing to run: database name must contain 'test'")
    return value


@pytest.fixture(scope="module")
def db():
    with psycopg.connect(dsn(), autocommit=True) as conn:
        conn.execute(BASE_SCHEMA)
        conn.execute(MIGRATION.read_text())
    return dsn()


@pytest.fixture(autouse=True)
def clean(db):
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("DELETE FROM public.director_mission_events")
        conn.execute("DELETE FROM public.director_missions")
        conn.execute("DELETE FROM public.director_mission_admissions")
        conn.execute("DELETE FROM public.director_strategic_plans")
        conn.execute("INSERT INTO public.director_strategic_plans (plan_id) VALUES ('plan-legacy')")
    yield


def fingerprint(seed: str) -> str:
    import hashlib

    return hashlib.sha256(seed.encode()).hexdigest()


def admit(conn, *, workspace="ws-a", key="k1", mission=None, fp=None, engine="scheduler",
          tasks=None):
    mission = mission or f"mis_{uuid.uuid4().hex[:16]}"
    fp = fp or fingerprint(key)
    tasks = tasks if tasks is not None else [
        {"task_id": f"{mission}:content_engine", "capability": "content_engine"},
        {"task_id": f"{mission}:quality_gate", "capability": "quality_gate"},
    ]
    cur = conn.execute(
        "SELECT public.stage_colony_mission(%s, %s, %s, %s, %s::jsonb, %s, %s)",
        (workspace, key, mission, fp, __import__("json").dumps(tasks), engine, "mission-intake.v1"),
    )
    return cur.fetchone()[0]


# --- the blocker is resolved -------------------------------------------------


def test_a_colony_mission_is_admitted_without_a_plan(db):
    with psycopg.connect(db, autocommit=True) as conn:
        result = admit(conn, key="planless-1")

        assert "error" not in result, result
        assert result["plan_id"] is None
        row = conn.execute(
            "SELECT plan_id, status, phase, workspace_id FROM public.director_missions WHERE mission_id = %s",
            (result["mission_id"],),
        ).fetchone()
        assert row[0] is None
        assert row[1] == "admitted"
        assert row[2] == "admission"
        assert row[3] == "ws-a"


def test_origin_is_recorded_without_a_new_column(db):
    with psycopg.connect(db, autocommit=True) as conn:
        result = admit(conn, key="origin-1", engine="brand_scheduler")
        state = conn.execute(
            "SELECT state_snapshot FROM public.director_missions WHERE mission_id = %s",
            (result["mission_id"],),
        ).fetchone()[0]

        assert state["origin_engine"] == "brand_scheduler"
        assert state["origin_kind"] == "colony"
        assert state["intake_contract_version"] == "mission-intake.v1"


def test_task_ids_are_persisted_from_the_submitted_tasks(db):
    with psycopg.connect(db, autocommit=True) as conn:
        result = admit(conn, key="tasks-1", mission="mis_tasks")
        assert result["task_ids"] == ["mis_tasks:content_engine", "mis_tasks:quality_gate"]


# --- backward compatibility ---------------------------------------------


def test_both_plan_columns_accepted_null_after_the_migration(db):
    with psycopg.connect(db, autocommit=True) as conn:
        for table in ("director_missions", "director_mission_admissions"):
            nullable = conn.execute(
                "SELECT is_nullable FROM information_schema.columns WHERE table_name = %s AND column_name = 'plan_id'",
                (table,),
            ).fetchone()[0]
            assert nullable == "YES", table


def test_a_plan_backed_director_mission_still_admits(db):
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO public.director_mission_admissions "
            "(workspace_id, idempotency_key, plan_id, mission_id, request_fingerprint) "
            "VALUES ('ws-a', 'director-key', 'plan-legacy', 'mis_director', %s)",
            (fingerprint("director"),),
        )
        conn.execute(
            "INSERT INTO public.director_missions "
            "(mission_id, scope_type, workspace_id, plan_id, admission_idempotency_key, task_ids) "
            "VALUES ('mis_director', 'workspace', 'ws-a', 'plan-legacy', 'director-key', '[\"t1\"]'::jsonb)"
        )
        plan = conn.execute(
            "SELECT plan_id FROM public.director_missions WHERE mission_id = 'mis_director'"
        ).fetchone()[0]

        assert plan == "plan-legacy"


def test_the_plan_foreign_key_is_still_enforced(db):
    with psycopg.connect(db, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            conn.execute(
                "INSERT INTO public.director_missions "
                "(mission_id, scope_type, workspace_id, plan_id, admission_idempotency_key) "
                "VALUES ('mis_bad', 'workspace', 'ws-a', 'plan-does-not-exist', 'k')"
            )


def test_the_workspace_scope_check_is_still_enforced(db):
    with psycopg.connect(db, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO public.director_missions "
                "(mission_id, scope_type, workspace_id, plan_id, admission_idempotency_key) "
                "VALUES ('mis_scope', 'workspace', NULL, 'plan-legacy', 'k')"
            )


# --- idempotency ---------------------------------------------------------


def test_a_retry_returns_the_same_mission_and_creates_no_second_row(db):
    with psycopg.connect(db, autocommit=True) as conn:
        first = admit(conn, key="retry-1", mission="mis_retry")
        second = admit(conn, key="retry-1", mission="mis_retry")

        assert first["mission_id"] == second["mission_id"] == "mis_retry"
        count = conn.execute("SELECT count(*) FROM public.director_missions").fetchone()[0]
        admissions = conn.execute("SELECT count(*) FROM public.director_mission_admissions").fetchone()[0]

        assert count == 1
        assert admissions == 1


def test_reusing_a_key_with_different_content_is_refused(db):
    with psycopg.connect(db, autocommit=True) as conn:
        admit(conn, key="conflict-1", mission="mis_x")
        result = admit(
            conn, key="conflict-1", mission="mis_x", fp=fingerprint("something-else")
        )

        assert result["error"] == "colony_mission_admission_conflict"
        assert conn.execute("SELECT count(*) FROM public.director_missions").fetchone()[0] == 1


def test_reusing_a_key_for_a_different_mission_is_refused(db):
    with psycopg.connect(db, autocommit=True) as conn:
        admit(conn, key="conflict-2", mission="mis_first")
        result = admit(conn, key="conflict-2", mission="mis_second", fp=fingerprint("conflict-2"))

        assert result["error"] == "colony_mission_admission_conflict"


def test_a_fresh_connection_sees_no_extra_missions_after_a_retry(db):
    """A restart has no in-process memory; the database is the only source."""
    with psycopg.connect(db, autocommit=True) as conn:
        admit(conn, key="restart-1", mission="mis_restart")

    with psycopg.connect(db, autocommit=True) as conn:
        again = admit(conn, key="restart-1", mission="mis_restart")
        assert again["mission_id"] == "mis_restart"
        assert conn.execute("SELECT count(*) FROM public.director_missions").fetchone()[0] == 1


def test_concurrent_admission_from_independent_connections_yields_one_mission(db):
    key, mission = "race-1", "mis_race"

    def attempt(_):
        with psycopg.connect(db, autocommit=True) as conn:
            return admit(conn, key=key, mission=mission)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))

    with psycopg.connect(db, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM public.director_missions").fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM public.director_mission_admissions"
        ).fetchone()[0] == 1
    assert all("error" not in r for r in results), results


# --- isolation and validation -------------------------------------------


def test_the_same_key_in_two_workspaces_is_two_missions(db):
    with psycopg.connect(db, autocommit=True) as conn:
        a = admit(conn, workspace="ws-a", key="shared", mission="mis_ws_a")
        b = admit(conn, workspace="ws-b", key="shared", mission="mis_ws_b")

        assert a["mission_id"] != b["mission_id"]
        assert conn.execute("SELECT count(*) FROM public.director_missions").fetchone()[0] == 2


def test_a_malformed_fingerprint_is_rejected(db):
    with psycopg.connect(db, autocommit=True) as conn:
        result = admit(conn, key="bad-fp", fp="tooshort")

        assert result["error"] == "colony_mission_admission_arguments_invalid"


def test_an_empty_workspace_is_rejected(db):
    with psycopg.connect(db, autocommit=True) as conn:
        result = admit(conn, workspace="", key="no-ws")

        assert result["error"] == "colony_mission_admission_arguments_invalid"


def test_missing_origin_engine_is_rejected(db):
    with psycopg.connect(db, autocommit=True) as conn:
        result = admit(conn, key="no-engine", engine="")

        assert result["error"] == "colony_mission_admission_arguments_invalid"


# --- audit and privileges ------------------------------------------------


def test_the_admission_event_is_journalled_with_colony_actor(db):
    with psycopg.connect(db, autocommit=True) as conn:
        result = admit(conn, key="event-1", mission="mis_event", engine="kdo_system_testing")
        event = conn.execute(
            "SELECT event_type, actor_type, actor_id, sequence_number "
            "FROM public.director_mission_events WHERE mission_id = %s",
            (result["mission_id"],),
        ).fetchone()

        assert event[0] == "mission.admitted"
        assert event[1] == "colony"
        assert event[2] == "kdo_system_testing"
        assert event[3] == 2


def test_only_service_role_may_execute_the_admission_function(db):
    with psycopg.connect(db, autocommit=True) as conn:
        def may(role):
            return conn.execute(
                "SELECT has_function_privilege(%s, "
                "'public.stage_colony_mission(text,text,text,text,jsonb,text,text)', 'EXECUTE')",
                (role,),
            ).fetchone()[0]

        assert may("service_role") is True
        assert may("anon") is False
        assert may("authenticated") is False


def test_admission_grants_no_authority(db):
    """Acceptance is not authorization; the function returns facts only."""
    with psycopg.connect(db, autocommit=True) as conn:
        result = admit(conn, key="authority-1")

        assert set(result) == {"mission_id", "workspace_id", "task_ids", "origin_engine", "plan_id"}
        assert "grants_publish_authority" not in result
        assert "grants_execution_authority" not in result
