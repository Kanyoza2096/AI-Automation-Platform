"""PostgreSQL contract tests for scheduled Director inbox/proposal migrations.

The schema reset is guarded by an exact disposable database name and localhost
host. These tests never connect to an application or production database.
"""
from __future__ import annotations

import os
import pathlib
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb
import pytest


DSN = os.environ.get("DIRECTOR_SCHEDULED_PROPOSAL_TEST_DSN", "")
if not DSN:
    pytest.skip("DIRECTOR_SCHEDULED_PROPOSAL_TEST_DSN not set", allow_module_level=True)
PARAMS = conninfo_to_dict(DSN)
if (
    PARAMS.get("dbname") != "director-scheduled-proposals-tests"
    or PARAMS.get("host") not in ("localhost", "127.0.0.1", "::1")
):
    pytest.skip(
        "Refusing destructive test outside local director-scheduled-proposals-tests database",
        allow_module_level=True,
    )

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATIONS = [
    ROOT / "migrations/109_v70_8_scheduled_post_claim_reconciliation.sql",
    ROOT / "migrations/212_director_scheduled_mission_request_inbox.sql",
    ROOT / "migrations/213_director_scheduled_mission_proposals.sql",
    ROOT / "migrations/20261216143500_preserve_scheduler_director_intake_after_job_archive.sql",
    ROOT / "migrations/20261216210000_hold_scheduler_director_intake_conflicts.sql",
    ROOT / "migrations/20261227170000_scheduled_post_director_atomic_intake.sql",
]


@pytest.fixture(scope="session", autouse=True)
def schema():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("""
            DROP SCHEMA public CASCADE;
            CREATE SCHEMA public;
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

            CREATE EXTENSION IF NOT EXISTS pgcrypto;
            CREATE TABLE public.brands (
                id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                UNIQUE (workspace_id, id)
            );

            CREATE TABLE public.automation_jobs (
                id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                brand_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                status TEXT NOT NULL
            );

            CREATE TABLE public.automation_job_recovery_archive (
                job_id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                brand_id TEXT NOT NULL,
                attempt_count INTEGER NOT NULL,
                archive_reason TEXT NOT NULL,
                archived_at TIMESTAMPTZ NOT NULL,
                archived_job JSONB NOT NULL
            );

            CREATE TABLE public.events (
                id BIGSERIAL PRIMARY KEY,
                event_name TEXT NOT NULL,
                payload JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );

            CREATE TABLE public.scheduled_posts (
                id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                brand_id TEXT NOT NULL,
                caption TEXT NOT NULL,
                scheduled_for TIMESTAMPTZ,
                status TEXT NOT NULL,
                started_at TIMESTAMPTZ,
                outbox_id TEXT,
                error TEXT
            );
        """)
        for migration in MIGRATIONS:
            conn.execute(migration.read_text(encoding="utf-8"))
    yield
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")


def _seed_request(conn, *, workspace_id="workspace-a", brand_id=None):
    suffix = uuid.uuid4().hex[:12]
    brand_id = brand_id or f"brand-{suffix}"
    automation_job_id = f"job-{suffix}"
    job_id = f"pub_20261209_{suffix}"
    job_key = f"{brand_id}-2026-12-09-7-content"
    request_id = f"request-{suffix}"
    conn.execute(
        "INSERT INTO public.brands(id, workspace_id) VALUES (%s, %s)",
        (brand_id, workspace_id),
    )
    conn.execute(
        """
        INSERT INTO public.automation_jobs(
            id, workspace_id, brand_id, job_id, idempotency_key, status
        ) VALUES (%s, %s, %s, %s, %s, 'CREATED')
        """,
        (automation_job_id, workspace_id, brand_id, job_id, job_key),
    )
    request = {
        "schema_version": "kdo.director.scheduled-content-mission-request.v1",
        "request_id": request_id,
        "workspace_id": workspace_id,
        "brand_id": brand_id,
        "automation_job_id": automation_job_id,
        "job_id": job_id,
        "automation_job_idempotency_key": job_key,
        "idempotency_key": f"scheduled-content:{job_key}",
        "correlation_id": f"correlation-{suffix}",
        "trigger_source": "scheduled",
        "scheduled_slot": {
            "date": "2026-12-09",
            "hour": 7,
            "timezone": "Africa/Blantyre",
        },
        "platform": "facebook",
        "objective": "Fulfil the approved scheduled slot objective.",
        "expected_outcome": "A reviewed advisory proposal.",
        "governance": {
            "advisory_only": True,
            "mission_admission_required": True,
            "external_actions_authorized": False,
            "publishing_must_use_existing_action_kernel": True,
        },
        "request_fingerprint": "a" * 64,
    }
    conn.execute(
        """
        INSERT INTO public.events(event_name, payload, created_at)
        VALUES ('director.scheduled_content_mission.requested', %s, now() - interval '1 minute')
        """,
        (Jsonb(request),),
    )
    result = conn.execute(
        "SELECT public.record_director_scheduled_mission_request(%s)",
        (Jsonb(request),),
    ).fetchone()[0]
    assert result["received"] is True
    return request


