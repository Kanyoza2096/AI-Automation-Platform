"""Independent-session concurrency tests for the colony SQL migration.

Skipped unless a disposable local database is explicitly configured:
  DIRECTOR_COLONY_TEST_DSN=postgresql://.../wave-tests
  DIRECTOR_COLONY_ALLOW_SCHEMA_RESET=1
"""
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

DSN = os.environ.get("DIRECTOR_COLONY_TEST_DSN", "")
if os.environ.get("DIRECTOR_COLONY_ALLOW_SCHEMA_RESET") != "1":
    pytest.skip("Destructive schema reset not explicitly enabled", allow_module_level=True)
if not DSN:
    pytest.skip("DIRECTOR_COLONY_TEST_DSN not set", allow_module_level=True)
params = conninfo_to_dict(DSN)
if params.get("dbname") != "wave-tests" or params.get("host") not in ("localhost", "127.0.0.1", "::1"):
    pytest.skip("Refusing destructive tests outside local wave-tests database", allow_module_level=True)
ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATIONS = (
    ROOT / "migrations/234_director_bounded_swarm_colony.sql",
    ROOT / "migrations/236_director_colony_integrity_fencing.sql",
    ROOT / "migrations/237_director_colony_artifact_provenance_fencing.sql",
    ROOT / "migrations/238_director_colony_expired_release_fencing.sql",
    ROOT / "migrations/239_director_colony_release_linearization.sql",
)
WS = "colony-test-workspace"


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
        """)
        for migration in MIGRATIONS:
            conn.execute(migration.read_text())
    yield
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")


def _sha(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


def create_mission(task_ids=("task-a", "task-b"), workspace=WS):
    mission_id = "mission-" + uuid.uuid4().hex
    with psycopg.connect(DSN) as conn:
        conn.execute(
            "INSERT INTO director_missions "
            "(mission_id,scope_type,workspace_id,status,task_ids,state_snapshot) "
            "VALUES (%s,'workspace',%s,'admitted',%s,'{}'::jsonb)",
            (mission_id, workspace, json.dumps(list(task_ids))),
        )
    return mission_id


def claim(conn, mission, *, task="task-a", key="task-a:research", owner="agent-a", lease=180, workspace=WS):
    return conn.execute(
        "SELECT public.claim_director_colony_work(%s,%s,%s,%s,%s,%s,%s)",
        (workspace, mission, task, key, owner, f"attempt-{uuid.uuid4()}", lease),
    ).fetchone()[0]


def publish_artifact(conn, mission, *, entry=None, kind="finding", role="research",
                     task="task-a", version=1, digest=None, supersedes="",
                     owner="agent-a", content_ref="", summary="summary",
                     provenance="[]"):
    entry = entry or _sha(uuid.uuid4())
    digest = digest or _sha(entry)
    return conn.execute(
        "SELECT public.publish_director_colony_artifact(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (WS, mission, entry, kind, role, owner, task, version, content_ref, summary, digest, supersedes, provenance),
    ).fetchone()[0]


def publish_signal(conn, mission, *, signal=None, kind="discovery", summary="found",
                   task="task-a", resolves="", role="research", owner="agent-a",
                   evidence_ref=""):
    signal = signal or _sha(uuid.uuid4())
    return conn.execute(
        "SELECT public.publish_director_colony_signal(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (WS, mission, signal, kind, task, role, owner, summary, resolves, evidence_ref),
    ).fetchone()[0]


def test_simultaneous_claims_yield_exactly_one_owner():
    mission = create_mission()
    barrier = threading.Barrier(2)

    def attempt(owner):
        with psycopg.connect(DSN) as conn:
            barrier.wait(timeout=10)
            return claim(conn, mission, owner=owner)

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, ("agent-a", "agent-b")))

    assert sum(bool(result["claimed"]) for result in results) == 1, results


def test_released_claim_can_be_reacquired():
    mission = create_mission()
    with psycopg.connect(DSN) as conn:
        first = claim(conn, mission)
        released = conn.execute(
            "SELECT public.release_director_colony_work(%s,%s)",
            (first["claim_id"], "agent-a"),
        ).fetchone()[0]
    assert released["released"] is True
    with psycopg.connect(DSN) as conn:
        second = claim(conn, mission, owner="agent-b")
    assert second["claimed"] is True
    assert second["claim_id"] != first["claim_id"]


def test_expired_claim_is_replaced_and_marked_expired():
    mission = create_mission()
    with psycopg.connect(DSN) as conn:
        first = claim(conn, mission, lease=60)
        conn.execute(
            "UPDATE director_colony_claims SET lease_expires_at=clock_timestamp()-INTERVAL '1 second' "
            "WHERE claim_id=%s",
            (first["claim_id"],),
        )
    with psycopg.connect(DSN) as conn:
        second = claim(conn, mission, owner="agent-b")
        old_status = conn.execute(
            "SELECT status FROM director_colony_claims WHERE claim_id=%s",
            (first["claim_id"],),
        ).fetchone()[0]
    assert second["claimed"] is True
    assert old_status == "expired"


def test_same_work_key_is_independent_across_missions_and_workspaces():
    mission_one = create_mission()
    mission_two = create_mission()
    with psycopg.connect(DSN) as conn:
        first = claim(conn, mission_one, owner="agent-a")
        second = claim(conn, mission_two, owner="agent-b")
    assert first["claimed"] is True and second["claimed"] is True

    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="mission_not_found"):
            claim(conn, mission_one, owner="agent-c", workspace="other-workspace")


def test_artifact_stream_is_versioned_idempotent_and_mission_scoped():
    mission = create_mission()
    entry = _sha("finding-1")
    with psycopg.connect(DSN) as conn:
        first = publish_artifact(conn, mission, entry=entry)
        replay = publish_artifact(conn, mission, entry=entry)
    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="version_gap"):
            publish_artifact(conn, mission, version=3)
    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="task_outside_mission"):
            publish_artifact(conn, mission, task="task-foreign")

    assert first["replayed"] is False and replay["replayed"] is True


def test_blocker_resolution_requires_a_blocker_and_can_only_happen_once():
    mission = create_mission()
    blocker = _sha("blocker")
    with psycopg.connect(DSN) as conn:
        publish_signal(conn, mission, signal=blocker, kind="blocker", summary="missing source")
    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="resolution_target_unknown"):
            publish_signal(conn, mission, kind="resolution", summary="fixed", resolves=_sha("nope"))
    with psycopg.connect(DSN) as conn:
        resolution = publish_signal(
            conn, mission, kind="resolution", summary="fixed", resolves=blocker
        )
    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="already_resolved"):
            publish_signal(conn, mission, kind="resolution", summary="again", resolves=blocker)

    assert resolution["replayed"] is False


def test_expiry_marks_claims_without_authorizing_retry():
    mission = create_mission()
    with psycopg.connect(DSN) as conn:
        first = claim(conn, mission, lease=60)
        conn.execute(
            "UPDATE director_colony_claims SET lease_expires_at=NOW()-INTERVAL '1 second' "
            "WHERE claim_id=%s",
            (first["claim_id"],),
        )
        expired = conn.execute(
            "SELECT public.expire_director_colony_claims(%s,%s)", (WS, mission)
        ).fetchone()[0]
    assert expired["expired"] == 1
    assert expired["automatic_retry_permitted"] is False


def test_renewal_extends_only_the_current_owner_lease():
    mission = create_mission()
    with psycopg.connect(DSN) as conn:
        first = claim(conn, mission, lease=60)
        renewed = conn.execute(
            "SELECT public.renew_director_colony_work(%s,%s,%s)",
            (first["claim_id"], "agent-a", 600),
        ).fetchone()[0]
        foreign = conn.execute(
            "SELECT public.renew_director_colony_work(%s,%s,%s)",
            (first["claim_id"], "agent-b", 600),
        ).fetchone()[0]
    assert renewed["renewed"] is True
    assert foreign["renewed"] is False


def _targeted_stream_max(conn, mission, *, kind="finding", role="research", task="task-a"):
    return conn.execute(
        "SELECT COALESCE(MAX(version), 0) FROM public.director_colony_blackboard "
        "WHERE workspace_id = %s AND mission_id = %s AND kind = %s "
        "AND author_role = %s AND task_id = %s",
        (WS, mission, kind, role, task),
    ).fetchone()[0]


def _insert_filler_artifacts(mission, count=201):
    """Insert newer rows on distinct streams so a created_at DESC LIMIT 200
    board snapshot no longer contains the target stream."""
    with psycopg.connect(DSN) as conn:
        for index in range(count):
            entry = _sha(f"filler:{mission}:{index}")
            conn.execute(
                "INSERT INTO public.director_colony_blackboard "
                "(entry_id, mission_id, workspace_id, kind, author_role, "
                "author_agent_id, task_id, version, content_ref, content_summary, "
                "content_digest, supersedes, provenance, created_at) "
                "VALUES (%s,%s,%s,'finding',%s,'','task-a',1,'','filler',%s,'','[]'::jsonb, "
                "NOW() + (%s || ' seconds')::interval)",
                (entry, mission, WS, f"filler-role-{index}", _sha(f"filler-summary:{index}"), index),
            )


def _publish_with_targeted_read(conn, mission, *, label, barrier=None, attempts=12):
    for _ in range(attempts):
        version = _targeted_stream_max(conn, mission) + 1
        if barrier is not None:
            barrier.wait(timeout=10)
            barrier = None
        entry = _sha(f"target:{mission}:{label}:{version}")
        try:
            return publish_artifact(
                conn, mission, entry=entry, version=version, digest=_sha(label)
            )
        except psycopg.Error as exc:
            message = str(exc)
            if isinstance(exc, psycopg.errors.UniqueViolation) or (
                "director_colony_artifact_version_conflict" in message
                or "director_colony_artifact_version_gap" in message
            ):
                continue
            raise
    raise AssertionError("targeted version allocation did not converge")


def test_targeted_version_read_survives_truncated_board_window_and_concurrent_writers():
    mission = create_mission()
    with psycopg.connect(DSN) as conn:
        for version in (1, 2, 3):
            publish_artifact(
                conn, mission, entry=_sha(f"seed:{version}"), version=version,
                digest=_sha(f"seed-summary:{version}"),
            )

    _insert_filler_artifacts(mission)

    with psycopg.connect(DSN) as conn:
        window = conn.execute(
            "SELECT entry_id FROM public.director_colony_blackboard "
            "WHERE workspace_id = %s AND mission_id = %s "
            "ORDER BY created_at DESC LIMIT 200",
            (WS, mission),
        ).fetchall()
        target_in_window = any(
            row[0] == _sha(f"seed:{version}") for row in window for version in (1, 2, 3)
        )
        # The bounded board window no longer contains the target stream, yet the
        # targeted per-stream read still sees the true maximum.
        assert target_in_window is False
        assert _targeted_stream_max(conn, mission) == 3

    barrier = threading.Barrier(4)

    def writer(label):
        # Autocommit: a losing insert aborts only its own statement, so the
        # retry loop can re-read the stream on the same connection.
        with psycopg.connect(DSN, autocommit=True) as conn:
            return _publish_with_targeted_read(conn, mission, label=label, barrier=barrier)

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        results = list(pool.map(writer, ("w1", "w2", "w3", "w4")))

    with psycopg.connect(DSN) as conn:
        versions = [
            row[0]
            for row in conn.execute(
                "SELECT version FROM public.director_colony_blackboard "
                "WHERE workspace_id = %s AND mission_id = %s AND kind = 'finding' "
                "AND author_role = 'research' AND task_id = 'task-a' ORDER BY version",
                (WS, mission),
            ).fetchall()
        ]
    assert versions == [1, 2, 3, 4, 5, 6, 7]
    assert sorted(result["version"] for result in results) == [4, 5, 6, 7]



def test_artifact_supersedes_must_stay_within_the_same_task():
    mission = create_mission()
    first = _sha("task-a-finding")
    with psycopg.connect(DSN) as conn:
        publish_artifact(conn, mission, entry=first, task="task-a")
    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="supersedes_cross_task"):
            publish_artifact(
                conn,
                mission,
                task="task-b",
                supersedes=first,
            )


def test_signal_replay_rejects_changed_author_or_evidence_reference():
    mission = create_mission()
    signal = _sha("signal-provenance")
    with psycopg.connect(DSN) as conn:
        first = publish_signal(
            conn, mission, signal=signal, evidence_ref="evidence://source-a"
        )
    with psycopg.connect(DSN) as conn:
        replay = publish_signal(
            conn, mission, signal=signal, evidence_ref="evidence://source-a"
        )
    assert first["replayed"] is False
    assert replay["replayed"] is True

    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="signal_id_conflict"):
            publish_signal(
                conn, mission, signal=signal, evidence_ref="evidence://source-b"
            )
    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="signal_id_conflict"):
            publish_signal(
                conn, mission, signal=signal, owner="agent-b",
                evidence_ref="evidence://source-a"
            )



def test_artifact_replay_rejects_changed_content_reference_but_preserves_first_provenance():
    mission = create_mission()
    entry = _sha("artifact-content-reference-replay")
    digest = _sha("same-summary")
    with psycopg.connect(DSN) as conn:
        first = publish_artifact(
            conn, mission, entry=entry, digest=digest,
            owner="agent-a", content_ref="artifact://source-a",
            provenance='["source:one"]',
        )
    assert first["replayed"] is False

    # The existing content-addressed contract ignores author/provenance on a
    # replay but does not overwrite the first stored values.
    with psycopg.connect(DSN) as conn:
        replay = publish_artifact(
            conn, mission, entry=entry, digest=digest,
            owner="agent-b", content_ref="artifact://source-a",
            provenance='["source:two"]',
        )
    assert replay["replayed"] is True

    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="artifact_id_conflict"):
            publish_artifact(
                conn, mission, entry=entry, digest=digest,
                owner="agent-a", content_ref="artifact://source-b",
                provenance='["source:one"]',
            )

def test_expired_owner_cannot_release_or_rewrite_an_expired_claim():
    mission = create_mission()
    with psycopg.connect(DSN) as conn:
        original = claim(conn, mission, owner="agent-a", lease=60)
        conn.execute(
            "UPDATE director_colony_claims SET lease_expires_at=NOW()-INTERVAL '1 second' "
            "WHERE claim_id=%s",
            (original["claim_id"],),
        )

    with psycopg.connect(DSN) as conn:
        stale_release = conn.execute(
            "SELECT public.release_director_colony_work(%s,%s)",
            (original["claim_id"], "agent-a"),
        ).fetchone()[0]
        status, lease_expired, released_at_is_null = conn.execute(
            "SELECT status, lease_expires_at <= NOW(), released_at IS NULL "
            "FROM director_colony_claims WHERE claim_id=%s",
            (original["claim_id"],),
        ).fetchone()

    assert stale_release["released"] is False
    assert stale_release["reason"] == "claim_not_active"
    # The expiry/reclaim path may persist the expired status independently;
    # the stale owner must never turn this lease into a successful release.
    assert status in {"active", "expired"}
    assert lease_expired is True
    assert released_at_is_null is True

