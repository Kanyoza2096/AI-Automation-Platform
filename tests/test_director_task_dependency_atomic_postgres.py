"""Independent-session PostgreSQL tests for atomic Director dependency edges."""
from __future__ import annotations

import concurrent.futures
import os
import pathlib
import threading
import uuid

import psycopg
from psycopg.conninfo import conninfo_to_dict
import pytest


DSN = os.environ.get("DIRECTOR_TASK_DEPENDENCY_TEST_DSN", "")
if not DSN:
    pytest.skip("DIRECTOR_TASK_DEPENDENCY_TEST_DSN not set", allow_module_level=True)
params = conninfo_to_dict(DSN)
if (
    params.get("dbname") != "director-dependency-tests"
    or params.get("host") not in ("localhost", "127.0.0.1", "::1")
):
    pytest.skip(
        "Refusing destructive migration tests outside local director-dependency-tests database",
        allow_module_level=True,
    )

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations/204_director_task_dependency_atomic.sql"


@pytest.fixture(scope="session", autouse=True)
def schema():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("""
            DROP FUNCTION IF EXISTS public.add_director_task_dependency_atomic(
                text,text,text,text,text
            );
            DROP TABLE IF EXISTS public.director_tasks CASCADE;
            DO $roles$
            BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                CREATE ROLE anon;
              END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                CREATE ROLE authenticated;
              END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                CREATE ROLE service_role;
              END IF;
            END
            $roles$;
            CREATE TABLE public.director_tasks (
                id text PRIMARY KEY,
                workspace_id text,
                scope_type text NOT NULL DEFAULT 'platform',
                payload jsonb NOT NULL DEFAULT '{}'::jsonb,
                created_at timestamptz NOT NULL DEFAULT now(),
                status text NOT NULL DEFAULT 'planned'
            );
        """)
        conn.execute(MIGRATION.read_text(encoding="utf-8"))
    yield
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("""
            DROP FUNCTION IF EXISTS public.add_director_task_dependency_atomic(
                text,text,text,text,text
            );
            DROP TABLE IF EXISTS public.director_tasks CASCADE;
        """)


def seed_task(
    conn,
    task_id: str,
    *,
    workspace_id: str = "workspace-a",
    mission_id: str | None = None,
    depends_on: list[str] | None = None,
    status: str = "planned",
    scope_type: str = "workspace",
):
    conn.execute(
        """
        INSERT INTO public.director_tasks
            (id, workspace_id, scope_type, status, payload)
        VALUES (%s, %s, %s, %s, %s::jsonb)
        """,
        (
            task_id,
            workspace_id if scope_type == "workspace" else None,
            scope_type,
            status,
            psycopg.types.json.Jsonb({
                "id": task_id,
                "mission_id": mission_id,
                "depends_on": depends_on or [],
            }),
        ),
    )


def add_edge(
    conn,
    task_id: str,
    dependency_id: str,
    *,
    workspace_id: str = "workspace-a",
    scope_type: str = "workspace",
):
    return conn.execute(
        """
        SELECT public.add_director_task_dependency_atomic(%s,%s,%s,%s,%s)
        """,
        (
            task_id,
            dependency_id,
            scope_type,
            workspace_id if scope_type == "workspace" else None,
            "mission-generated",
        ),
    ).fetchone()[0]


def test_atomic_edge_updates_both_task_rows_in_one_transaction():
    with psycopg.connect(DSN, autocommit=True) as conn:
        seed_task(conn, "dependent-one")
        seed_task(conn, "prerequisite-one")

        result = add_edge(conn, "dependent-one", "prerequisite-one")
        dependent = conn.execute(
            "SELECT payload FROM public.director_tasks WHERE id='dependent-one'"
        ).fetchone()[0]
        prerequisite = conn.execute(
            "SELECT payload FROM public.director_tasks WHERE id='prerequisite-one'"
        ).fetchone()[0]

    assert result["changed"] is True
    assert dependent["depends_on"] == ["prerequisite-one"]
    assert dependent["mission_id"] == "mission-generated"
    assert prerequisite["mission_id"] == "mission-generated"


def test_duplicate_edge_is_idempotent_and_does_not_duplicate_dependency():
    with psycopg.connect(DSN, autocommit=True) as conn:
        seed_task(conn, "dependent-two")
        seed_task(conn, "prerequisite-two")
        first = add_edge(conn, "dependent-two", "prerequisite-two")
        replay = add_edge(conn, "dependent-two", "prerequisite-two")
        payload = conn.execute(
            "SELECT payload FROM public.director_tasks WHERE id='dependent-two'"
        ).fetchone()[0]

    assert first["changed"] is True
    assert replay["changed"] is False
    assert payload["depends_on"] == ["prerequisite-two"]