def _claim(conn, request):
    return conn.execute(
        """
        SELECT public.claim_director_scheduled_mission_request(%s, %s, %s)
        """,
        (request["workspace_id"], request["request_id"], 300),
    ).fetchone()[0]


def _proposal_payload(request, proposal_id, status="review_required"):
    return {
        "schema_version": "kdo.director.scheduled-content-mission-proposal.v1",
        "proposal_id": proposal_id,
        "request_id": request["request_id"],
        "workspace_id": request["workspace_id"],
        "status": status,
        "authority": "none",
        "advisory_only": True,
        "execution_started": False,
        "tasks_created": False,
        "mission_admitted": False,
        "agents_spawned": False,
        "external_actions_authorized": False,
    }


def _save_proposal(conn, request, claim, *, status="review_required"):
    proposal_id = "proposal-" + uuid.uuid4().hex[:12]
    payload = _proposal_payload(request, proposal_id, status)
    result = conn.execute(
        """
        SELECT public.record_director_scheduled_mission_proposal(
            %s, %s, %s, %s, %s, %s, %s
        )
        """,
        (
            request["workspace_id"],
            request["request_id"],
            claim["processing_token"],
            proposal_id,
            "b" * 64,
            status,
            Jsonb(payload),
        ),
    ).fetchone()[0]
    return proposal_id, payload, result


def test_migrations_create_restricted_tenant_tables_and_service_role_functions():
    with psycopg.connect(DSN) as conn:
        inbox_rls = conn.execute(
            "SELECT relrowsecurity FROM pg_class WHERE oid='public.director_scheduled_mission_requests'::regclass"
        ).fetchone()[0]
        proposal_rls = conn.execute(
            "SELECT relrowsecurity FROM pg_class WHERE oid='public.director_scheduled_mission_proposals'::regclass"
        ).fetchone()[0]
        anon_select = conn.execute(
            "SELECT has_table_privilege('anon', 'public.director_scheduled_mission_proposals', 'SELECT')"
        ).fetchone()[0]
        service_select = conn.execute(
            "SELECT has_table_privilege('service_role', 'public.director_scheduled_mission_proposals', 'SELECT')"
        ).fetchone()[0]
        anon_claim = conn.execute(
            """
            SELECT has_function_privilege(
                'anon',
                'public.claim_director_scheduled_mission_request(text,text,integer)',
                'EXECUTE'
            )
            """
        ).fetchone()[0]
        service_claim = conn.execute(
            """
            SELECT has_function_privilege(
                'service_role',
                'public.claim_director_scheduled_mission_request(text,text,integer)',
                'EXECUTE'
            )
            """
        ).fetchone()[0]

    assert inbox_rls is True
    assert proposal_rls is True
    assert anon_select is False
    assert service_select is True
    assert anon_claim is False
    assert service_claim is True


def test_deterministic_intake_conflict_is_durably_held_for_reconciliation():
    with psycopg.connect(DSN) as conn:
        request = _seed_request(conn)
        conflict = conn.execute(
            """
            SELECT public.record_director_scheduled_mission_intake_hold(%s, %s)
            """,
            (Jsonb(request), "idempotency_fingerprint_conflict"),
        ).fetchone()[0]
        stored = conn.execute(
            """
            SELECT status, reason_code, occurrence_count, request_fingerprint
              FROM public.director_scheduled_mission_intake_holds
             WHERE workspace_id=%s AND request_id=%s
            """,
            (request["workspace_id"], request["request_id"]),
        ).fetchone()
        replay = conn.execute(
            """
            SELECT public.record_director_scheduled_mission_intake_hold(%s, %s)
            """,
            (Jsonb(request), "idempotency_fingerprint_conflict"),
        ).fetchone()[0]
        count = conn.execute(
            """
            SELECT occurrence_count
              FROM public.director_scheduled_mission_intake_holds
             WHERE workspace_id=%s AND request_id=%s
            """,
            (request["workspace_id"], request["request_id"]),
        ).fetchone()[0]

    assert conflict["held"] is True
    assert conflict["status"] == "held_for_reconciliation"
    assert stored[0] == "held_for_reconciliation"
    assert stored[1] == "idempotency_fingerprint_conflict"
    assert stored[2] == 1
    assert stored[3] == request["request_fingerprint"]
    assert replay["held"] is True
    assert count == 2


