"""Independent-session tests for the shared Director engine-capacity lease RPCs."""
from __future__ import annotations

import concurrent.futures
import os
import pathlib
import threading
import uuid

import psycopg
from psycopg.conninfo import conninfo_to_dict
import pytest


DSN = os.environ.get("DIRECTOR_ENGINE_CAPACITY_TEST_DSN", "")
if not DSN:
    pytest.skip("DIRECTOR_ENGINE_CAPACITY_TEST_DSN not set", allow_module_level=True)
params = conninfo_to_dict(DSN)
if (
    params.get("dbname") != "engine-capacity-tests"
    or params.get("host") not in ("localhost", "127.0.0.1", "::1")
):
    pytest.skip(
        "Refusing destructive migration tests outside local engine-capacity-tests database",
        allow_module_level=True,
    )

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations/203_director_engine_capacity_leases.sql"


def reserve(
    conn,
    *,
    engine_id: str,
    attempt_id: str,
    max_concurrency: int,
    lease_token: uuid.UUID | None = None,
    lease_seconds: int = 60,
):
    return conn.execute(
        "SELECT public.reserve_director_engine_capacity(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            engine_id,
            "workspace",
            "workspace-capacity-test",
            "mission-capacity-test",
            "task-capacity-test",
            attempt_id,
            max_concurrency,
            lease_token or uuid.uuid4(),
            lease_seconds,
        ),
    ).fetchone()[0]


@pytest.fixture(scope="session", autouse=True)
def schema():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("""
            DROP FUNCTION IF EXISTS public.reserve_director_engine_capacity(
                text,text,text,text,text,text,integer,uuid,integer
            );
            DROP FUNCTION IF EXISTS public.release_director_engine_capacity(uuid,uuid);
            DROP TABLE IF EXISTS public.director_engine_capacity_leases CASCADE;
            DROP TABLE IF EXISTS public.director_engine_capacity_policies CASCADE;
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
        """)
        conn.execute(MIGRATION.read_text(encoding="utf-8"))
    yield
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("""
            DROP FUNCTION IF EXISTS public.reserve_director_engine_capacity(
                text,text,text,text,text,text,integer,uuid,integer
            );
            DROP FUNCTION IF EXISTS public.release_director_engine_capacity(uuid,uuid);
            DROP TABLE IF EXISTS public.director_engine_capacity_leases CASCADE;
            DROP TABLE IF EXISTS public.director_engine_capacity_policies CASCADE;
        """)


def test_concurrent_independent_sessions_never_exceed_engine_capacity():
    engine_id = "engine-" + uuid.uuid4().hex
    barrier = threading.Barrier(16)

    def attempt(index: int):
        with psycopg.connect(DSN, autocommit=True) as conn:
            barrier.wait(timeout=15)
            return reserve(
                conn,
                engine_id=engine_id,
                attempt_id=f"attempt-{index}",
                max_concurrency=2,
            )

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(attempt, range(16)))

    acquired = [item for item in results if item.get("acquired")]
    denied = [item for item in results if not item.get("acquired")]
    assert len(acquired) == 2, results
    assert len(denied) == 14, results
    assert all(item["reason"] == "capacity_exhausted" for item in denied)


def test_same_attempt_and_token_replay_returns_same_active_lease():
    engine_id = "engine-" + uuid.uuid4().hex
    attempt_id = "attempt-replay"
    token = uuid.uuid4()
    with psycopg.connect(DSN, autocommit=True) as conn:
        first = reserve(
            conn, engine_id=engine_id, attempt_id=attempt_id,
            max_concurrency=1, lease_token=token,
        )
        replay = reserve(
            conn, engine_id=engine_id, attempt_id=attempt_id,
            max_concurrency=1, lease_token=token,
        )

    assert first["acquired"] is True
    assert first["replayed"] is False
    assert replay["acquired"] is True
    assert replay["replayed"] is True
    assert replay["lease_id"] == first["lease_id"]


def test_reused_attempt_with_different_token_fails_closed():
    engine_id = "engine-" + uuid.uuid4().hex
    with psycopg.connect(DSN, autocommit=True) as conn:
        first = reserve(
            conn, engine_id=engine_id, attempt_id="attempt-token-mismatch",
            max_concurrency=1, lease_token=uuid.uuid4(),
        )
        second = reserve(
            conn, engine_id=engine_id, attempt_id="attempt-token-mismatch",
            max_concurrency=1, lease_token=uuid.uuid4(),
        )

    assert first["acquired"] is True
    assert second["acquired"] is False
    assert second["reason"] == "attempt_already_claimed"


