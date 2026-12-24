from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")


def test_ooda_migration_rpc_scope_replay_and_proposal_state_are_durable():
    dsn = os.getenv("DIRECTOR_OODA_TEST_DSN")
    if not dsn:
        pytest.skip("DIRECTOR_OODA_TEST_DSN is not configured")

    root = Path(__file__).resolve().parents[1]
    migration = (root / "migrations" / "240_director_ooda_durable_learning.sql").read_text()

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("""
            DO $$
            BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN CREATE ROLE service_role NOLOGIN; END IF;
            END $$;
        """)
        conn.execute("DROP TABLE IF EXISTS public.director_ooda_policy_proposal_events CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.director_ooda_policy_proposals CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.director_ooda_learning_signals CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.director_missions CASCADE")
        conn.execute("""
            CREATE TABLE public.director_missions (
                mission_id TEXT PRIMARY KEY,
                scope_type TEXT NOT NULL,
                workspace_id TEXT,
                task_ids JSONB NOT NULL
            )
        """)
        conn.execute(migration, prepare=False)
        conn.execute(
            "INSERT INTO public.director_missions(mission_id, scope_type, workspace_id, task_ids) VALUES (%s, 'workspace', 'ws-a', %s::jsonb)",
            ("mission-a", json.dumps(["task-a"])),
        )

        signal = {
            "schema_version": "kdo.director.ooda-learning-signal.v1",
            "signal_id": "signal:" + "a" * 32,
            "cycle_id": "cycle-a",
            "workspace_id": "ws-a",
            "mission_id": "mission-a",
            "task_id": "task-a",
            "capability": "research.analyze",
            "value": 1.0,
            "evidence_refs": ["evidence:verified-1"],
            "verification_id": "verification-a",
            "verifier_id": "independent-reviewer",
            "producer_id": "writer-agent",
            "verification_record": {
                "schema_version": "kdo.verification-record.v1",
                "verification_id": "verification-a",
                "workspace_id": "ws-a",
                "mission_id": "mission-a",
                "task_id": "task-a",
                "verifier_id": "independent-reviewer",
                "producer_id": "writer-agent",
                "method": "independent_review",
                "independent": True,
                "evidence_refs": ["evidence:verified-1"],
                "checked_evidence_hashes": ["sha256:" + "a" * 64],
                "result": "PASS",
                "reason": "independent verification",
                "verified_at": "2026-12-21T10:00:00+00:00",
                "signature": "ed25519:" + "a" * 64,
                "signer_key_id": "verifier-key-1",
            },
            "recorded_at": "2026-12-21T10:00:00+00:00",
            "execution_authority_granted": False,
        }
        fingerprint = "b" * 64
        with conn.cursor() as cur:
            cur.execute("SET ROLE service_role")
            cur.execute(
                "SELECT public.record_director_ooda_learning_signal(%s::jsonb, %s)",
                (json.dumps(signal), fingerprint),
            )
            first = cur.fetchone()[0]
            cur.execute(
                "SELECT public.record_director_ooda_learning_signal(%s::jsonb, %s)",
                (json.dumps(signal), fingerprint),
            )
            replay = cur.fetchone()[0]
            assert first == replay

            cur.execute(
                "SELECT public.list_director_ooda_learning_signals(%s, %s)",
                ("ws-a", 100),
            )
            rows = cur.fetchone()[0]
            assert len(rows) == 1
            assert rows[0]["signal_id"] == signal["signal_id"]

            conflicting = dict(signal, value=0.5)
            with pytest.raises(psycopg.Error, match="director_ooda_signal_replay_conflict"):
                cur.execute(
                    "SELECT public.record_director_ooda_learning_signal(%s::jsonb, %s)",
                    (json.dumps(conflicting), "c" * 64),
                )

            cross_workspace = dict(
                signal,
                signal_id="signal:" + "d" * 32,
                cycle_id="cycle-b",
                workspace_id="ws-b",
                verification_record=dict(
                    signal["verification_record"], workspace_id="ws-b"
                ),
            )
            with pytest.raises(psycopg.Error, match="director_ooda_mission_scope_not_found"):
                cur.execute(
                    "SELECT public.record_director_ooda_learning_signal(%s::jsonb, %s)",
                    (json.dumps(cross_workspace), "e" * 64),
                )

            proposal = {
                "schema_version": "kdo.policy-proposal.v1",
                "proposal_id": "proposal:" + "f" * 32,
                "workspace_id": "ws-a",
                "signal_id": signal["signal_id"],
                "change": "adjust a bounded advisory ranking weight",
                "status": "PROPOSED",
                "reviewed_by": None,
                "review_reason": None,
                "rollback_to": "policy:v1",
                "execution_authority_granted": False,
            }
            cur.execute(
                "SELECT public.record_director_ooda_policy_proposal(%s::jsonb, %s)",
                (json.dumps(proposal), "1" * 64),
            )
            created = cur.fetchone()[0]
            assert created["status"] == "PROPOSED"

            event_id = "event:" + "2" * 48
            params = ("ws-a", proposal["proposal_id"], event_id, "PROPOSED", "APPROVED", "workspace-owner", "reviewed")
            cur.execute(
                "SELECT public.transition_director_ooda_policy_proposal(%s,%s,%s,%s,%s,%s,%s)",
                params,
            )
            approved = cur.fetchone()[0]
            assert approved["status"] == "APPROVED"
            cur.execute(
                "SELECT public.transition_director_ooda_policy_proposal(%s,%s,%s,%s,%s,%s,%s)",
                params,
            )
            assert cur.fetchone()[0] == approved

            with pytest.raises(psycopg.Error, match="director_ooda_proposal_transition_not_allowed"):
                cur.execute(
                    "SELECT public.transition_director_ooda_policy_proposal(%s,%s,%s,%s,%s,%s,%s)",
                    ("ws-a", proposal["proposal_id"], "event:" + "3" * 48, "APPROVED", "ROLLED_BACK", "workspace-owner", "invalid skip"),
                )

            cur.execute("RESET ROLE")

        with pytest.raises(psycopg.Error):
            conn.execute("SET ROLE service_role")
            conn.execute("SELECT * FROM public.director_ooda_learning_signals")