def test_existing_slot_receipt_rejects_replacement_job_identity():
    with psycopg.connect(DSN) as conn:
        request = _seed_request(conn)
        replacement = dict(request)
        replacement["request_id"] = "replacement-" + uuid.uuid4().hex[:10]
        replacement["automation_job_id"] = "replacement-job"
        replacement["job_id"] = "pub_20261209_replacement"
        replacement["automation_job_idempotency_key"] = "replacement-slot-key"
        replacement["idempotency_key"] = request["idempotency_key"]
        replacement["request_fingerprint"] = "c" * 64
        rejected = conn.execute(
            "SELECT public.record_director_scheduled_mission_request(%s)",
            (Jsonb(replacement),),
        ).fetchone()[0]

    assert rejected["received"] is False
    assert rejected["error"] == "request_identity_invalid"


def test_request_receipt_is_idempotent_and_brand_workspace_scoped():
    with psycopg.connect(DSN) as conn:
        request = _seed_request(conn)
        replay = conn.execute(
            "SELECT public.record_director_scheduled_mission_request(%s)",
            (Jsonb(request),),
        ).fetchone()[0]
        assert replay["received"] is True
        assert replay["replayed"] is True

        mismatch = dict(request)
        mismatch["request_id"] = "cross-workspace-" + uuid.uuid4().hex[:10]
        mismatch["workspace_id"] = "workspace-b"
        rejected = conn.execute(
            "SELECT public.record_director_scheduled_mission_request(%s)",
            (Jsonb(mismatch),),
        ).fetchone()[0]

    assert rejected["received"] is False
    assert rejected["error"] == "brand_workspace_mismatch"


def test_request_claim_lease_blocks_parallel_claim_and_release_makes_it_retryable():
    with psycopg.connect(DSN) as conn:
        request = _seed_request(conn)
        first = _claim(conn, request)
        second = _claim(conn, request)
        released = conn.execute(
            """
            SELECT public.release_director_scheduled_mission_request(%s, %s, %s)
            """,
            (request["workspace_id"], request["request_id"], first["processing_token"]),
        ).fetchone()[0]
        third = _claim(conn, request)

    assert first["claimed"] is True
    assert second["claimed"] is False
    assert second["status"] == "processing"
    assert released["released"] is True
    assert third["claimed"] is True
    assert third["processing_token"] != first["processing_token"]


def test_proposal_persistence_is_review_only_and_replay_safe():
    with psycopg.connect(DSN) as conn:
        request = _seed_request(conn)
        claim = _claim(conn, request)
        proposal_id, payload, saved = _save_proposal(conn, request, claim)

        # Replay after the original transaction committed does not require the
        # original lease to remain active and does not create another row.
        replay = conn.execute(
            """
            SELECT public.record_director_scheduled_mission_proposal(
                %s, %s, %s, %s, %s, %s, %s
            )
            """,
            (
                request["workspace_id"],
                request["request_id"],
                claim["processing_token"],
                proposal_id,
                "b" * 64,
                "review_required",
                Jsonb(payload),
            ),
        ).fetchone()[0]

        inbox = conn.execute(
            """
            SELECT status, proposal_id, processing_token, processing_lease_until
              FROM public.director_scheduled_mission_requests
             WHERE request_id = %s
            """,
            (request["request_id"],),
        ).fetchone()
        proposal_count = conn.execute(
            "SELECT count(*) FROM public.director_scheduled_mission_proposals WHERE request_id=%s",
            (request["request_id"],),
        ).fetchone()[0]

    assert saved["persisted"] is True
    assert saved["replayed"] is False
    assert replay["persisted"] is True
    assert replay["replayed"] is True
    assert inbox[0] == "proposal_ready"
    assert inbox[1] == proposal_id
    assert inbox[2] is None
    assert inbox[3] is None
    assert proposal_count == 1
    assert payload["authority"] == "none"
    assert payload["external_actions_authorized"] is False


