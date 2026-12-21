"""Real-Postgres path tests for verified engine/capability outcome attribution.

These tests exercise the actual migration, the append-only ledger, its RLS
policy and the canonical mission-state reader against a real PostgreSQL server.
They are gated behind an explicitly disposable database so they never touch a
shared or production database.
"""
import asyncio
import hashlib
import json
import os
import pathlib

import psycopg
from psycopg.conninfo import conninfo_to_dict
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.director.evidence_verification import (
    VerificationAuthority,
    build_verification_record,
    sign_verification_record,
)
from services.verification.canonical_task_source import PostgresMissionTaskReader
from services.verification.engine_outcome_attribution import (
    DirectorCanonicalEngineBindingSource,
    EngineOutcomeAttribution,
    EngineOutcomeAttributionConflict,
    EngineOutcomeAttributionError,
    PostgresEngineOutcomeAttributionStore,
    build_engine_outcome_attribution,
)

DSN = os.environ.get("DIRECTOR_ENGINE_OUTCOME_TEST_DSN", "")
if os.environ.get("DIRECTOR_ENGINE_OUTCOME_ALLOW_SCHEMA_RESET") != "1":
    pytest.skip("Disposable schema reset not explicitly enabled", allow_module_level=True)
if not DSN:
    pytest.skip("DIRECTOR_ENGINE_OUTCOME_TEST_DSN not set", allow_module_level=True)
_params = conninfo_to_dict(DSN)
if _params.get("dbname") != "engine-outcome-tests" or _params.get(
    "host"
) not in ("localhost", "127.0.0.1", "::1"):
    pytest.skip(
        "Refusing schema reset outside the local engine-outcome-tests database",
        allow_module_level=True,
    )

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations/241_verified_engine_outcomes.sql"

WS = "ws-outcome-a"
OTHER_WS = "ws-outcome-b"
VERIFIER_LOGIN = "verifier_outcome_a"
VERIFIER_PASSWORD = "verifier-outcome-pass"
VERIFIER_ID = "kdo-native-verifier"
PRODUCER_ID = "content-drafter"
CAPABILITY = "content.draft"


def _verifier_connect():
    params = conninfo_to_dict(DSN)
    params["user"] = VERIFIER_LOGIN
    params["password"] = VERIFIER_PASSWORD
    return psycopg.connect(**params)


def _signed_record(verification_id, producer_id=PRODUCER_ID, reason="ok"):
    private_key = Ed25519PrivateKey.generate()
    authority = VerificationAuthority(
        trusted_verifiers={VERIFIER_ID: private_key.public_key()}
    )
    record = build_verification_record(
        verification_id=verification_id,
        workspace_id=WS,
        mission_id="mission-1",
        task_id="task-1",
        verifier_id=VERIFIER_ID,
        producer_id=producer_id,
        method="independent_test",
        independent=True,
        evidence_refs=("evidence-1",),
        checked_evidence_hashes=(
            "sha256:" + hashlib.sha256(b"evidence-1").hexdigest(),
        ),
        result="PASS",
        reason=reason,
    )
    return sign_verification_record(record, private_key, signer_key_id=VERIFIER_ID), authority


