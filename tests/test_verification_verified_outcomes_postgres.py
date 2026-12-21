"""Real-Postgres path tests for the signed verified-outcome projection.

These tests apply the *real* native verification-ledger migration and the real
verified-outcome projection migration to a disposable database, then drive the
real store / reader / attribution resolver under the workspace-bound verifier
login. They complement ``test_director_verified_outcomes_migration.py`` (which
is a text contract) by proving the runtime behaviour: FK binding to a persisted
signed record, forced workspace RLS, append-only immutability, idempotent
replay, changed-content conflict, signature verification and tenant isolation.

Gated behind an explicitly disposable database so it never touches a shared or
production database.
"""
import hashlib
import json
import os
import pathlib

import psycopg
from psycopg.conninfo import conninfo_to_dict
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.director.evidence_verification import (
    build_verification_record,
    sign_verification_record,
    verification_binding_hash,
)
from services.verification.postgres_store import PostgresVerificationRecordStore
from services.verification.verified_outcomes import (
    REASON_PRODUCER_MISMATCH,
    AttributionResolution,
    PostgresAttributionResolver,
    PostgresVerifiedOutcomeReader,
    PostgresVerifiedOutcomeStore,
    VerifiedOutcomeConflict,
    VerifiedOutcomeStoreUnavailable,
    project_verified_outcome,
    verify_verified_outcome_signature,
)

DSN = os.environ.get("DIRECTOR_VERIFIED_OUTCOME_TEST_DSN", "")
if os.environ.get("DIRECTOR_VERIFIED_OUTCOME_ALLOW_SCHEMA_RESET") != "1":
    pytest.skip("Disposable schema reset not explicitly enabled", allow_module_level=True)
if not DSN:
    pytest.skip("DIRECTOR_VERIFIED_OUTCOME_TEST_DSN not set", allow_module_level=True)
_params = conninfo_to_dict(DSN)
if _params.get("dbname") != "verified-outcome-tests" or _params.get(
    "host"
) not in ("localhost", "127.0.0.1", "::1"):
    pytest.skip(
        "Refusing schema reset outside the local verified-outcome-tests database",
        allow_module_level=True,
    )

ROOT = pathlib.Path(__file__).resolve().parents[1]
NATIVE_MIGRATION = ROOT / "migrations/20261216103000_native_kdo_verification_records.sql"
OUTCOME_MIGRATION = ROOT / "migrations/20261221120000_kdo_verified_outcomes.sql"

WS = "ws-vo-a"
OTHER_WS = "ws-vo-b"
VERIFIER = "kdo-native-verifier"
PRODUCER = "content-drafter"
CAPABILITY = "content.draft"
VERIFIER_LOGIN = "verifier_vo_a"
VERIFIER_PASSWORD = "verifier-vo-pass"


def _verifier_connect():
    params = conninfo_to_dict(DSN)
    params["user"] = VERIFIER_LOGIN
    params["password"] = VERIFIER_PASSWORD
    return psycopg.connect(**params)


def _signed_record(verification_id, *, workspace_id=WS, mission_id="mission-1", producer=PRODUCER):
    private_key = Ed25519PrivateKey.generate()
    record = build_verification_record(
        verification_id=verification_id,
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id="task-1",
        verifier_id=VERIFIER,
        producer_id=producer,
        method="independent_test",
        independent=True,
        evidence_refs=("evidence-1",),
        checked_evidence_hashes=(
            "sha256:" + hashlib.sha256(b"evidence-1").hexdigest(),
        ),
        result="PASS",
        reason="Evidence satisfies the acceptance criteria.",
    )
    return sign_verification_record(record, private_key, signer_key_id=VERIFIER), private_key


def _insert_record_superuser(record):
    """Insert a parent record as the admin role (setup only; bypasses RLS)."""
    record_hash = verification_binding_hash(record)
    with psycopg.connect(DSN) as conn:
        conn.execute(
            """INSERT INTO public.kdo_verification_records
                   (verification_id, workspace_id, mission_id, task_id,
                    verifier_id, producer_id, signer_key_id, result,
                    record_hash, record_json, verified_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)""",
            (
                record.verification_id,
                record.workspace_id,
                record.mission_id,
                record.task_id,
                record.verifier_id,
                record.producer_id,
                record.signer_key_id,
                record.result,
                record_hash,
                json.dumps(record.to_dict(), sort_keys=True, separators=(",", ":")),
                record.verified_at,
            ),
        )


def _insert_mission_superuser(mission_id, *, workspace_id=WS, snapshot):
    with psycopg.connect(DSN) as conn:
        conn.execute(
            "INSERT INTO public.director_missions"
            " (mission_id, scope_type, workspace_id, status, task_ids, state_snapshot)"
            " VALUES (%s, 'workspace', %s, 'running', %s::jsonb, %s::jsonb)",
            (mission_id, workspace_id, json.dumps(["task-1"]), json.dumps(snapshot)),
        )