def test_blocked_proposal_can_be_archived_when_brand_no_longer_exists():
    with psycopg.connect(DSN) as conn:
        request = _seed_request(conn)
        claim = _claim(conn, request)
        conn.execute(
            "DELETE FROM public.brands WHERE id=%s AND workspace_id=%s",
            (request["brand_id"], request["workspace_id"]),
        )
        _proposal_id, _payload, saved = _save_proposal(
            conn, request, claim, status="blocked"
        )
        status = conn.execute(
            "SELECT status FROM public.director_scheduled_mission_requests WHERE request_id=%s",
            (request["request_id"],),
        ).fetchone()[0]

    assert saved["persisted"] is True
    assert saved["status"] == "blocked"
    assert status == "blocked"


def _archive_unstarted_job(conn, request, *, archive_reason="abandoned_unstarted_created", attempt_count=0):
    snapshot = {
        "id": request["automation_job_id"],
        "workspace_id": request["workspace_id"],
        "brand_id": request["brand_id"],
        "job_id": request["job_id"],
        "idempotency_key": request["automation_job_idempotency_key"],
        "status": "CREATED",
        "source": "scheduled",
        "workflow_type": "content_publish",
        "attempt_count": 0,
        "started_at": None,
        "completed_at": None,
        "decision_id": None,
        "platform_post_id": None,
        "result": None,
        "last_error_code": None,
        "scheduled_for": "2026-12-09T05:00:00+00:00",
    }
    conn.execute(
        """
        INSERT INTO public.automation_job_recovery_archive(
            job_id, idempotency_key, workspace_id, brand_id, attempt_count,
            archive_reason, archived_at, archived_job
        ) VALUES (%s, %s, %s, %s, %s, %s, now(), %s)
        """,
        (
            request["job_id"],
            request["automation_job_idempotency_key"],
            request["workspace_id"],
            request["brand_id"],
            attempt_count,
            archive_reason,
            Jsonb(snapshot),
        ),
    )
    conn.execute(
        "DELETE FROM public.automation_jobs WHERE id=%s",
        (request["automation_job_id"],),
    )


def test_archived_unstarted_job_is_accepted_only_with_exact_prior_scheduler_event():
    with psycopg.connect(DSN) as conn:
        request = _seed_request(conn)
        conn.execute(
            "DELETE FROM public.director_scheduled_mission_requests WHERE request_id=%s",
            (request["request_id"],),
        )
        _archive_unstarted_job(conn, request)
        receipt = conn.execute(
            "SELECT public.record_director_scheduled_mission_request(%s)",
            (Jsonb(request),),
        ).fetchone()[0]

    assert receipt["received"] is True
    assert receipt["replayed"] is False
    assert receipt["request_id"] == request["request_id"]


def test_archived_unstarted_job_without_prior_scheduler_event_is_rejected():
    with psycopg.connect(DSN) as conn:
        request = _seed_request(conn)
        conn.execute(
            "DELETE FROM public.director_scheduled_mission_requests WHERE request_id=%s",
            (request["request_id"],),
        )
        _archive_unstarted_job(conn, request)
        conn.execute(
            """
            DELETE FROM public.events
             WHERE event_name='director.scheduled_content_mission.requested'
               AND payload->>'request_id'=%s
            """,
            (request["request_id"],),
        )
        receipt = conn.execute(
            "SELECT public.record_director_scheduled_mission_request(%s)",
            (Jsonb(request),),
        ).fetchone()[0]

    assert receipt["received"] is False
    assert receipt["error"] == "automation_job_scope_or_state_mismatch"


def test_archived_unstarted_job_rejects_wrong_archive_reason_or_attempt_count():
    for archive_reason, attempt_count in (
        ("three_failed_attempts", 0),
        ("abandoned_unstarted_created", 1),
    ):
        with psycopg.connect(DSN) as conn:
            request = _seed_request(conn)
            conn.execute(
                "DELETE FROM public.director_scheduled_mission_requests WHERE request_id=%s",
                (request["request_id"],),
            )
            _archive_unstarted_job(
                conn,
                request,
                archive_reason=archive_reason,
                attempt_count=attempt_count,
            )
            receipt = conn.execute(
                "SELECT public.record_director_scheduled_mission_request(%s)",
                (Jsonb(request),),
            ).fetchone()[0]

        assert receipt["received"] is False
        assert receipt["error"] == "automation_job_scope_or_state_mismatch"


