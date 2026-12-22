"""Opt-in PostgreSQL test for migration 242 and its RPCs.

This test is skipped unless ``DIRECTOR_SKILL_TEST_DSN`` points at a real
PostgreSQL database. A skipped test is reported as skipped, never as passed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")


def _payload(*, skill_id: str, version: str, workspace_id: str | None, lifecycle: str, fingerprint: str) -> dict:
    return {
        "schema_version": "kdo.skill-manifest.v1",
        "skill_id": skill_id,
        "name": "Test Skill",
        "description": "Test skill",
        "version": version,
        "capability": "test.run",
        "capability_tags": ["test"],
        "task_applicability": ["test"],
        "inputs": {"fields": [], "additional_properties": True},
        "outputs": {"fields": [], "additional_properties": True},
        "binding": {
            "adapter_kind": "in_process",
            "engine_id": "in_process.test",
            "capability": "test.run",
            "input_contract": "test.input.v1",
            "output_contract": "test.output.v1",
            "tool_ids": [],
            "handoff_path": "",
        },
        "expected_evidence": ["test_evidence"],
        "provenance": {
            "owner": "test",
            "source": "tenant" if workspace_id else "builtin",
            "created_at": "2026-12-22T00:00:00+00:00",
            "reference": "",
            "notes": "",
        },
        "trust_level": "tenant_verified" if workspace_id else "builtin",
        "side_effect_class": "read_only",
        "risk_class": "LOW",
        "workspace_id": workspace_id,
        "requires_skills": [],
        "fallback_skill_ids": [],
        "consumes_artifacts": [],
        "produces_artifacts": [],
        "timeout_seconds": 10.0,
        "max_concurrency": 1,
        "max_tokens": 0,
        "compatibility": {"min_runtime": "1.0.0", "max_runtime": "1.99.99"},
        "lifecycle": lifecycle,
        "advisory_only": True,
        "fingerprint": fingerprint,
    }


def test_skill_migration_rpcs_immutability_idempotency_and_scope():
    dsn = os.getenv("DIRECTOR_SKILL_TEST_DSN")
    if not dsn:
        pytest.skip("DIRECTOR_SKILL_TEST_DSN is not configured")

    root = Path(__file__).resolve().parents[1]
    migration = (root / "migrations" / "242_director_skill_ecosystem.sql").read_text()

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            """
            DO $$
            BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN CREATE ROLE service_role NOLOGIN; END IF;
            END $$;
            """
        )
        conn.execute("DROP TABLE IF EXISTS public.director_skill_outcomes CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.director_skill_executions CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.director_skill_plans CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.director_skill_audit_events CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.director_skill_versions CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.director_missions CASCADE")
        conn.execute(
            """
            CREATE TABLE public.director_missions (
                mission_id TEXT PRIMARY KEY,
                scope_type TEXT NOT NULL,
                workspace_id TEXT,
                task_ids JSONB NOT NULL
            )
            """
        )
        conn.execute(migration, prepare=False)
        conn.execute(
            "INSERT INTO public.director_missions(mission_id, scope_type, workspace_id, task_ids) VALUES (%s, 'workspace', 'ws-a', %s::jsonb)",
            ("mission-a", json.dumps(["task-a"])),
        )

        builtin = _payload(
            skill_id="kdo.skill.test.builtin",
            version="1.0.0",
            workspace_id=None,
            lifecycle="ACTIVE",
            fingerprint="sha256:" + "a" * 64,
        )
        tenant = _payload(
            skill_id="tenant.skill.test",
            version="1.0.0",
            workspace_id="ws-a",
            lifecycle="VALIDATED",
            fingerprint="sha256:" + "b" * 64,
        )
        conn.execute(
            "SELECT public.record_director_skill_version(%s::jsonb, %s)",
            (json.dumps(builtin), "op-platform"),
        )
        conn.execute(
            "SELECT public.record_director_skill_version(%s::jsonb, %s)",
            (json.dumps(tenant), "op-a"),
        )
        # Idempotent re-record of the same fingerprint.
        conn.execute(
            "SELECT public.record_director_skill_version(%s::jsonb, %s)",
            (json.dumps(tenant), "op-a"),
        )
        conflict = _payload(
            skill_id="tenant.skill.test",
            version="1.0.0",
            workspace_id="ws-a",
            lifecycle="VALIDATED",
            fingerprint="sha256:" + "c" * 64,
        )
        with pytest.raises(Exception) as exc:
            conn.execute(
                "SELECT public.record_director_skill_version(%s::jsonb, %s)",
                (json.dumps(conflict), "op-a"),
            )
        assert "skill_version_immutable_conflict" in str(exc.value)

        # Lifecycle transition is allowed; content mutation is rejected by the trigger.
        conn.execute(
            "SELECT public.transition_director_skill_version(%s, %s, %s, %s, %s, %s, %s)",
            ("tenant.skill.test", "1.0.0", "ws-a", "ACTIVE", "VALIDATED", "op-a", "activate"),
        )
        row = conn.execute(
            "SELECT lifecycle FROM public.director_skill_versions WHERE skill_id=%s AND version=%s AND workspace_id=%s",
            ("tenant.skill.test", "1.0.0", "ws-a"),
        ).fetchone()
        assert row[0] == "ACTIVE"
        with pytest.raises(Exception) as exc:
            conn.execute(
                "UPDATE public.director_skill_versions SET payload = jsonb_set(payload, '{name}', '\"changed\"') WHERE skill_id=%s AND version=%s AND workspace_id=%s",
                ("tenant.skill.test", "1.0.0", "ws-a"),
            )
        assert "skill_version_immutable_conflict" in str(exc.value)

        listed = conn.execute(
            "SELECT public.list_director_skill_versions(%s)", ("ws-a",)
        ).fetchone()[0]
        skill_ids = {item["skill_id"] for item in listed}
        assert {"kdo.skill.test.builtin", "tenant.skill.test"} <= skill_ids
        other_workspace = conn.execute(
            "SELECT public.get_director_skill_version(%s, %s, %s)",
            ("tenant.skill.test", "1.0.0", "ws-b"),
        ).fetchone()[0]
        assert other_workspace is None

        plan_payload = {
            "plan_id": "skillplan_" + "d" * 24,
            "mission_id": "mission-a",
            "workspace_id": "ws-a",
            "status": "READY",
            "fingerprint": "sha256:" + "e" * 64,
        }
        conn.execute(
            "SELECT public.record_director_skill_plan(%s::jsonb, %s)",
            (json.dumps(plan_payload), "director:planner"),
        )
        fetched_plan = conn.execute(
            "SELECT public.get_director_skill_plan(%s, %s)", (plan_payload["plan_id"], "ws-a")
        ).fetchone()[0]
        assert fetched_plan["plan_id"] == plan_payload["plan_id"]
        assert conn.execute(
            "SELECT public.get_director_skill_plan(%s, %s)", (plan_payload["plan_id"], "ws-b")
        ).fetchone()[0] is None

        execution_payload = {
            "execution_id": "skillexec_" + "f" * 24,
            "plan_id": plan_payload["plan_id"],
            "mission_id": "mission-a",
            "workspace_id": "ws-a",
            "idempotency_key": "key-1",
            "status": "completed",
            "plan_fingerprint": "sha256:" + "1" * 64,
        }
        first = conn.execute(
            "SELECT public.record_director_skill_execution(%s::jsonb, %s)",
            (json.dumps(execution_payload), "op-a"),
        ).fetchone()[0]
        second = conn.execute(
            "SELECT public.record_director_skill_execution(%s::jsonb, %s)",
            (json.dumps(execution_payload), "op-a"),
        ).fetchone()[0]
        assert first["execution_id"] == second["execution_id"]
        count = conn.execute(
            "SELECT count(*) FROM public.director_skill_executions WHERE workspace_id=%s AND plan_id=%s AND idempotency_key=%s",
            ("ws-a", plan_payload["plan_id"], "key-1"),
        ).fetchone()[0]
        assert count == 1
        listed_executions = conn.execute(
            "SELECT public.list_director_skill_executions(%s, %s, %s)",
            ("ws-a", plan_payload["plan_id"], 10),
        ).fetchone()[0]
        assert len(listed_executions) == 1
        assert listed_executions[0]["execution_id"] == execution_payload["execution_id"]

        outcome = {
            "outcome_id": "skilloutcome:" + "2" * 32,
            "workspace_id": "ws-a",
            "mission_id": "mission-a",
            "plan_id": plan_payload["plan_id"],
            "execution_id": execution_payload["execution_id"],
            "capability": "test.run",
            "skill_id": "tenant.skill.test",
            "skill_version": "1.0.0",
            "status": "completed",
            "value": 1.0,
            "evidence_refs": ["sha256:" + "3" * 16],
            "advisory_only": True,
            "verified": False,
            "grants_publish_authority": False,
        }
        conn.execute(
            "SELECT public.record_director_skill_outcomes(%s::jsonb, %s)",
            (json.dumps([outcome]), "op-a"),
        )
        outcomes = conn.execute(
            "SELECT public.list_director_skill_outcomes(%s, %s)", ("ws-a", 10)
        ).fetchone()[0]
        assert outcomes and outcomes[0]["outcome_id"] == outcome["outcome_id"]
        assert conn.execute(
            "SELECT public.list_director_skill_outcomes(%s, %s)", ("ws-b", 10)
        ).fetchone()[0] == []

        mismatch = dict(plan_payload)
        mismatch["plan_id"] = "skillplan_" + "4" * 24
        mismatch["workspace_id"] = "ws-b"
        with pytest.raises(Exception) as exc:
            conn.execute(
                "SELECT public.record_director_skill_plan(%s::jsonb, %s)",
                (json.dumps(mismatch), "director:planner"),
            )
        assert "skill_mission_workspace_mismatch" in str(exc.value)

        service_execute = conn.execute(
            "SELECT has_function_privilege('service_role', 'public.record_director_skill_version(jsonb,text)', 'EXECUTE')"
        ).fetchone()[0]
        anon_execute = conn.execute(
            "SELECT has_function_privilege('anon', 'public.record_director_skill_version(jsonb,text)', 'EXECUTE')"
        ).fetchone()[0]
        assert service_execute is True
        assert anon_execute is False

        # Direct table access is denied to every API role; only the RPCs write.
        for table in (
            "director_skill_versions",
            "director_skill_audit_events",
            "director_skill_plans",
            "director_skill_executions",
            "director_skill_outcomes",
        ):
            assert conn.execute(
                "SELECT relrowsecurity FROM pg_class WHERE oid = %s::regclass", (f"public.{table}",)
            ).fetchone()[0] is True
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert conn.execute(
                    "SELECT has_table_privilege('service_role', %s, %s)",
                    (f"public.{table}", privilege),
                ).fetchone()[0] is False, (table, privilege)

        # A tenant-trust version cannot be written as a global row, and a missing
        # workspace key never silently becomes a global skill.
        tenant_global = _payload(
            skill_id="tenant.skill.global",
            version="1.0.0",
            workspace_id=None,
            lifecycle="VALIDATED",
            fingerprint="sha256:" + "5" * 64,
        )
        # _payload marks a global row builtin; force the contradictory combination
        # the guard exists to reject: tenant trust with no workspace.
        tenant_global["trust_level"] = "tenant_verified"
        with pytest.raises(Exception) as exc:
            conn.execute(
                "SELECT public.record_director_skill_version(%s::jsonb, %s)",
                (json.dumps(tenant_global), "op-a"),
            )
        assert "skill_workspace_required" in str(exc.value)

        missing_workspace = {
            key: value for key, value in tenant_global.items() if key != "workspace_id"
        }
        missing_workspace["skill_id"] = "tenant.skill.no_ws"
        with pytest.raises(Exception) as exc:
            conn.execute(
                "SELECT public.record_director_skill_version(%s::jsonb, %s)",
                (json.dumps(missing_workspace), "op-a"),
            )
        assert "skill_workspace_id_required" in str(exc.value)


def _prepare_skill_schema(conn, migration: str) -> None:
    conn.execute(
        """
        DO $$
        BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon NOLOGIN; END IF;
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN CREATE ROLE service_role NOLOGIN; END IF;
        END $$;
        """
    )
    conn.execute("DROP TABLE IF EXISTS public.director_skill_outcomes CASCADE")
    conn.execute("DROP TABLE IF EXISTS public.director_skill_executions CASCADE")
    conn.execute("DROP TABLE IF EXISTS public.director_skill_plans CASCADE")
    conn.execute("DROP TABLE IF EXISTS public.director_skill_audit_events CASCADE")
    conn.execute("DROP TABLE IF EXISTS public.director_skill_versions CASCADE")
    conn.execute("DROP TABLE IF EXISTS public.director_missions CASCADE")
    conn.execute(
        """
        CREATE TABLE public.director_missions (
            mission_id TEXT PRIMARY KEY,
            scope_type TEXT NOT NULL,
            workspace_id TEXT,
            task_ids JSONB NOT NULL
        )
        """
    )
    conn.execute(migration, prepare=False)


def test_skill_outcome_must_bind_to_a_real_workspace_scoped_plan_and_execution():
    dsn = os.getenv("DIRECTOR_SKILL_TEST_DSN")
    if not dsn:
        pytest.skip("DIRECTOR_SKILL_TEST_DSN is not configured")

    root = Path(__file__).resolve().parents[1]
    migration = (root / "migrations" / "242_director_skill_ecosystem.sql").read_text()

    with psycopg.connect(dsn, autocommit=True) as conn:
        _prepare_skill_schema(conn, migration)
        conn.execute(
            "INSERT INTO public.director_missions(mission_id, scope_type, workspace_id, task_ids) VALUES (%s, 'workspace', 'ws-a', %s::jsonb)",
            ("mission-a", json.dumps(["task-a"])),
        )
        conn.execute(
            "INSERT INTO public.director_missions(mission_id, scope_type, workspace_id, task_ids) VALUES (%s, 'workspace', 'ws-a', %s::jsonb)",
            ("mission-b", json.dumps(["task-b"])),
        )

        plan_a = {
            "plan_id": "skillplan_" + "a" * 24,
            "mission_id": "mission-a",
            "workspace_id": "ws-a",
            "status": "READY",
            "fingerprint": "sha256:" + "1" * 64,
        }
        plan_b = {
            "plan_id": "skillplan_" + "b" * 24,
            "mission_id": "mission-b",
            "workspace_id": "ws-a",
            "status": "READY",
            "fingerprint": "sha256:" + "2" * 64,
        }
        conn.execute(
            "SELECT public.record_director_skill_plan(%s::jsonb, %s)",
            (json.dumps(plan_a), "director:planner"),
        )
        conn.execute(
            "SELECT public.record_director_skill_plan(%s::jsonb, %s)",
            (json.dumps(plan_b), "director:planner"),
        )

        def execution(execution_id: str, plan_id: str, mission_id: str, key: str) -> dict:
            return {
                "execution_id": execution_id,
                "plan_id": plan_id,
                "mission_id": mission_id,
                "workspace_id": "ws-a",
                "idempotency_key": key,
                "status": "completed",
                "plan_fingerprint": "sha256:" + "3" * 64,
            }

        execution_a = execution("skillexec_" + "a" * 24, plan_a["plan_id"], "mission-a", "key-a")
        execution_b = execution("skillexec_" + "b" * 24, plan_b["plan_id"], "mission-b", "key-b")
        for payload in (execution_a, execution_b):
            conn.execute(
                "SELECT public.record_director_skill_execution(%s::jsonb, %s)",
                (json.dumps(payload), "op-a"),
            )

        def outcome(**overrides) -> dict:
            value = {
                "outcome_id": "skilloutcome:" + "4" * 32,
                "workspace_id": "ws-a",
                "mission_id": "mission-a",
                "plan_id": plan_a["plan_id"],
                "execution_id": execution_a["execution_id"],
                "capability": "test.run",
                "skill_id": "tenant.skill.test",
                "skill_version": "1.0.0",
                "status": "completed",
                "value": 1.0,
                "evidence_refs": ["sha256:" + "5" * 16],
                "advisory_only": True,
                "verified": False,
                "grants_publish_authority": False,
            }
            value.update(overrides)
            return value

        def record(payload: dict) -> None:
            conn.execute(
                "SELECT public.record_director_skill_outcomes(%s::jsonb, %s)",
                (json.dumps([payload]), "op-a"),
            )

        # An invented plan id is rejected even if every other field looks valid.
        with pytest.raises(Exception) as exc:
            record(outcome(plan_id="skillplan_" + "f" * 24))
        assert "skill_outcome_plan_not_found" in str(exc.value)

        # An invented execution id is rejected.
        with pytest.raises(Exception) as exc:
            record(outcome(execution_id="skillexec_" + "f" * 24))
        assert "skill_outcome_execution_not_found" in str(exc.value)

        # An execution cannot be invented either: it must reference a real plan.
        with pytest.raises(Exception) as exc:
            conn.execute(
                "SELECT public.record_director_skill_execution(%s::jsonb, %s)",
                (
                    json.dumps(
                        execution(
                            "skillexec_" + "c" * 24,
                            "skillplan_" + "f" * 24,
                            "mission-a",
                            "key-c",
                        )
                    ),
                    "op-a",
                ),
            )
        assert "skill_execution_plan_not_found" in str(exc.value)

        # A real plan used with the wrong mission is rejected.
        with pytest.raises(Exception) as exc:
            conn.execute(
                "SELECT public.record_director_skill_execution(%s::jsonb, %s)",
                (
                    json.dumps(
                        execution(
                            "skillexec_" + "d" * 24,
                            plan_a["plan_id"],
                            "mission-b",
                            "key-d",
                        )
                    ),
                    "op-a",
                ),
            )
        assert "skill_execution_mission_mismatch" in str(exc.value)

        # An outcome cannot pair plan A with an execution that belongs to plan B.
        with pytest.raises(Exception) as exc:
            record(outcome(execution_id=execution_b["execution_id"]))
        assert "skill_outcome_execution_binding_mismatch" in str(exc.value)

        # Advisory outcomes may not claim verification, publish authority or
        # OODA admissibility, and may not stop being advisory.
        for field, value in (
            ("verified", True),
            ("grants_publish_authority", True),
            ("admissible_for_ooda", True),
            ("advisory_only", False),
        ):
            with pytest.raises(Exception) as exc:
                record(outcome(**{field: value}))
            assert "skill_outcome_authority_contract_invalid" in str(exc.value)

        # The accepted row is normalised: advisory, unverified, no authority and
        # explicitly inadmissible for OODA.
        record(outcome(admissible_for_ooda=False))
        stored = conn.execute(
            "SELECT payload FROM public.director_skill_outcomes WHERE outcome_id=%s",
            (outcome()["outcome_id"],),
        ).fetchone()[0]
        assert stored["advisory_only"] is True
        assert stored["verified"] is False
        assert stored["grants_publish_authority"] is False
        assert stored["admissible_for_ooda"] is False

        # Reusing the same outcome id for a different (but internally valid)
        # plan/execution lineage is a conflict, not a silent no-op.
        with pytest.raises(Exception) as exc:
            record(
                outcome(
                    mission_id="mission-b",
                    plan_id=plan_b["plan_id"],
                    execution_id=execution_b["execution_id"],
                )
            )
        assert "skill_outcome_immutable_conflict" in str(exc.value)
