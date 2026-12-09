"""Disposable-PostgreSQL contract for atomic, intent-bound DecisionGate consumption."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
FUNCTION = "public.consume_decision_for_action(text,text,text,text,text)"


def _digest(parameters: dict) -> str:
    canonical = json.dumps(parameters, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_decision_consumption_is_atomic_scoped_and_replay_safe():
    dsn = (os.getenv("KDO_ENGINEERING_TEST_POSTGRES_DSN") or "").strip()
    if not dsn:
        pytest.skip("KDO_ENGINEERING_TEST_POSTGRES_DSN must point to a disposable PostgreSQL database")

    import psycopg

    connection = psycopg.connect(dsn, autocommit=True)
    created_table = False
    try:
        if connection.execute("SELECT to_regclass('public.decisions')").fetchone()[0] is not None:
            pytest.skip("requires a clean disposable PostgreSQL database")

        for role in ("service_role", "anon", "authenticated"):
            if not connection.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
            ).fetchone():
                connection.execute(f'CREATE ROLE "{role}" NOLOGIN')

        connection.execute(
            """
            CREATE TABLE public.decisions (
                decision_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                source TEXT NOT NULL,
                action_name TEXT NOT NULL,
                approved BOOLEAN NOT NULL,
                correlation_id TEXT NOT NULL,
                risk_level TEXT NOT NULL DEFAULT 'unknown',
                reason TEXT NOT NULL DEFAULT '',
                votes JSONB NOT NULL DEFAULT '[]'::jsonb,
                metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                outcome TEXT,
                outcome_at TIMESTAMPTZ,
                outcome_score DOUBLE PRECISION,
                outcome_source TEXT,
                platform_post_id TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        created_table = True
        connection.execute("ALTER TABLE public.decisions ENABLE ROW LEVEL SECURITY")

        migration = (
            ROOT / "migrations" / "20261209150300_decision_gate_atomic_action_consumption.sql"
        ).read_text(encoding="utf-8")
        migration = "\n".join(
            line for line in migration.splitlines()
            if line.strip().upper() not in {"BEGIN;", "COMMIT;"}
        )
        connection.execute(migration, prepare=False)

        assert connection.execute(
            "SELECT to_regprocedure(%s)", (FUNCTION,)
        ).fetchone()[0] is not None
        privileges = connection.execute(
            """
            SELECT has_function_privilege('service_role', %s, 'EXECUTE'),
                   has_function_privilege('anon', %s, 'EXECUTE'),
                   has_function_privilege('authenticated', %s, 'EXECUTE')
            """,
            (FUNCTION, FUNCTION, FUNCTION),
        ).fetchone()
        assert privileges == (True, False, False)

        def insert_decision(
            decision_id: str,
            *,
            workspace_id: str = "ws-a",
            action_name: str = "publish",
            approved: bool = True,
            risk_level: str = "high",
            metadata: dict | None = None,
        ) -> None:
            connection.execute(
                """
                INSERT INTO public.decisions
                    (decision_id, workspace_id, source, action_name, approved,
                     correlation_id, risk_level, metadata)
                VALUES (%s, %s, 'director_auto', %s, %s, %s, %s, %s::jsonb)
                """,
                (
                    decision_id, workspace_id, action_name, approved,
                    f"corr-{decision_id}", risk_level,
                    json.dumps(metadata or {}),
                ),
            )

        def consume(
            decision_id: str,
            *,
            workspace_id: str = "ws-a",
            action_name: str = "publish",
            parameter_digest: str | None = None,
            consumption_key: str = "intent-a",
        ) -> dict:
            digest = parameter_digest or _digest({})
            with psycopg.connect(dsn, autocommit=True) as client:
                client.execute("SET ROLE service_role")
                result = client.execute(
                    "SELECT public.consume_decision_for_action(%s, %s, %s, %s, %s)",
                    (decision_id, workspace_id, action_name, digest, consumption_key),
                ).fetchone()[0]
                return result

        valid_digest = _digest({})
        insert_decision(
            "decision-valid",
            metadata={"action_parameter_digest": valid_digest},
        )
        first = consume("decision-valid", parameter_digest=valid_digest, consumption_key="intent-valid")
        replay = consume("decision-valid", parameter_digest=valid_digest, consumption_key="intent-valid")
        duplicate_intent = consume("decision-valid", parameter_digest=valid_digest, consumption_key="intent-other")
        assert first["allowed"] is True and first["replayed"] is False
        assert replay["allowed"] is True and replay["replayed"] is True
        assert duplicate_intent["allowed"] is False
        assert duplicate_intent["reason"] == "decision_already_consumed"

        insert_decision(
            "decision-revoked",
            metadata={"action_parameter_digest": valid_digest, "revoked": True},
        )
        assert consume("decision-revoked", parameter_digest=valid_digest)["reason"] == "decision_revoked"

        insert_decision(
            "decision-expired",
            metadata={
                "action_parameter_digest": valid_digest,
                "expires_at": "2000-01-01T00:00:00+00:00",
            },
        )
        assert consume("decision-expired", parameter_digest=valid_digest)["reason"] == "decision_expired"

        insert_decision(
            "decision-invalid-expiry",
            metadata={"action_parameter_digest": valid_digest, "expires_at": "not-a-time"},
        )
        assert consume("decision-invalid-expiry", parameter_digest=valid_digest)["reason"] == "decision_expiry_invalid"

        insert_decision(
            "decision-digest",
            metadata={"action_parameter_digest": valid_digest},
        )
        assert consume(
            "decision-digest",
            parameter_digest=_digest({"tampered": True}),
        )["reason"] == "decision_parameter_binding_mismatch"

        insert_decision(
            "decision-action",
            metadata={"action_parameter_digest": valid_digest},
        )
        assert consume(
            "decision-action",
            action_name="delete",
            parameter_digest=valid_digest,
        )["reason"] == "decision_action_mismatch"

        insert_decision(
            "decision-workspace",
            metadata={"action_parameter_digest": valid_digest},
        )
        assert consume(
            "decision-workspace",
            workspace_id="ws-other",
            parameter_digest=valid_digest,
        )["reason"] == "decision_workspace_mismatch"

        insert_decision(
            "decision-unbound-high",
            metadata={},
        )
        assert consume("decision-unbound-high")["reason"] == "decision_parameter_binding_required"

        insert_decision(
            "decision-platform",
            workspace_id="platform",
            metadata={
                "action_parameter_digest": valid_digest,
                "platform_scope": "platform",
                "platform_authorized": True,
                "platform_global_action": False,
                "allowed_workspace_ids": ["ws-a", "ws-b"],
            },
        )
        assert consume(
            "decision-platform",
            workspace_id="ws-b",
            parameter_digest=valid_digest,
        )["allowed"] is True

        insert_decision(
            "decision-platform-denied",
            workspace_id="platform",
            metadata={
                "action_parameter_digest": valid_digest,
                "platform_scope": "platform",
                "platform_authorized": True,
                "platform_global_action": False,
                "allowed_workspace_ids": ["ws-a"],
            },
        )
        assert consume(
            "decision-platform-denied",
            workspace_id="ws-other",
            parameter_digest=valid_digest,
        )["reason"] == "platform_workspace_not_authorized"

        insert_decision(
            "decision-concurrent",
            metadata={"action_parameter_digest": valid_digest},
        )

        def concurrent_attempt(key: str) -> bool:
            result = consume(
                "decision-concurrent",
                parameter_digest=valid_digest,
                consumption_key=key,
            )
            return result["allowed"] is True

        with ThreadPoolExecutor(max_workers=2) as pool:
            concurrent_results = list(
                pool.map(concurrent_attempt, ("worker-intent-a", "worker-intent-b"))
            )
        assert sorted(concurrent_results) == [False, True]
    finally:
        if created_table:
            connection.execute(
                f"DROP FUNCTION IF EXISTS {FUNCTION}"
            )
            connection.execute("DROP TABLE IF EXISTS public.decisions CASCADE")
        connection.close()