def test_existing_inbox_replay_survives_later_source_job_archive():
    with psycopg.connect(DSN) as conn:
        request = _seed_request(conn)
        conn.execute(
            "DELETE FROM public.automation_jobs WHERE id=%s",
            (request["automation_job_id"],),
        )
        replay = conn.execute(
            "SELECT public.record_director_scheduled_mission_request(%s)",
            (Jsonb(request),),
        ).fetchone()[0]

    assert replay["received"] is True
    assert replay["replayed"] is True


def test_archived_unstarted_job_requires_scheduler_event_to_precede_archive():
    with psycopg.connect(DSN) as conn:
        request = _seed_request(conn)
        conn.execute(
            "DELETE FROM public.director_scheduled_mission_requests WHERE request_id=%s",
            (request["request_id"],),
        )
        _archive_unstarted_job(conn, request)
        conn.execute(
            """
            UPDATE public.automation_job_recovery_archive
               SET archived_at = now() - interval '2 minutes'
             WHERE job_id = %s
            """,
            (request["job_id"],),
        )
        receipt = conn.execute(
            "SELECT public.record_director_scheduled_mission_request(%s)",
            (Jsonb(request),),
        ).fetchone()[0]

    assert receipt["received"] is False
    assert receipt["error"] == "automation_job_scope_or_state_mismatch"


def test_invalid_live_job_row_cannot_be_overridden_by_matching_old_archive():
    with psycopg.connect(DSN) as conn:
        request = _seed_request(conn)
        conn.execute(
            "DELETE FROM public.director_scheduled_mission_requests WHERE request_id=%s",
            (request["request_id"],),
        )
        _archive_unstarted_job(conn, request)
        conn.execute(
            """
            INSERT INTO public.automation_jobs(
                id, workspace_id, brand_id, job_id, idempotency_key, status
            ) VALUES (%s, %s, %s, %s, %s, 'FAILED')
            """,
            (
                request["automation_job_id"],
                request["workspace_id"],
                request["brand_id"],
                request["job_id"],
                request["automation_job_idempotency_key"],
            ),
        )
        receipt = conn.execute(
            "SELECT public.record_director_scheduled_mission_request(%s)",
            (Jsonb(request),),
        ).fetchone()[0]

    assert receipt["received"] is False
    assert receipt["error"] == "automation_job_scope_or_state_mismatch"


def _seed_scheduled_post_request(
    conn, *, caption="Original scheduled caption", workspace_id="workspace-a"
):
    suffix = uuid.uuid4().hex[:12]
    brand_id = f"brand-{suffix}"
    automation_job_id = f"job-{suffix}"
    job_id = f"pub_scheduled_post_{suffix}"
    job_key = f"scheduled-post-{suffix}"
    request_id = f"request-{suffix}"
    source_id = f"scheduled-post-{suffix}"
    conn.execute(
        "INSERT INTO public.brands(id, workspace_id, status) VALUES (%s, %s, 'active')",
        (brand_id, workspace_id),
    )
    conn.execute(
        """
        INSERT INTO public.automation_jobs(
            id, workspace_id, brand_id, job_id, idempotency_key, status
        ) VALUES (%s, %s, %s, %s, %s, 'CREATED')
        """,
        (automation_job_id, workspace_id, brand_id, job_id, job_key),
    )
    scheduled_for = conn.execute(
        "SELECT (now() - interval '5 minutes')::timestamptz"
    ).fetchone()[0].isoformat()
    conn.execute(
        """
        INSERT INTO public.scheduled_posts(
            id, workspace_id, brand_id, caption, scheduled_for, status
        ) VALUES (%s, %s, %s, %s, %s, 'queued')
        """,
        (source_id, workspace_id, brand_id, caption, scheduled_for),
    )
    request = {
        "schema_version": "kdo.director.scheduled-content-mission-request.v1",
        "request_id": request_id,
        "workspace_id": workspace_id,
        "brand_id": brand_id,
        "automation_job_id": automation_job_id,
        "job_id": job_id,
        "automation_job_idempotency_key": job_key,
        "idempotency_key": f"scheduled-content:{job_key}",
        "correlation_id": f"correlation-{suffix}",
        "trigger_source": "scheduled",
        "scheduled_slot": {
            "date": "2026-12-27",
            "hour": 16,
            "timezone": "Africa/Blantyre",
        },
        "platform": "facebook",
        "objective": "Fulfil the scheduled-post source row.",
        "expected_outcome": "A reviewed advisory proposal.",
        "governance": {
            "advisory_only": True,
            "mission_admission_required": True,
            "external_actions_authorized": False,
            "publishing_must_use_existing_action_kernel": True,
        },
        "source_record": {
            "type": "scheduled_post",
            "id": source_id,
            "caption": caption,
            "scheduled_for": scheduled_for,
        },
        "request_fingerprint": "d" * 64,
    }
    conn.execute(
        """
        INSERT INTO public.events(event_name, payload, created_at)
        VALUES ('director.scheduled_content_mission.requested', %s, now() - interval '1 minute')
        """,
        (Jsonb(request),),
    )
    return request, source_id