@pytest.fixture(scope="session", autouse=True)
def schema():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        conn.execute("""
            DO $$ BEGIN
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='anon') THEN CREATE ROLE anon; END IF;
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='authenticated') THEN CREATE ROLE authenticated; END IF;
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='service_role') THEN
                CREATE ROLE service_role BYPASSRLS;
              ELSE
                ALTER ROLE service_role BYPASSRLS;
              END IF;
            END $$;
        """)
        # Minimal prerequisites the native verification-ledger migration grants on.
        conn.execute("""
            CREATE TABLE public.director_tasks (
                id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                scope_type TEXT NOT NULL DEFAULT 'workspace',
                status TEXT NOT NULL DEFAULT 'completed',
                payload JSONB NOT NULL DEFAULT '{}'::jsonb
            );
            CREATE TABLE public.director_missions (
                mission_id TEXT PRIMARY KEY,
                scope_type TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                status TEXT NOT NULL,
                task_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                state_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb
            );
            CREATE TABLE public.director_mission_events (
                event_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                mission_id TEXT
            );
            CREATE TABLE public.kdo_system_testing_evidence (
                evidence_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL
            );
        """)
        conn.execute(NATIVE_MIGRATION.read_text(encoding="utf-8"))
        conn.execute(OUTCOME_MIGRATION.read_text(encoding="utf-8"))
        conn.execute(f"""
            DO $$ BEGIN
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='{VERIFIER_LOGIN}') THEN
                CREATE ROLE {VERIFIER_LOGIN} LOGIN;
              END IF;
              ALTER ROLE {VERIFIER_LOGIN} LOGIN INHERIT NOSUPERUSER NOCREATEDB
                NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '{VERIFIER_PASSWORD}';
            END $$;
        """)
        conn.execute(f"GRANT kdo_verification_writer TO {VERIFIER_LOGIN}")
        conn.execute(
            "INSERT INTO public.kdo_verification_workspace_bindings"
            " (database_role_name, workspace_id, enabled) VALUES (%s, %s, TRUE)"
            " ON CONFLICT (database_role_name) DO UPDATE"
            " SET workspace_id=EXCLUDED.workspace_id, enabled=TRUE",
            (VERIFIER_LOGIN, WS),
        )
        _insert_mission_superuser(
            "mission-1",
            snapshot={
                "task_status": {"task-1": "completed"},
                "task_results": {
                    "task-1": {"engine_id": PRODUCER, "capability": CAPABILITY}
                },
                "task_assignments": {
                    "task-1": {"engine_id": PRODUCER, "capability": CAPABILITY}
                },
            },
        )
    yield


def test_end_to_end_projection_from_real_record_and_resolver():
    record, key = _signed_record("verify-e2e")
    PostgresVerificationRecordStore(connection_factory=_verifier_connect).persist(record)

    resolution = PostgresAttributionResolver(
        connection_factory=_verifier_connect
    ).resolve(record)
    assert resolution.resolved is True
    assert resolution.engine_id == PRODUCER
    assert resolution.capability == CAPABILITY

    outcome = project_verified_outcome(
        record=record, resolution=resolution, private_key=key
    )
    assert outcome is not None
    # A projection conveys no execution or publish authority.
    assert "grants_publish_authority" not in outcome.to_dict()
    assert "execution_authority_granted" not in outcome.to_dict()

    PostgresVerifiedOutcomeStore(connection_factory=_verifier_connect).persist(outcome)

    rows = PostgresVerifiedOutcomeReader(connection_factory=_verifier_connect).outcomes_for(
        workspace_id=WS, engine_id=PRODUCER, capability=CAPABILITY
    )
    assert any(row.verification_id == "verify-e2e" for row in rows)
    assert verify_verified_outcome_signature(outcome, {VERIFIER: key.public_key()}) is True


def test_projection_requires_a_persisted_signed_record():
    """A row cannot exist without the signed record it is derived from."""
    record, key = _signed_record("verify-no-parent-record")
    outcome = project_verified_outcome(
        record=record,
        resolution=AttributionResolution.ok(engine_id=PRODUCER, capability=CAPABILITY),
        private_key=key,
    )
    assert outcome is not None
    store = PostgresVerifiedOutcomeStore(connection_factory=_verifier_connect)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        store.persist(outcome)
    with psycopg.connect(DSN) as conn:
        count = conn.execute(
            "SELECT count(*) FROM public.kdo_verified_outcomes"
            " WHERE verification_id='verify-no-parent-record'"
        ).fetchone()[0]
    assert count == 0


def test_resolver_refuses_producer_mismatch_against_real_state():
    record, _ = _signed_record("verify-producer-mismatch", producer="some-other-engine")
    resolution = PostgresAttributionResolver(connection_factory=_verifier_connect).resolve(record)
    assert resolution.resolved is False
    assert resolution.reason == REASON_PRODUCER_MISMATCH


