"""Real-PostgreSQL tests for the Director leadership lease migration.

Skipped unless a disposable local database is explicitly configured:
  DIRECTOR_LEADERSHIP_TEST_DSN=postgresql://.../leader-tests
  DIRECTOR_LEADERSHIP_ALLOW_SCHEMA_RESET=1

These execute the migration SQL itself. Unit tests with a mocked RPC cannot
prove lease exclusion, holder binding or expiry takeover.
"""
import concurrent.futures
import os
import pathlib
import uuid

import psycopg
from psycopg.conninfo import conninfo_to_dict
import pytest

DSN = os.environ.get("DIRECTOR_LEADERSHIP_TEST_DSN", "")
if os.environ.get("DIRECTOR_LEADERSHIP_ALLOW_SCHEMA_RESET") != "1":
    pytest.skip("Destructive schema reset not explicitly enabled", allow_module_level=True)
if not DSN:
    pytest.skip("DIRECTOR_LEADERSHIP_TEST_DSN not set", allow_module_level=True)
params = conninfo_to_dict(DSN)
if params.get("dbname") != "leader-tests" or params.get("host") not in (
    "localhost", "127.0.0.1", "::1",
):
    pytest.skip("Refusing destructive tests outside local leader-tests database", allow_module_level=True)

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations/247_director_leadership_election.sql"
KEY = "workspace-a:director-leader"


@pytest.fixture(scope="session", autouse=True)
def schema():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("""
            DROP SCHEMA public CASCADE;
            CREATE SCHEMA public;
            DO $$ BEGIN
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='anon') THEN CREATE ROLE anon; END IF;
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='authenticated') THEN CREATE ROLE authenticated; END IF;
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='service_role') THEN CREATE ROLE service_role; END IF;
            END $$;
        """)
        conn.execute(MIGRATION.read_text())
    yield


@pytest.fixture()
def conn():
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("DELETE FROM director_leader_lock")
        yield c


def acquire(conn, key=KEY, holder="holder-a", ttl=120):
    return conn.execute(
        "SELECT try_acquire_director_leadership(%s, %s, %s)", (key, holder, ttl)
    ).fetchone()[0]


def renew(conn, key=KEY, holder="holder-a", ttl=120):
    return conn.execute(
        "SELECT try_renew_director_leadership(%s, %s, %s)", (key, holder, ttl)
    ).fetchone()[0]


def release(conn, key=KEY, holder="holder-a"):
    return conn.execute(
        "SELECT release_director_leadership(%s, %s)", (key, holder)
    ).fetchone()[0]


def holder_of(conn, key=KEY):
    row = conn.execute(
        "SELECT holder_id FROM director_leader_lock WHERE lock_key = %s", (key,)
    ).fetchone()
    return row[0] if row else None


def test_first_acquire_wins_and_second_is_excluded(conn):
    assert acquire(conn, holder="holder-a") is True
    assert acquire(conn, holder="holder-b") is False
    assert holder_of(conn) == "holder-a"


def test_same_holder_reacquire_is_idempotent(conn):
    assert acquire(conn, holder="holder-a") is True
    assert acquire(conn, holder="holder-a") is True
    assert holder_of(conn) == "holder-a"


def test_renew_requires_matching_live_holder(conn):
    assert acquire(conn, holder="holder-a") is True
    assert renew(conn, holder="holder-b") is False
    assert renew(conn, holder="holder-a") is True


def test_release_requires_matching_holder(conn):
    assert acquire(conn, holder="holder-a") is True
    assert release(conn, holder="holder-b") == {"released": False}
    assert holder_of(conn) == "holder-a"
    assert release(conn, holder="holder-a") == {"released": True}
    assert holder_of(conn) is None


def test_expired_lease_is_taken_over_and_old_holder_cannot_renew(conn):
    assert acquire(conn, holder="holder-a", ttl=1) is True
    conn.execute(
        "UPDATE director_leader_lock SET expires_at = clock_timestamp() - interval '1 second'"
        " WHERE lock_key = %s",
        (KEY,),
    )
    assert acquire(conn, holder="holder-b") is True
    assert holder_of(conn) == "holder-b"
    assert renew(conn, holder="holder-a") is False
    assert release(conn, holder="holder-a") == {"released": False}
    assert holder_of(conn) == "holder-b"


def test_renew_does_not_resurrect_expired_own_lease(conn):
    assert acquire(conn, holder="holder-a", ttl=1) is True
    conn.execute(
        "UPDATE director_leader_lock SET expires_at = clock_timestamp() - interval '1 second'"
        " WHERE lock_key = %s",
        (KEY,),
    )
    assert renew(conn, holder="holder-a") is False


def test_lock_keys_are_workspace_scoped(conn):
    assert acquire(conn, key="workspace-a:director-leader", holder="holder-a") is True
    assert acquire(conn, key="workspace-b:director-leader", holder="holder-b") is True
    assert holder_of(conn, "workspace-a:director-leader") == "holder-a"
    assert holder_of(conn, "workspace-b:director-leader") == "holder-b"


@pytest.mark.parametrize(
    "args",
    [
        ("", "holder-a", 120),
        ("   ", "holder-a", 120),
        (KEY, "", 120),
        (KEY, "   ", 120),
        (KEY, "holder-a", 0),
        (KEY, "holder-a", 86401),
    ],
)
def test_invalid_arguments_raise(conn, args):
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute(
            "SELECT try_acquire_director_leadership(%s, %s, %s)", args
        ).fetchone()


def test_invalid_renew_arguments_raise(conn):
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("SELECT try_renew_director_leadership(%s, %s, %s)", (KEY, "h", 0)).fetchone()


def test_invalid_release_arguments_raise(conn):
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("SELECT release_director_leadership(%s, %s)", ("", "h")).fetchone()


def test_concurrent_contenders_produce_exactly_one_winner():
    """Independent sessions race for one key; exactly one may hold it."""
    contenders = [f"holder-{uuid.uuid4().hex[:8]}" for _ in range(8)]

    def attempt(holder):
        with psycopg.connect(DSN, autocommit=True) as c:
            return holder, acquire(c, holder=holder)

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(contenders)) as pool:
        results = list(pool.map(attempt, contenders))

    winners = [holder for holder, won in results if won]
    assert len(winners) == 1
    with psycopg.connect(DSN, autocommit=True) as c:
        assert holder_of(c) == winners[0]