def _claim_scheduled_post(conn, request):
    row = conn.execute(
        """
        SELECT to_jsonb(claimed)
          FROM public.claim_scheduled_post_for_director(
              %s, %s, %s, %s, 300
          ) AS claimed
        """,
        (
            request["source_record"]["id"],
            "test-scheduler",
            request["workspace_id"],
            request["brand_id"],
        ),
    ).fetchone()
    return row[0] if row else None


def test_scheduled_post_claim_is_workspace_brand_scoped_and_service_role_only():
    with psycopg.connect(DSN) as conn:
        request, source_id = _seed_scheduled_post_request(conn)
        listed = conn.execute(
            """
            SELECT to_jsonb(candidate)
              FROM public.list_due_scheduled_posts_for_director(%s, %s, 5) AS candidate
            """,
            (request["workspace_id"], request["brand_id"]),
        ).fetchall()
        assert len(listed) == 1
        assert listed[0][0]["id"] == source_id

        claim = _claim_scheduled_post(conn, request)
        assert claim["id"] == source_id
        assert claim["status"] == "processing"
        assert claim["lease_token"]

        wrong_scope = conn.execute(
            """
            SELECT count(*) FROM public.claim_scheduled_post_for_director(
                %s, %s, %s, %s, 300
            )
            """,
            (source_id, "other-worker", "workspace-other", request["brand_id"]),
        ).fetchone()[0]
        assert wrong_scope == 0

        service_allowed = conn.execute(
            """
            SELECT has_function_privilege(
                'service_role',
                'public.claim_scheduled_post_for_director(text,text,text,text,integer)',
                'EXECUTE'
            )
            """
        ).fetchone()[0]
        anon_allowed = conn.execute(
            """
            SELECT has_function_privilege(
                'anon',
                'public.claim_scheduled_post_for_director(text,text,text,text,integer)',
                'EXECUTE'
            )
            """
        ).fetchone()[0]
    assert service_allowed is True
    assert anon_allowed is False

    with psycopg.connect(DSN) as conn:
        list_service_allowed = conn.execute(
            """
            SELECT has_function_privilege(
                'service_role',
                'public.list_due_scheduled_posts_for_director(text,text,integer)',
                'EXECUTE'
            )
            """
        ).fetchone()[0]
        list_anon_allowed = conn.execute(
            """
            SELECT has_function_privilege(
                'anon',
                'public.list_due_scheduled_posts_for_director(text,text,integer)',
                'EXECUTE'
            )
            """
        ).fetchone()[0]
    assert list_service_allowed is True
    assert list_anon_allowed is False


def test_scheduled_post_inbox_receipt_and_source_transition_are_atomic_and_replayable():
    with psycopg.connect(DSN) as conn:
        request, source_id = _seed_scheduled_post_request(conn)
        claim = _claim_scheduled_post(conn, request)
        receipt = conn.execute(
            """
            SELECT public.record_director_scheduled_post_mission_request(%s, %s)
            """,
            (Jsonb(request), claim["lease_token"]),
        ).fetchone()[0]
        assert receipt["received"] is True
        assert receipt["source_row_status"] == "director_pending"

        row = conn.execute(
            """
            SELECT status, director_request_id, director_automation_job_id, lease_token
              FROM public.scheduled_posts WHERE id=%s
            """,
            (source_id,),
        ).fetchone()
        assert row == ("director_pending", request["request_id"], request["automation_job_id"], None)

        replay = conn.execute(
            """
            SELECT public.record_director_scheduled_post_mission_request(%s, %s)
            """,
            (Jsonb(request), claim["lease_token"]),
        ).fetchone()[0]
        assert replay["received"] is True
        assert replay["source_row_status"] == "director_pending"