def test_replay_is_idempotent_and_changed_content_conflicts():
    store = PostgresVerifiedOutcomeStore(connection_factory=_verifier_connect)
    record, key = _signed_record("verify-replay")
    PostgresVerificationRecordStore(connection_factory=_verifier_connect).persist(record)
    resolution = AttributionResolution.ok(engine_id=PRODUCER, capability=CAPABILITY)
    outcome = project_verified_outcome(record=record, resolution=resolution, private_key=key)
    assert outcome is not None
    store.persist(outcome)
    store.persist(outcome)  # identical replay is a no-op

    changed = project_verified_outcome(
        record=record,
        resolution=AttributionResolution.ok(engine_id=PRODUCER, capability="content.edit"),
        private_key=key,
    )
    assert changed is not None
    with pytest.raises(VerifiedOutcomeConflict):
        store.persist(changed)

    with psycopg.connect(DSN) as conn:
        count = conn.execute(
            "SELECT count(*) FROM public.kdo_verified_outcomes WHERE verification_id='verify-replay'"
        ).fetchone()[0]
    assert count == 1


def test_cross_workspace_insert_is_blocked_by_rls():
    record, key = _signed_record("verify-rls", workspace_id=OTHER_WS)
    _insert_record_superuser(record)
    outcome = project_verified_outcome(
        record=record,
        resolution=AttributionResolution.ok(engine_id=PRODUCER, capability=CAPABILITY),
        private_key=key,
    )
    assert outcome is not None
    payload = outcome.to_dict()
    with _verifier_connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT set_config('app.workspace_id', %s, true)", (WS,))
            with pytest.raises(psycopg.Error) as excinfo:
                cursor.execute(
                    """INSERT INTO public.kdo_verified_outcomes
                           (verification_id, workspace_id, mission_id, task_id,
                            engine_id, capability, producer_id, verifier_id, result,
                            record_hash, verified_at, outcome_hash, outcome_json)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)""",
                    (
                        payload["verification_id"], payload["workspace_id"],
                        payload["mission_id"], payload["task_id"], payload["engine_id"],
                        payload["capability"], payload["producer_id"], payload["verifier_id"],
                        payload["result"], payload["record_hash"], payload["verified_at"],
                        outcome.outcome_hash(), json.dumps(payload, sort_keys=True, separators=(",", ":")),
                    ),
                )
            assert excinfo.value.sqlstate == "42501"


def test_update_and_delete_are_blocked_even_for_owner():
    store = PostgresVerifiedOutcomeStore(connection_factory=_verifier_connect)
    record, key = _signed_record("verify-append-only")
    PostgresVerificationRecordStore(connection_factory=_verifier_connect).persist(record)
    outcome = project_verified_outcome(
        record=record,
        resolution=AttributionResolution.ok(engine_id=PRODUCER, capability=CAPABILITY),
        private_key=key,
    )
    assert outcome is not None
    store.persist(outcome)

    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="kdo_verified_outcomes_are_append_only"):
            conn.execute("UPDATE public.kdo_verified_outcomes SET capability='x'")
    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="kdo_verified_outcomes_are_append_only"):
            conn.execute("DELETE FROM public.kdo_verified_outcomes")


def test_reader_is_workspace_bound():
    reader = PostgresVerifiedOutcomeReader(connection_factory=_verifier_connect)
    with pytest.raises(VerifiedOutcomeStoreUnavailable):
        reader.outcomes_for(workspace_id=OTHER_WS, engine_id=PRODUCER, capability=CAPABILITY)


def test_resolver_refuses_cross_workspace():
    record, _ = _signed_record("verify-xws", workspace_id=OTHER_WS)
    resolution = PostgresAttributionResolver(connection_factory=_verifier_connect).resolve(record)
    assert resolution.resolved is False


def test_resolver_refuses_ambiguous_multi_agent_task():
    _insert_mission_superuser(
        "mission-ambiguous",
        snapshot={
            "task_results": {
                "task-1": {
                    "engine_id": PRODUCER,
                    "capability": CAPABILITY,
                    "agent_contributions": [
                        {"engine_id": "another-engine", "capability": CAPABILITY}
                    ],
                }
            }
        },
    )
    record, _ = _signed_record("verify-ambiguous", mission_id="mission-ambiguous")
    resolution = PostgresAttributionResolver(connection_factory=_verifier_connect).resolve(record)
    assert resolution.resolved is False


def test_service_role_and_anon_have_no_ledger_access():
    with psycopg.connect(DSN) as conn:
        for role in ("service_role", "anon", "authenticated"):
            assert conn.execute(
                "SELECT has_table_privilege(%s, 'public.kdo_verified_outcomes', 'SELECT')",
                (role,),
            ).fetchone()[0] is False
            assert conn.execute(
                "SELECT has_table_privilege(%s, 'public.kdo_verification_records', 'SELECT')",
                (role,),
            ).fetchone()[0] is False


def test_no_second_outcome_table_was_introduced():
    with psycopg.connect(DSN) as conn:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
            ).fetchall()
        }
    assert "kdo_verified_outcomes" in names
    assert "kdo_verified_engine_outcomes" not in names