def test_transitive_cycle_is_rejected_without_mutating_either_row():
    with psycopg.connect(DSN, autocommit=True) as conn:
        seed_task(conn, "cycle-a", mission_id="mission-cycle")
        seed_task(conn, "cycle-b", mission_id="mission-cycle")
        seed_task(conn, "cycle-c", mission_id="mission-cycle")
        add_edge(conn, "cycle-b", "cycle-a")
        add_edge(conn, "cycle-c", "cycle-b")
        before_a = conn.execute(
            "SELECT payload FROM public.director_tasks WHERE id='cycle-a'"
        ).fetchone()[0]
        before_c = conn.execute(
            "SELECT payload FROM public.director_tasks WHERE id='cycle-c'"
        ).fetchone()[0]
        with pytest.raises(psycopg.Error, match="task_dependency_would_create_cycle"):
            add_edge(conn, "cycle-a", "cycle-c")
        after_a = conn.execute(
            "SELECT payload FROM public.director_tasks WHERE id='cycle-a'"
        ).fetchone()[0]
        after_c = conn.execute(
            "SELECT payload FROM public.director_tasks WHERE id='cycle-c'"
        ).fetchone()[0]

    assert after_a == before_a
    assert after_c == before_c


def test_concurrent_independent_sessions_cannot_create_opposite_edges():
    suffix = uuid.uuid4().hex
    task_a, task_b = f"race-a-{suffix}", f"race-b-{suffix}"
    barrier = threading.Barrier(2)

    with psycopg.connect(DSN, autocommit=True) as conn:
        seed_task(conn, task_a)
        seed_task(conn, task_b)

    def attempt(task_id: str, dependency_id: str):
        with psycopg.connect(DSN, autocommit=True) as conn:
            barrier.wait(timeout=15)
            try:
                return ("success", add_edge(conn, task_id, dependency_id))
            except psycopg.Error as exc:
                return ("error", str(exc))

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda pair: attempt(*pair),
            [(task_a, task_b), (task_b, task_a)],
        ))

    successes = [item for item in results if item[0] == "success"]
    errors = [item for item in results if item[0] == "error"]
    assert len(successes) == 1, results
    assert len(errors) == 1, results
    assert "task_dependency_would_create_cycle" in errors[0][1]

    with psycopg.connect(DSN) as conn:
        rows = conn.execute(
            "SELECT id,payload->'depends_on' FROM public.director_tasks WHERE id IN (%s,%s)",
            (task_a, task_b),
        ).fetchall()
    edges = [value for _task_id, value in rows if value]
    assert len(edges) == 1


def test_cross_workspace_edges_and_mission_mismatch_are_rejected():
    with psycopg.connect(DSN, autocommit=True) as conn:
        seed_task(conn, "scope-a", workspace_id="workspace-a")
        seed_task(conn, "scope-b", workspace_id="workspace-b")
        seed_task(conn, "mission-a", mission_id="mission-a")
        seed_task(conn, "mission-b", mission_id="mission-b")

        with pytest.raises(psycopg.Error, match="not_found_in_scope"):
            add_edge(conn, "scope-a", "scope-b")
        with pytest.raises(psycopg.Error, match="task_dependency_mission_mismatch"):
            add_edge(conn, "mission-a", "mission-b")


def test_executing_task_and_malformed_graph_fail_closed():
    with psycopg.connect(DSN, autocommit=True) as conn:
        seed_task(conn, "executing-a", status="executing")
        seed_task(conn, "executing-b")
        seed_task(conn, "malformed-a")
        seed_task(conn, "malformed-b")
        seed_task(conn, "dangling-a", depends_on=["not-present"])
        seed_task(conn, "dangling-b")
        seed_task(conn, "scalar-payload")
        conn.execute(
            "UPDATE public.director_tasks SET payload = "
            "jsonb_set(payload, '{depends_on}', 'null'::jsonb) WHERE id='malformed-a'"
        )
        conn.execute(
            "UPDATE public.director_tasks SET payload = '42'::jsonb WHERE id='scalar-payload'"
        )
        with pytest.raises(psycopg.Error, match="already_executing"):
            add_edge(conn, "executing-a", "executing-b")
        with pytest.raises(psycopg.Error, match="graph_malformed"):
            add_edge(conn, "malformed-b", "malformed-a")
        with pytest.raises(psycopg.Error, match="graph_incomplete"):
            add_edge(conn, "dangling-b", "dangling-a")
        with pytest.raises(psycopg.Error, match="graph_malformed"):
            add_edge(conn, "malformed-b", "scalar-payload")


def test_function_is_backend_only_and_task_rows_are_not_modified_by_privilege_checks():
    with psycopg.connect(DSN) as conn:
        row = conn.execute("""
            SELECT
              has_function_privilege(
                'service_role',
                'public.add_director_task_dependency_atomic(text,text,text,text,text)',
                'EXECUTE'
              ),
              has_function_privilege(
                'anon',
                'public.add_director_task_dependency_atomic(text,text,text,text,text)',
                'EXECUTE'
              ),
              has_function_privilege(
                'authenticated',
                'public.add_director_task_dependency_atomic(text,text,text,text,text)',
                'EXECUTE'
              )
        """).fetchone()

    assert row == (True, False, False)
