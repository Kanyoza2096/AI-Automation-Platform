"""Cross-workspace isolation for every SECURITY DEFINER OODA RPC.

Migration 240 exposed two id-only getters that could read a foreign
workspace's payload by id. Migration 241 replaces them with workspace-scoped
variants. These tests drive the real migrations and the real ``service_role``
login so the isolation is proven at the database boundary, not in Python.

Gated on ``DIRECTOR_OODA_TEST_DSN`` (the CI ``director-ooda-durable-postgres``
job sets it against a ``postgres:16`` service).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")


def _signal(workspace_id: str, mission_id: str, task_id: str, tag: str) -> dict:
    return {
        "schema_version": "kdo.director.ooda-learning-signal.v1",
        "signal_id": "signal:" + tag * 32,
        "cycle_id": "cycle-" + tag,
        "workspace_id": workspace_id,
        "mission_id": mission_id,
        "task_id": task_id,
        "capability": "research.analyze",
        "value": 1.0,
        "evidence_refs": ["evidence:verified-" + tag],
        "verification_id": "verification-" + tag,
        "verifier_id": "independent-reviewer",
        "producer_id": "writer-agent",
        "verification_record": {
            "schema_version": "kdo.verification-record.v1",
            "verification_id": "verification-" + tag,
            "workspace_id": workspace_id,
            "mission_id": mission_id,
            "task_id": task_id,
            "verifier_id": "independent-reviewer",
            "producer_id": "writer-agent",
            "method": "independent_review",
            "independent": True,
            "evidence_refs": ["evidence:verified-" + tag],
            "checked_evidence_hashes": ["sha256:" + tag * 64],
            "result": "PASS",
            "reason": "independent verification",
            "verified_at": "2026-12-21T10:00:00+00:00",
            "signature": "ed25519:" + tag * 64,
            "signer_key_id": "verifier-key-1",
        },
        "recorded_at": "2026-12-21T10:00:00+00:00",
        "execution_authority_granted": False,
    }


def _proposal(workspace_id: str, signal_id: str, tag: str) -> dict:
    return {
        "schema_version": "kdo.policy-proposal.v1",
        "proposal_id": "proposal:" + tag * 32,
        "workspace_id": workspace_id,
        "signal_id": signal_id,
        "change": "adjust a bounded advisory ranking weight",
        "status": "PROPOSED",
        "reviewed_by": None,
        "review_reason": None,
        "rollback_to": "policy:v1",
        "execution_authority_granted": False,
    }


def test_ooda_rpcs_are_workspace_scoped_across_tenants():
    dsn = os.getenv("DIRECTOR_OODA_TEST_DSN")
    if not dsn:
        pytest.skip("DIRECTOR_OODA_TEST_DSN is not configured")

    root = Path(__file__).resolve().parents[1]
    migration_240 = (root / "migrations" / "240_director_ooda_durable_learning.sql").read_text()
    migration_241 = (root / "migrations" / "241_director_ooda_rpc_workspace_scoping.sql").read_text()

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
        conn.execute(migration_240, prepare=False)
        conn.execute(migration_241, prepare=False)
        conn.execute(
            "INSERT INTO public.director_missions(mission_id, scope_type, workspace_id, task_ids) VALUES (%s, 'workspace', 'ws-a', %s::jsonb)",
            ("mission-a", json.dumps(["task-a"])),
        )
        conn.execute(
            "INSERT INTO public.director_missions(mission_id, scope_type, workspace_id, task_ids) VALUES (%s, 'workspace', 'ws-b', %s::jsonb)",
            ("mission-b", json.dumps(["task-b"])),
        )

        signal_a = _signal("ws-a", "mission-a", "task-a", "a")
        signal_b = _signal("ws-b", "mission-b", "task-b", "b")
        proposal_a = _proposal("ws-a", signal_a["signal_id"], "f")

        with conn.cursor() as cur:
            cur.execute("SET ROLE service_role")
            cur.execute(
                "SELECT public.record_director_ooda_learning_signal(%s::jsonb, %s)",
                (json.dumps(signal_a), "1" * 64),
            )
            cur.execute(
                "SELECT public.record_director_ooda_learning_signal(%s::jsonb, %s)",
                (json.dumps(signal_b), "2" * 64),
            )

            # Getter: same id is visible only inside its own workspace.
            cur.execute(
                "SELECT public.get_director_ooda_learning_signal(%s, %s)",
                ("ws-a", signal_a["signal_id"]),
            )
            assert cur.fetchone()[0]["workspace_id"] == "ws-a"
            cur.execute(
                "SELECT public.get_director_ooda_learning_signal(%s, %s)",
                ("ws-b", signal_a["signal_id"]),
            )
            assert cur.fetchone()[0] is None

            # List: a workspace never sees another workspace's signals.
            cur.execute(
                "SELECT public.list_director_ooda_learning_signals(%s, %s)",
                ("ws-b", 100),
            )
            rows = cur.fetchone()[0]
            assert [row["workspace_id"] for row in rows] == ["ws-b"]
            assert rows[0]["signal_id"] == signal_b["signal_id"]

            # Proposal cannot bind a foreign signal.
            cross = dict(proposal_a, workspace_id="ws-b")
            with pytest.raises(psycopg.Error, match="director_ooda_proposal_signal_scope_not_found"):
                cur.execute(
                    "SELECT public.record_director_ooda_policy_proposal(%s::jsonb, %s)",
                    (json.dumps(cross), "3" * 64),
                )

            cur.execute(
                "SELECT public.record_director_ooda_policy_proposal(%s::jsonb, %s)",
                (json.dumps(proposal_a), "4" * 64),
            )

            # Getter: a proposal is visible only inside its own workspace.
            cur.execute(
                "SELECT public.get_director_ooda_policy_proposal(%s, %s)",
                ("ws-a", proposal_a["proposal_id"]),
            )
            assert cur.fetchone()[0]["workspace_id"] == "ws-a"
            cur.execute(
                "SELECT public.get_director_ooda_policy_proposal(%s, %s)",
                ("ws-b", proposal_a["proposal_id"]),
            )
            assert cur.fetchone()[0] is None

            # Transition cannot cross tenants.
            with pytest.raises(psycopg.Error, match="director_ooda_proposal_not_found"):
                cur.execute(
                    "SELECT public.transition_director_ooda_policy_proposal(%s,%s,%s,%s,%s,%s,%s)",
                    ("ws-b", proposal_a["proposal_id"], "event:" + "5" * 48, "PROPOSED", "APPROVED", "attacker", "cross-tenant"),
                )

            # Record cannot smuggle a signal into another workspace's mission.
            smuggled = _signal("ws-b", "mission-a", "task-a", "c")
            with pytest.raises(psycopg.Error, match="director_ooda_mission_scope_not_found"):
                cur.execute(
                    "SELECT public.record_director_ooda_learning_signal(%s::jsonb, %s)",
                    (json.dumps(smuggled), "6" * 64),
                )

            # The insecure id-only overloads must be gone.
            with pytest.raises(psycopg.Error) as signal_overload:
                cur.execute(
                    "SELECT public.get_director_ooda_learning_signal(%s)",
                    (signal_a["signal_id"],),
                )
            assert getattr(signal_overload.value, "sqlstate", None) == "42883"
            with pytest.raises(psycopg.Error) as proposal_overload:
                cur.execute(
                    "SELECT public.get_director_ooda_policy_proposal(%s)",
                    (proposal_a["proposal_id"],),
                )
            assert getattr(proposal_overload.value, "sqlstate", None) == "42883"

            cur.execute("RESET ROLE")

        # No direct table reads remain for service_role.
        with pytest.raises(psycopg.Error):
            conn.execute("SET ROLE service_role")
            conn.execute("SELECT * FROM public.director_ooda_learning_signals")