def test_capacity_policy_mismatch_fails_closed():
    engine_id = "engine-" + uuid.uuid4().hex
    with psycopg.connect(DSN, autocommit=True) as conn:
        first = reserve(
            conn, engine_id=engine_id, attempt_id="attempt-policy-one",
            max_concurrency=2,
        )
        second = reserve(
            conn, engine_id=engine_id, attempt_id="attempt-policy-two",
            max_concurrency=3,
        )

    assert first["acquired"] is True
    assert second["acquired"] is False
    assert second["reason"] == "capacity_policy_mismatch"
    assert second["configured_max_concurrency"] == 2


def test_release_is_token_bound_and_frees_one_capacity_slot():
    engine_id = "engine-" + uuid.uuid4().hex
    token = uuid.uuid4()
    with psycopg.connect(DSN, autocommit=True) as conn:
        lease = reserve(
            conn, engine_id=engine_id, attempt_id="attempt-to-release",
            max_concurrency=1, lease_token=token,
        )
        denied = reserve(
            conn, engine_id=engine_id, attempt_id="attempt-waiting",
            max_concurrency=1,
        )
        wrong_token = conn.execute(
            "SELECT public.release_director_engine_capacity(%s,%s)",
            (lease["lease_id"], uuid.uuid4()),
        ).fetchone()[0]
        released = conn.execute(
            "SELECT public.release_director_engine_capacity(%s,%s)",
            (lease["lease_id"], token),
        ).fetchone()[0]
        next_lease = reserve(
            conn, engine_id=engine_id, attempt_id="attempt-after-release",
            max_concurrency=1,
        )

    assert lease["acquired"] is True
    assert denied["reason"] == "capacity_exhausted"
    assert wrong_token["released"] is False
    assert released["released"] is True
    assert next_lease["acquired"] is True


def test_expired_lease_is_reaped_before_new_capacity_is_counted():
    engine_id = "engine-" + uuid.uuid4().hex
    with psycopg.connect(DSN, autocommit=True) as conn:
        lease = reserve(
            conn, engine_id=engine_id, attempt_id="attempt-expired",
            max_concurrency=1, lease_seconds=60,
        )
        conn.execute(
            "UPDATE public.director_engine_capacity_leases "
            "SET lease_expires_at = now() - interval '1 second' "
            "WHERE lease_id = %s",
            (lease["lease_id"],),
        )
        next_lease = reserve(
            conn, engine_id=engine_id, attempt_id="attempt-after-expiry",
            max_concurrency=1,
        )
        prior_status = conn.execute(
            "SELECT status FROM public.director_engine_capacity_leases WHERE lease_id = %s",
            (lease["lease_id"],),
        ).fetchone()[0]

    assert next_lease["acquired"] is True
    assert prior_status == "expired"


def test_tables_are_private_and_rpc_execution_is_service_role_only():
    with psycopg.connect(DSN, autocommit=True) as conn:
        state = conn.execute("""
            SELECT
              has_table_privilege('anon', 'public.director_engine_capacity_leases', 'SELECT'),
              has_table_privilege('authenticated', 'public.director_engine_capacity_leases', 'SELECT'),
              has_table_privilege('service_role', 'public.director_engine_capacity_leases', 'SELECT'),
              (SELECT relrowsecurity FROM pg_class
                WHERE oid = 'public.director_engine_capacity_leases'::regclass),
              has_function_privilege(
                'service_role',
                'public.reserve_director_engine_capacity(text,text,text,text,text,text,integer,uuid,integer)',
                'EXECUTE'
              ),
              has_function_privilege(
                'anon',
                'public.reserve_director_engine_capacity(text,text,text,text,text,text,integer,uuid,integer)',
                'EXECUTE'
              ),
              has_function_privilege(
                'authenticated',
                'public.release_director_engine_capacity(uuid,uuid)',
                'EXECUTE'
              )
        """).fetchone()

    assert state == (False, False, False, True, True, False, False)