def test_scheduled_post_source_mismatch_rolls_back_inbox_receipt_and_row_transition():
    request, source_id = None, None
    with psycopg.connect(DSN, autocommit=True) as conn:
        request, source_id = _seed_scheduled_post_request(conn)
        claim = _claim_scheduled_post(conn, request)
        tampered = dict(request)
        tampered["source_record"] = dict(request["source_record"])
        tampered["source_record"]["caption"] = "Tampered caption"
        with pytest.raises(psycopg.Error):
            with conn.transaction():
                conn.execute(
                    """
                    SELECT public.record_director_scheduled_post_mission_request(%s, %s)
                    """,
                    (Jsonb(tampered), claim["lease_token"]),
                )
        inbox_count = conn.execute(
            """
            SELECT count(*) FROM public.director_scheduled_mission_requests
             WHERE workspace_id=%s AND request_id=%s
            """,
            (request["workspace_id"], request["request_id"]),
        ).fetchone()[0]
        row_status = conn.execute(
            "SELECT status FROM public.scheduled_posts WHERE id=%s",
            (source_id,),
        ).fetchone()[0]
    assert inbox_count == 0
    assert row_status == "processing"


def test_expired_scheduled_post_claim_recovery_is_workspace_brand_scoped():
    with psycopg.connect(DSN) as conn:
        request, source_id = _seed_scheduled_post_request(conn)
        other_request, other_source_id = _seed_scheduled_post_request(
            conn, workspace_id="workspace-b"
        )
        claim = _claim_scheduled_post(conn, request)
        other_claim = _claim_scheduled_post(conn, other_request)
        conn.execute(
            """
            UPDATE public.scheduled_posts
               SET lease_expires_at = now() - interval '1 second'
             WHERE id IN (%s, %s)
            """,
            (source_id, other_source_id),
        )
        recovered = conn.execute(
            """
            SELECT * FROM public.recover_scheduled_post_director_claims(
                %s, %s, 10
            )
            """,
            (request["workspace_id"], request["brand_id"]),
        ).fetchall()
        assert (source_id, "queued") in recovered
        source_status = conn.execute(
            "SELECT status FROM public.scheduled_posts WHERE id=%s",
            (source_id,),
        ).fetchone()[0]
        other_status = conn.execute(
            "SELECT status FROM public.scheduled_posts WHERE id=%s",
            (other_source_id,),
        ).fetchone()[0]
        new_claim = _claim_scheduled_post(conn, request)
        service_allowed = conn.execute(
            """
            SELECT has_function_privilege(
                'service_role',
                'public.recover_scheduled_post_director_claims(text,text,integer)',
                'EXECUTE'
            )
            """
        ).fetchone()[0]
        anon_allowed = conn.execute(
            """
            SELECT has_function_privilege(
                'anon',
                'public.recover_scheduled_post_director_claims(text,text,integer)',
                'EXECUTE'
            )
            """
        ).fetchone()[0]
    assert source_status == "queued"
    assert other_status == "processing"
    assert new_claim["id"] == source_id
    assert new_claim["lease_token"] != claim["lease_token"]
    assert other_claim["lease_token"] != new_claim["lease_token"]
    assert service_allowed is True
    assert anon_allowed is False



def test_concurrent_scheduled_post_claims_admit_exactly_one_worker():
    with psycopg.connect(DSN) as conn:
        request, source_id = _seed_scheduled_post_request(conn)

    barrier = threading.Barrier(2)

    def claim(worker_id):
        with psycopg.connect(DSN, autocommit=True) as conn:
            barrier.wait(timeout=5)
            row = conn.execute(
                """
                SELECT to_jsonb(claimed)
                  FROM public.claim_scheduled_post_for_director(
                      %s, %s, %s, %s, 300
                  ) AS claimed
                """,
                (
                    source_id,
                    worker_id,
                    request["workspace_id"],
                    request["brand_id"],
                ),
            ).fetchone()
            return row[0] if row else None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ["worker-a", "worker-b"]))

    assert sum(result is not None for result in results) == 1
    winner = next(result for result in results if result is not None)
    assert winner["status"] == "processing"
    assert winner["lease_token"]