@pytest.fixture(scope="session", autouse=True)
def schema():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        conn.execute("""
            DO $$ BEGIN
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='anon') THEN CREATE ROLE anon; END IF;
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='authenticated') THEN CREATE ROLE authenticated; END IF;
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='service_role') THEN CREATE ROLE service_role; END IF;
            END $$;
        """)
        conn.execute(MIGRATION.read_text(encoding="utf-8"))
        conn.execute(
            "REVOKE ALL ON TABLE public.kdo_verified_engine_outcomes FROM PUBLIC;"
        )
        conn.execute(f"""
            DO $$ BEGIN
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='{VERIFIER_LOGIN}') THEN
                CREATE ROLE {VERIFIER_LOGIN} LOGIN PASSWORD '{VERIFIER_PASSWORD}'
                  INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
              END IF;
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
        conn.execute("""
            CREATE TABLE public.director_tasks (
                id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                scope_type TEXT NOT NULL,
                status TEXT NOT NULL,
                payload JSONB NOT NULL DEFAULT '{}'::jsonb
            );
            CREATE TABLE public.director_missions (
                mission_id TEXT PRIMARY KEY,
                scope_type TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                status TEXT NOT NULL,
                task_ids JSONB NOT NULL,
                state_snapshot JSONB NOT NULL
            );
        """)
        conn.execute(
            "INSERT INTO public.director_tasks (id, workspace_id, scope_type, status, payload)"
            " VALUES (%s, %s, 'workspace', 'completed', %s::jsonb)",
            (
                "task-1",
                WS,
                json.dumps(
                    {
                        "id": "task-1",
                        "mission_id": "mission-1",
                        "workspace_id": WS,
                        "status": "completed",
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO public.director_missions"
            " (mission_id, scope_type, workspace_id, status, task_ids, state_snapshot)"
            " VALUES (%s, 'workspace', %s, 'running', %s::jsonb, %s::jsonb)",
            (
                "mission-1",
                WS,
                json.dumps(["task-1"]),
                json.dumps(
                    {
                        "task_status": {"task-1": "completed"},
                        "task_results": {
                            "task-1": {
                                "engine_id": PRODUCER_ID,
                                "capability": CAPABILITY,
                            }
                        },
                        "task_assignments": {
                            "task-1": {
                                "engine_id": PRODUCER_ID,
                                "capability": CAPABILITY,
                            }
                        },
                    }
                ),
            ),
        )
        conn.execute(
            "GRANT SELECT ON TABLE public.director_tasks, public.director_missions"
            " TO kdo_verification_writer"
        )
    yield


def _store():
    return PostgresEngineOutcomeAttributionStore(connection_factory=_verifier_connect)


def _attribution(verification_id, *, evidence_hash=None):
    record, _ = _signed_record(verification_id)
    return EngineOutcomeAttribution(
        workspace_id=WS,
        mission_id="mission-1",
        task_id="task-1",
        verification_id=verification_id,
        engine_id=PRODUCER_ID,
        capability=CAPABILITY,
        producer_id=PRODUCER_ID,
        verifier_id=VERIFIER_ID,
        signer_key_id=VERIFIER_ID,
        result="PASS",
        evidence_hash=evidence_hash or hashlib.sha256(record.signature.encode()).hexdigest(),
        verified_at=record.verified_at,
    )


def test_store_persists_append_only_row_and_reads_it_back():
    store = _store()
    attribution = _attribution("verify-persist")

    store.persist(attribution)
    loaded = store.get(
        workspace_id=WS,
        mission_id="mission-1",
        task_id="task-1",
        verification_id="verify-persist",
    )

    assert loaded is not None
    assert loaded.engine_id == PRODUCER_ID
    assert loaded.capability == CAPABILITY
    assert loaded.grants_publish_authority is False
    with psycopg.connect(DSN) as conn:
        row = conn.execute(
            "SELECT retention_class, record_json->>'authority'"
            " FROM public.kdo_verified_engine_outcomes WHERE verification_id='verify-persist'"
        ).fetchone()
    assert row == ("durable", "advisory_only")


def test_store_replay_is_idempotent_and_changed_content_conflicts():
    store = _store()
    attribution = _attribution("verify-replay")
    store.persist(attribution)
    store.persist(attribution)  # identical replay is a no-op

    with pytest.raises(EngineOutcomeAttributionConflict):
        store.persist(_attribution("verify-replay", evidence_hash="b" * 64))

    with psycopg.connect(DSN) as conn:
        count = conn.execute(
            "SELECT count(*) FROM public.kdo_verified_engine_outcomes"
            " WHERE verification_id='verify-replay'"
        ).fetchone()[0]
    assert count == 1


def test_cross_workspace_insert_is_blocked_by_rls():
    record_json = {
        "schema_version": "kdo.verified-engine-outcome.v1",
        "verification_id": "verify-rls",
        "workspace_id": OTHER_WS,
        "mission_id": "mission-1",
        "task_id": "task-1",
        "engine_id": PRODUCER_ID,
        "capability": CAPABILITY,
        "producer_id": PRODUCER_ID,
        "verifier_id": VERIFIER_ID,
        "signer_key_id": VERIFIER_ID,
        "result": "PASS",
        "evidence_hash": "a" * 64,
        "verified_at": "2026-01-01T00:00:00+00:00",
        "binding_source": "director_mission_state.task_results",
        "grants_execution_authority": False,
        "grants_publish_authority": False,
        "authority": "advisory_only",
    }
    with _verifier_connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT set_config('app.workspace_id', %s, true)", (WS,))
            with pytest.raises(psycopg.Error) as excinfo:
                cursor.execute(
                    "INSERT INTO public.kdo_verified_engine_outcomes"
                    " (verification_id, workspace_id, mission_id, task_id, engine_id,"
                    "  capability, producer_id, verifier_id, signer_key_id, result,"
                    "  evidence_hash, binding_source, record_hash, record_json, verified_at)"
                    " VALUES ('verify-rls', %s, 'mission-1', 'task-1', %s, %s, %s, %s, %s,"
                    " 'PASS', %s, 'director_mission_state.task_results', %s, %s::jsonb, now())",
                    (
                        OTHER_WS,
                        PRODUCER_ID,
                        CAPABILITY,
                        PRODUCER_ID,
                        VERIFIER_ID,
                        VERIFIER_ID,
                        "a" * 64,
                        "a" * 64,
                        json.dumps(record_json),
                    ),
                )
            assert excinfo.value.sqlstate == "42501"


def test_update_and_delete_are_blocked_even_for_owner():
    # Ensure the table is non-empty so the row-level trigger has work to do.
    _store().persist(_attribution("verify-append-only"))
    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="append-only"):
            conn.execute(
                "UPDATE public.kdo_verified_engine_outcomes SET capability='x'"
            )
    with psycopg.connect(DSN) as conn:
        with pytest.raises(psycopg.Error, match="append-only"):
            conn.execute("DELETE FROM public.kdo_verified_engine_outcomes")


def test_canonical_reader_returns_engine_and_capability():
    source = DirectorCanonicalEngineBindingSource(
        reader=PostgresMissionTaskReader(connection_factory=_verifier_connect)
    )
    binding = asyncio.run(
        source.load_binding(workspace_id=WS, mission_id="mission-1", task_id="task-1")
    )
    assert binding.engine_id == PRODUCER_ID
    assert binding.capability == CAPABILITY


def test_canonical_reader_is_workspace_bound():
    source = DirectorCanonicalEngineBindingSource(
        reader=PostgresMissionTaskReader(connection_factory=_verifier_connect)
    )
    with pytest.raises(EngineOutcomeAttributionError):
        asyncio.run(
            source.load_binding(
                workspace_id=OTHER_WS, mission_id="mission-1", task_id="task-1"
            )
        )


def test_end_to_end_attribution_from_real_record_and_reader():
    source = DirectorCanonicalEngineBindingSource(
        reader=PostgresMissionTaskReader(connection_factory=_verifier_connect)
    )
    binding = asyncio.run(
        source.load_binding(workspace_id=WS, mission_id="mission-1", task_id="task-1")
    )
    record, authority = _signed_record("verify-e2e")
    attribution = build_engine_outcome_attribution(record, binding, authority=authority)
    _store().persist(attribution)
    assert attribution.engine_id == binding.engine_id
    assert attribution.capability == binding.capability


def test_attribution_rejects_producer_mismatch_with_real_binding():
    source = DirectorCanonicalEngineBindingSource(
        reader=PostgresMissionTaskReader(connection_factory=_verifier_connect)
    )
    binding = asyncio.run(
        source.load_binding(workspace_id=WS, mission_id="mission-1", task_id="task-1")
    )
    record, authority = _signed_record("verify-mismatch", producer_id="some-other-engine")
    with pytest.raises(EngineOutcomeAttributionError, match="producer_does_not_match"):
        build_engine_outcome_attribution(record, binding, authority=authority)
