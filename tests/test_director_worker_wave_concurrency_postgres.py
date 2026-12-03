"""Independent-session concurrency tests against the real worker-wave SQL migrations."""
import concurrent.futures
import hashlib
import json
import os
import pathlib
import threading
import uuid

import psycopg
from psycopg.conninfo import conninfo_to_dict
import pytest

DSN = os.environ.get("DIRECTOR_WAVE_TEST_DSN", "")
# Schema reset is destructive: require explicit opt-in and a disposable target.
if os.environ.get("DIRECTOR_WAVE_ALLOW_SCHEMA_RESET") != "1":
    pytest.skip("Destructive schema reset not explicitly enabled", allow_module_level=True)
if not DSN:
    pytest.skip("DIRECTOR_WAVE_TEST_DSN not set", allow_module_level=True)
params = conninfo_to_dict(DSN)
if params.get("dbname") != "wave-tests" or params.get("host") not in ("localhost", "127.0.0.1", "::1"):
    pytest.skip("Refusing destructive tests outside local wave-tests database", allow_module_level=True)
ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATIONS = [
    ROOT / "migrations/191_director_durable_worker_wave_admission.sql",
    ROOT / "migrations/192_director_worker_wave_reconciliation.sql",
    ROOT / "migrations/193_director_worker_wave_finish_state_guard.sql",
    ROOT / "migrations/194_director_worker_wave_audited_reconciliation.sql",
]
WS = "concurrency-test-workspace"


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
            CREATE TABLE public.director_missions (
                mission_id text PRIMARY KEY, scope_type text NOT NULL,
                workspace_id text, status text NOT NULL,
                task_ids jsonb NOT NULL, state_snapshot jsonb NOT NULL,
                version bigint NOT NULL DEFAULT 0, phase text NOT NULL DEFAULT 'admission',
                updated_at timestamptz NOT NULL DEFAULT NOW()
            );
            CREATE TABLE public.director_mission_events (
                event_id text PRIMARY KEY DEFAULT gen_random_uuid()::text,
                mission_id text NOT NULL REFERENCES public.director_missions(mission_id),
                scope_type text NOT NULL, workspace_id text,
                sequence_number bigint NOT NULL, event_type text NOT NULL,
                actor_type text NOT NULL, actor_id text NOT NULL,
                recipient_type text, recipient_id text, task_id text,
                message_id text, thread_id text, round_number integer NOT NULL DEFAULT 0,
                correlation_id text NOT NULL, idempotency_key text NOT NULL,
                request_fingerprint text NOT NULL, payload jsonb NOT NULL DEFAULT '{}'::jsonb,
                evidence_refs jsonb NOT NULL DEFAULT '[]'::jsonb,
                created_at timestamptz NOT NULL DEFAULT NOW(),
                UNIQUE (mission_id, sequence_number),
                UNIQUE (mission_id, idempotency_key)
            );
            CREATE FUNCTION public.test_guard_mission_event_insert()
            RETURNS trigger LANGUAGE plpgsql AS $test_mission_event$
            DECLARE mission_row public.director_missions%ROWTYPE;
            BEGIN
                SELECT * INTO mission_row FROM public.director_missions
                 WHERE mission_id = NEW.mission_id;
                IF NOT FOUND OR mission_row.scope_type <> NEW.scope_type
                   OR mission_row.workspace_id IS DISTINCT FROM NEW.workspace_id THEN
                    RAISE EXCEPTION 'director_mission_event_scope_mismatch';
                END IF;
                IF NEW.sequence_number <> mission_row.version + 1 THEN
                    RAISE EXCEPTION 'director_mission_event_sequence_mismatch';
                END IF;
                RETURN NEW;
            END $test_mission_event$;
            CREATE TRIGGER test_mission_event_scope_guard
                BEFORE INSERT ON public.director_mission_events
                FOR EACH ROW EXECUTE FUNCTION public.test_guard_mission_event_insert();
            CREATE FUNCTION public.test_guard_mission_state_update()
            RETURNS trigger LANGUAGE plpgsql AS $test_mission_state$
            BEGIN
                IF NEW.version <> OLD.version + 1 OR NOT EXISTS (
                    SELECT 1 FROM public.director_mission_events
                     WHERE mission_id = NEW.mission_id
                       AND sequence_number = NEW.version
                ) THEN
                    RAISE EXCEPTION 'director_mission_state_requires_matching_event';
                END IF;
                RETURN NEW;
            END $test_mission_state$;
            CREATE TRIGGER test_mission_state_event_guard
                BEFORE UPDATE ON public.director_missions
                FOR EACH ROW EXECUTE FUNCTION public.test_guard_mission_state_update();
        """)
        for path in MIGRATIONS:
            conn.execute(path.read_text())
    yield
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")


def agent_payload(agent_id, task_id="task-a"):
    return {
        "agent_id": agent_id, "task_id": task_id, "engine_id": "test-engine",
        "capability": "read-only-advisory",
        "objective_sha256": hashlib.sha256(("objective-" + agent_id).encode()).hexdigest(),
        "input_sha256": hashlib.sha256(("input-" + agent_id).encode()).hexdigest(),
        "estimated_tokens": 100,
    }


def create_mission(agent_ids=("agent-a", "agent-b"), task_ids=("task-a",)):
    mission_id = "mission-" + uuid.uuid4().hex
    agents = {
        aid: {"status": "spawned", "task_id": task_ids[0], "engine_id": "test-engine",
              "capability": "read-only-advisory", "estimated_tokens": 100}
        for aid in agent_ids
    }
    with psycopg.connect(DSN) as conn:
        conn.execute(
            "INSERT INTO director_missions "
            "(mission_id,scope_type,workspace_id,status,task_ids,state_snapshot) "
            "VALUES (%s,'workspace',%s,'admitted',%s,%s)",
            (mission_id, WS, json.dumps(list(task_ids)), json.dumps({"agents": agents})),
        )
    return mission_id


def admit(conn, mission, agents, key=None, fingerprint=None):
    key = key or ("key-" + uuid.uuid4().hex)
    fingerprint = fingerprint or hashlib.sha256(key.encode()).hexdigest()
    return conn.execute(
        "SELECT public.admit_director_worker_wave(%s,%s,%s,%s,%s,%s)",
        (WS, mission, key, fingerprint, "corr-" + key, json.dumps(agents)),
    ).fetchone()[0]


def test_concurrent_admission_same_mission_serializes():
    mission = create_mission()
    barrier = threading.Barrier(2)

    def attempt(agent):
        with psycopg.connect(DSN) as conn:
            barrier.wait(timeout=10)
            try:
                return ("ok", admit(conn, mission, [agent_payload(agent)]))
            except psycopg.Error as exc:
                return ("error", str(exc))

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, ("agent-a", "agent-b")))
    assert sum(r[0] == "ok" for r in results) == 1, results
    assert any("already_active" in r[1] for r in results if r[0] == "error"), results


def test_simultaneous_claims_single_agent():
    mission = create_mission(("agent-a",))
    with psycopg.connect(DSN) as conn:
        wave_id = admit(conn, mission, [agent_payload("agent-a")])["wave_id"]
    barrier = threading.Barrier(2)

    def claim():
        with psycopg.connect(DSN) as conn:
            barrier.wait(timeout=10)
            return conn.execute(
                "SELECT public.claim_director_worker_wave_agent(%s,%s,%s,%s)",
                (WS, mission, wave_id, "agent-a"),
            ).fetchone()[0]

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: claim(), range(2)))
    assert sum(bool(r["claimed"]) for r in results) == 1, results


def test_idempotent_replay_across_independent_sessions():
    mission = create_mission(("agent-a",))
    agent = agent_payload("agent-a")
    key = "stable-" + uuid.uuid4().hex
    fingerprint = hashlib.sha256(b"same request").hexdigest()
    with psycopg.connect(DSN) as conn:
        first = admit(conn, mission, [agent], key, fingerprint)
    with psycopg.connect(DSN) as conn:
        replay = admit(conn, mission, [agent], key, fingerprint)
    assert first["wave_id"] == replay["wave_id"]
    assert first["replayed"] is False and replay["replayed"] is True


def test_expired_lease_blocks_late_claim():
    mission = create_mission(("agent-a",))
    with psycopg.connect(DSN) as conn:
        wave_id = admit(conn, mission, [agent_payload("agent-a")])["wave_id"]
        conn.execute("UPDATE director_worker_waves SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE wave_id=%s", (wave_id,))
    with psycopg.connect(DSN) as conn:
        result = conn.execute(
            "SELECT public.claim_director_worker_wave_agent(%s,%s,%s,%s)",
            (WS, mission, wave_id, "agent-a"),
        ).fetchone()[0]
    assert result["claimed"] is False and result["reconciliation_required"] is True


def test_reconciliation_holds_uncertain_dispatch_without_retry():
    mission = create_mission(("agent-a",))
    with psycopg.connect(DSN) as conn:
        wave_id = admit(conn, mission, [agent_payload("agent-a")])["wave_id"]
        claimed = conn.execute(
            "SELECT public.claim_director_worker_wave_agent(%s,%s,%s,%s)",
            (WS, mission, wave_id, "agent-a"),
        ).fetchone()[0]
        assert claimed["claimed"] is True
        conn.execute("UPDATE director_worker_waves SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE wave_id=%s", (wave_id,))
    with psycopg.connect(DSN) as conn:
        result = conn.execute(
            "SELECT public.reconcile_director_worker_wave(%s,%s,%s)",
            (WS, mission, wave_id),
        ).fetchone()[0]
    assert result["recovery"] == "outcome_unknown"
    assert result["automatic_retry_permitted"] is False
    with psycopg.connect(DSN) as conn:
        status = conn.execute(
            "SELECT status FROM director_worker_wave_agents WHERE wave_id=%s AND agent_id='agent-a'",
            (wave_id,),
        ).fetchone()[0]
    assert status == "dispatching"



def audited_reconcile(
    conn, mission, wave_id, *, actor="operator-1",
    reason="Operator reviewed stale wave", key=None,
    fingerprint=None, expected_version=0,
):
    key = key or ("wave-reconcile-" + uuid.uuid4().hex)
    fingerprint = fingerprint or hashlib.sha256(
        (mission + str(wave_id) + actor + reason + key).encode()
    ).hexdigest()
    result = conn.execute(
        "SELECT public.reconcile_director_worker_wave_audited(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            WS, mission, wave_id, expected_version,
            "worker-wave-reconciliation:" + key, fingerprint,
            actor, "corr-" + key, reason,
        ),
    ).fetchone()[0]
    return result, key, fingerprint


def test_audited_reconciliation_closes_undispatched_agents_and_journals_operator():
    mission = create_mission(("agent-a",))
    with psycopg.connect(DSN) as conn:
        wave_id = admit(conn, mission, [agent_payload("agent-a")])["wave_id"]
        conn.execute(
            "UPDATE director_worker_waves SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE wave_id=%s",
            (wave_id,),
        )
        result, key, _ = audited_reconcile(conn, mission, wave_id)

    assert result["status"] == "failed"
    assert result["recovery"] == "not_dispatched_closed"
    assert result["automatic_retry_permitted"] is False
    assert result["replayed"] is False
    with psycopg.connect(DSN) as conn:
        mission_row = conn.execute(
            "SELECT version, phase FROM director_missions WHERE mission_id=%s",
            (mission,),
        ).fetchone()
        wave_status = conn.execute(
            "SELECT status FROM director_worker_waves WHERE wave_id=%s",
            (wave_id,),
        ).fetchone()[0]
        agent_status = conn.execute(
            "SELECT status FROM director_worker_wave_agents WHERE wave_id=%s AND agent_id='agent-a'",
            (wave_id,),
        ).fetchone()[0]
        event = conn.execute(
            "SELECT event_type, actor_type, actor_id, idempotency_key, payload FROM director_mission_events WHERE mission_id=%s",
            (mission,),
        ).fetchone()
    assert mission_row == (1, "recovery")
    assert wave_status == "failed"
    assert agent_status == "not_started"
    assert event[0] == "worker_wave.reconciliation.requested"
    assert event[1:4] == ("operator", "operator-1", "worker-wave-reconciliation:" + key)
    assert event[4]["reason"] == "Operator reviewed stale wave"
    assert event[4]["automatic_retry_permitted"] is False


def test_audited_reconciliation_holds_possible_invocation_without_releasing_wave():
    mission = create_mission(("agent-a",))
    with psycopg.connect(DSN) as conn:
        wave_id = admit(conn, mission, [agent_payload("agent-a")])["wave_id"]
        claim = conn.execute(
            "SELECT public.claim_director_worker_wave_agent(%s,%s,%s,%s)",
            (WS, mission, wave_id, "agent-a"),
        ).fetchone()[0]
        assert claim["claimed"] is True
        conn.execute(
            "UPDATE director_worker_waves SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE wave_id=%s",
            (wave_id,),
        )
        result, _, _ = audited_reconcile(conn, mission, wave_id)

    assert result["status"] == "needs_reconciliation"
    assert result["recovery"] == "outcome_unknown"
    assert result["automatic_retry_permitted"] is False
    with psycopg.connect(DSN) as conn:
        wave_status = conn.execute(
            "SELECT status FROM director_worker_waves WHERE wave_id=%s",
            (wave_id,),
        ).fetchone()[0]
        agent_status = conn.execute(
            "SELECT status FROM director_worker_wave_agents WHERE wave_id=%s AND agent_id='agent-a'",
            (wave_id,),
        ).fetchone()[0]
        event_count = conn.execute(
            "SELECT count(*) FROM director_mission_events WHERE mission_id=%s",
            (mission,),
        ).fetchone()[0]
    assert wave_status == "needs_reconciliation"
    assert agent_status == "dispatching"
    assert event_count == 1


def test_audited_reconciliation_replay_is_idempotent_after_mission_version_advances():
    mission = create_mission(("agent-a",))
    with psycopg.connect(DSN) as conn:
        wave_id = admit(conn, mission, [agent_payload("agent-a")])["wave_id"]
        conn.execute(
            "UPDATE director_worker_waves SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE wave_id=%s",
            (wave_id,),
        )
        first, key, fingerprint = audited_reconcile(conn, mission, wave_id)

    with psycopg.connect(DSN) as conn:
        replay, _, _ = audited_reconcile(
            conn, mission, wave_id, key=key, fingerprint=fingerprint, expected_version=0
        )
        version = conn.execute(
            "SELECT version FROM director_missions WHERE mission_id=%s",
            (mission,),
        ).fetchone()[0]
        count = conn.execute(
            "SELECT count(*) FROM director_mission_events WHERE mission_id=%s",
            (mission,),
        ).fetchone()[0]
    assert first["replayed"] is False
    assert replay["replayed"] is True
    assert version == 1
    assert count == 1


def test_audited_reconciliation_refuses_live_lease_without_journal_write():
    mission = create_mission(("agent-a",))
    with psycopg.connect(DSN) as conn:
        wave_id = admit(conn, mission, [agent_payload("agent-a")])["wave_id"]
        result, _, _ = audited_reconcile(conn, mission, wave_id)
        version = conn.execute(
            "SELECT version FROM director_missions WHERE mission_id=%s",
            (mission,),
        ).fetchone()[0]
        event_count = conn.execute(
            "SELECT count(*) FROM director_mission_events WHERE mission_id=%s",
            (mission,),
        ).fetchone()[0]
    assert result["recovery"] == "lease_not_expired"
    assert result["automatic_retry_permitted"] is False
    assert version == 0
    assert event_count == 0


def test_audited_reconciliation_rejects_stale_mission_version_without_wave_mutation():
    mission = create_mission(("agent-a",))
    with psycopg.connect(DSN) as conn:
        wave_id = admit(conn, mission, [agent_payload("agent-a")])["wave_id"]
        conn.execute(
            "UPDATE director_worker_waves SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE wave_id=%s",
            (wave_id,),
        )
        result, _, _ = audited_reconcile(
            conn, mission, wave_id, expected_version=9
        )
        wave_status = conn.execute(
            "SELECT status FROM director_worker_waves WHERE wave_id=%s",
            (wave_id,),
        ).fetchone()[0]
        event_count = conn.execute(
            "SELECT count(*) FROM director_mission_events WHERE mission_id=%s",
            (mission,),
        ).fetchone()[0]
    assert result["error"] == "director_worker_wave_mission_version_conflict"
    assert wave_status == "admitted"
    assert event_count == 0