def test_scheduled_post_source_conflicts_are_durably_quarantinable():
    reasons = (
        "scheduled_post_source_or_lease_invalid",
        "scheduled_post_source_identity_invalid",
        "scheduled_post_source_timestamp_invalid",
        "scheduled_post_request_identity_invalid",
        "scheduled_post_source_row_missing",
        "scheduled_post_source_identity_conflict",
        "scheduled_post_replay_identity_conflict",
        "scheduled_post_automation_job_not_reusable",
    )
    with psycopg.connect(DSN) as conn:
        request, source_id = _seed_scheduled_post_request(conn)
        _claim_scheduled_post(conn, request)
        for index, reason in enumerate(reasons):
            candidate = dict(request)
            candidate["request_id"] = f"{request['request_id']}-{index}"
            candidate["idempotency_key"] = f"{request['idempotency_key']}-{index}"
            candidate["request_fingerprint"] = f"{index + 1:064x}"
            receipt = conn.execute(
                """
                SELECT public.record_director_scheduled_mission_intake_hold(%s, %s)
                """,
                (Jsonb(candidate), reason),
            ).fetchone()[0]
            assert receipt["held"] is True
            assert receipt["reason_code"] == reason
        source_state = conn.execute(
            """
            SELECT status, lease_token, lease_expires_at
              FROM public.scheduled_posts WHERE id=%s
            """,
            (source_id,),
        ).fetchone()
        candidate_count = conn.execute(
            """
            SELECT count(*) FROM public.list_due_scheduled_posts_for_director(%s, %s, 5)
            """,
            (request["workspace_id"], request["brand_id"]),
        ).fetchone()[0]
    assert source_state == ("held_for_reconciliation", None, None)
    assert candidate_count == 0


def test_blank_caption_scheduled_post_is_neither_listed_nor_claimed():
    with psycopg.connect(DSN) as conn:
        request, source_id = _seed_scheduled_post_request(conn, caption="   ")
        listed = conn.execute(
            """
            SELECT count(*) FROM public.list_due_scheduled_posts_for_director(%s, %s, 5)
            """,
            (request["workspace_id"], request["brand_id"]),
        ).fetchone()[0]
        claim = _claim_scheduled_post(conn, request)
        status = conn.execute(
            "SELECT status FROM public.scheduled_posts WHERE id=%s",
            (source_id,),
        ).fetchone()[0]
    assert listed == 0
    assert claim is None
    assert status == "queued"


def test_expired_scheduled_post_with_linked_outbox_recovers_to_outbox_pending():
    with psycopg.connect(DSN) as conn:
        request, source_id = _seed_scheduled_post_request(conn)
        _claim_scheduled_post(conn, request)
        conn.execute(
            """
            UPDATE public.scheduled_posts
               SET outbox_id = 'outbox-linked',
                   lease_expires_at = now() - interval '1 second'
             WHERE id=%s
            """,
            (source_id,),
        )
        recovered = conn.execute(
            """
            SELECT * FROM public.recover_scheduled_post_director_claims(%s, %s, 10)
            """,
            (request["workspace_id"], request["brand_id"]),
        ).fetchall()
        status = conn.execute(
            "SELECT status FROM public.scheduled_posts WHERE id=%s",
            (source_id,),
        ).fetchone()[0]
    assert (source_id, "outbox_pending") in recovered
    assert status == "outbox_pending"


def test_due_candidate_rpc_recovers_expired_lease_in_same_scoped_call():
    with psycopg.connect(DSN) as conn:
        request, source_id = _seed_scheduled_post_request(conn)
        _claim_scheduled_post(conn, request)
        conn.execute(
            """
            UPDATE public.scheduled_posts
               SET lease_expires_at = now() - interval '1 second'
             WHERE id=%s
            """,
            (source_id,),
        )
        candidates = conn.execute(
            """
            SELECT to_jsonb(candidate)
              FROM public.list_due_scheduled_posts_for_director(%s, %s, 5) AS candidate
            """,
            (request["workspace_id"], request["brand_id"]),
        ).fetchall()
        status = conn.execute(
            "SELECT status FROM public.scheduled_posts WHERE id=%s",
            (source_id,),
        ).fetchone()[0]
    assert len(candidates) == 1
    assert candidates[0][0]["id"] == source_id
    assert status == "queued"


def test_rows_already_linked_to_an_outbox_cannot_be_claimed_or_listed():
    with psycopg.connect(DSN) as conn:
        request, source_id = _seed_scheduled_post_request(conn)
        conn.execute(
            "UPDATE public.scheduled_posts SET outbox_id=%s WHERE id=%s",
            ("outbox-owned-elsewhere", source_id),
        )
        candidates = conn.execute(
            """
            SELECT id
              FROM public.list_due_scheduled_posts_for_director(%s, %s, 5)
            """,
            (request["workspace_id"], request["brand_id"]),
        ).fetchall()
        claim = _claim_scheduled_post(conn, request)
        row = conn.execute(
            "SELECT status, outbox_id FROM public.scheduled_posts WHERE id=%s",
            (source_id,),
        ).fetchone()
    assert candidates == []
    assert claim is None
    assert row == ("queued", "outbox-owned-elsewhere")
