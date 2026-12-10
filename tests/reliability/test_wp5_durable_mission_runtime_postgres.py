"""WP5 durable mission-runtime proof on disposable PostgreSQL.

This exercises the real Director mission SQL RPCs and MissionOrchestrationRuntime
against independent PostgreSQL sessions. The native adapter is deterministic
and read-only; no provider HTTP or external action is performed.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
import pytest

from services.director.orchestration import (
    EngineContribution,
    MissionOrchestrationRuntime,
    MissionRuntimeStore,
)

DSN = (os.getenv("KDO_ENGINEERING_TEST_POSTGRES_DSN") or "").strip()
if not DSN:
    pytest.skip(
        "KDO_ENGINEERING_TEST_POSTGRES_DSN must target disposable PostgreSQL",
        allow_module_level=True,
    )
_DSN_PARTS = conninfo_to_dict(DSN)
if (
    _DSN_PARTS.get("dbname") != "kdo_engineering_test"
    or _DSN_PARTS.get("host") not in {"localhost", "127.0.0.1", "::1"}
):
    pytest.skip(
        "Refusing Director mission migration tests outside local kdo_engineering_test",
        allow_module_level=True,
    )

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = (
    "153_director_mission_admissions.sql",
    "154_director_strategic_plans.sql",
    "155_director_mission_rpc_task_schema.sql",
    "176_director_mission_runtime_and_event_journal.sql",
    "179_director_mission_runtime_initial_state.sql",
    "181_director_atomic_task_event_sync.sql",
    "190_director_atomic_operator_task_approval.sql",
)
_ALLOWED_TABLES = {
    "director_missions",
    "director_mission_events",
    "director_tasks",
    "director_mission_admissions",
}
_ALLOWED_COLUMNS = {
    "id",
    "mission_id",
    "scope_type",
    "workspace_id",
    "idempotency_key",
    "event_type",
    "task_id",
    "sequence_number",
    "created_at",
    "plan_id",
    "task_ids",
    "status",
    "payload",
    "version",
    "phase",
    "state_snapshot",
}
_ALLOWED_RPCS = {
    "stage_director_mission_v2",
    "append_director_mission_event_with_task_sync",
    "approve_director_mission_task_atomic",
}


def _prepare_disposable_schema() -> None:
    """Install only the SQL contracts required by WP5 in the CI database."""
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(
            """
            DO $roles$
            BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                CREATE ROLE anon NOLOGIN;
              END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                CREATE ROLE authenticated NOLOGIN;
              END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                CREATE ROLE service_role NOLOGIN BYPASSRLS;
              END IF;
            END
            $roles$;
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS public.director_tasks (
                id TEXT PRIMARY KEY,
                workspace_id TEXT,
                scope_type TEXT NOT NULL DEFAULT 'workspace',
                status TEXT NOT NULL,
                payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for name in MIGRATIONS:
            sql = (ROOT / "migrations" / name).read_text(encoding="utf-8")
            conn.execute(sql, prepare=False)


class _Result:
    def __init__(self, data: Any):
        self.data = data


class _PostgresQuery:
    """Small read-only PostgREST query surface backed by real PostgreSQL rows."""

    def __init__(self, client: "_PostgresSupabase", table: str):
        if table not in _ALLOWED_TABLES:
            raise AssertionError(f"unexpected_table:{table}")
        self.client = client
        self.table = table
        self.filters: list[tuple[str, str, Any]] = []
        self.orders: list[tuple[str, bool]] = []
        self.limit_value: int | None = None
        self.offset_value = 0

    def select(self, *_args: Any, **_kwargs: Any) -> "_PostgresQuery":
        return self

    def eq(self, column: str, value: Any) -> "_PostgresQuery":
        if column not in _ALLOWED_COLUMNS:
            raise AssertionError(f"unexpected_filter_column:{column}")
        self.filters.append((column, "=", value))
        return self

    def is_(self, column: str, value: str) -> "_PostgresQuery":
        if column not in _ALLOWED_COLUMNS or value != "null":
            raise AssertionError("unsupported_postgrest_is_filter")
        self.filters.append((column, "IS NULL", None))
        return self

    def order(self, column: str, *, desc: bool = False) -> "_PostgresQuery":
        if column not in _ALLOWED_COLUMNS:
            raise AssertionError(f"unexpected_order_column:{column}")
        self.orders.append((column, bool(desc)))
        return self

    def limit(self, value: int) -> "_PostgresQuery":
        self.limit_value = int(value)
        return self

    def range(self, start: int, end: int) -> "_PostgresQuery":
        self.offset_value = int(start)
        self.limit_value = int(end) - int(start) + 1
        return self

    def maybe_single(self) -> "_PostgresQuery":
        return self

    def execute(self) -> _Result:
        clauses: list[str] = []
        values: list[Any] = []
        for column, operator, value in self.filters:
            if operator == "IS NULL":
                clauses.append(f"{column} IS NULL")
            else:
                clauses.append(f"{column} = %s")
                values.append(value)
        sql = f"SELECT * FROM public.{self.table}"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        if self.orders:
            sql += " ORDER BY " + ", ".join(
                f"{column} {'DESC' if desc else 'ASC'}"
                for column, desc in self.orders
            )
        if self.limit_value is not None:
            sql += " LIMIT %s"
            values.append(self.limit_value)
        if self.offset_value:
            sql += " OFFSET %s"
            values.append(self.offset_value)
        with psycopg.connect(DSN, row_factory=dict_row) as conn:
            rows = conn.execute(sql, values).fetchall()
        # Supabase/PostgREST returns JSON timestamps as ISO-8601 strings.
        # psycopg returns native datetime objects, so normalize the shim to
        # the production client contract before handing rows to the runtime.
        normalized = [
            {
                key: value.isoformat() if isinstance(value, datetime) else value
                for key, value in row.items()
            }
            for row in rows
        ]
        return _Result(normalized)


class _PostgresRPC:
    """Invoke the actual WP5 SQL RPCs, committing each call independently."""

    def __init__(self, client: "_PostgresSupabase", name: str, params: dict[str, Any]):
        if name not in _ALLOWED_RPCS:
            raise AssertionError(f"unexpected_rpc:{name}")
        self.client = client
        self.name = name
        self.params = params

    def execute(self) -> _Result:
        p = self.params
        if self.name == "stage_director_mission_v2":
            sql = """
                SELECT public.stage_director_mission_v2(
                    %s, %s, %s, %s, %s, %s
                ) AS result
            """
            args = (
                p["p_workspace_id"],
                p["p_idempotency_key"],
                p["p_plan_id"],
                p["p_mission_id"],
                p["p_request_fingerprint"],
                Jsonb(p["p_tasks"]),
            )
        elif self.name == "append_director_mission_event_with_task_sync":
            sql = """
                SELECT public.append_director_mission_event_with_task_sync(
                    %s::jsonb, %s::jsonb
                ) AS result
            """
            task_sync = p.get("p_task_sync")
            args = (
                Jsonb(p["p_event"]),
                Jsonb(task_sync) if task_sync is not None else None,
            )
        else:
            sql = """
                SELECT public.approve_director_mission_task_atomic(
                    %s::jsonb, %s::jsonb
                ) AS result
            """
            args = (Jsonb(p["p_event"]), Jsonb(p["p_task_approval"]))

        with psycopg.connect(DSN, row_factory=dict_row) as conn:
            row = conn.execute(sql, args).fetchone()
        return _Result([row["result"]] if row else [])


class _PostgresSupabase:
    def table(self, name: str) -> _PostgresQuery:
        return _PostgresQuery(self, name)

    def rpc(self, name: str, params: dict[str, Any]) -> _PostgresRPC:
        return _PostgresRPC(self, name, params)


class _PostgresDirectorStore:
    """Production store interface with each operation on a fresh DB session."""

    def __init__(self):
        self.supabase = _PostgresSupabase()

    async def _execute_with_retry(self, _operation: str, fn):
        return fn()


class _InterruptedAdapter:
    engine_id = "wp5-interrupted-adapter"
    capabilities = frozenset({"research.analyze"})
    max_concurrency = 1
    timeout_seconds = 5.0

    def __init__(self):
        self.calls: list[Any] = []

    async def invoke(self, context: Any) -> EngineContribution:
        self.calls.append(context)
        raise RuntimeError("simulated_worker_process_loss")

class _RecordingReadOnlyAdapter:
    engine_id = "wp5-postgres-adapter"
    capabilities = frozenset({"research.analyze"})
    max_concurrency = 1
    timeout_seconds = 5.0

    def __init__(self):
        self.calls: list[Any] = []

    async def invoke(self, context: Any) -> EngineContribution:
        self.calls.append(context)
        return EngineContribution(
            engine_id=self.engine_id,
            capability=context.capability,
            task_id=context.task_id,
            mission_id=context.mission_id,
            workspace_id=context.workspace_id,
            status="completed",
            summary="Deterministic PostgreSQL-backed WP5 result",
            findings=("The native read-only adapter was invoked once.",),
            recommendations=("Retain the durable journal as the source of truth.",),
            evidence=({"ref": f"wp5-postgres-evidence:{context.task_id}"},),
            confidence=0.95,
            source_metadata={"providers": ["deterministic-ci-adapter"], "usage_tokens": 11},
            correlation_id=context.correlation_id,
        )


class _RecordingRegistry:
    """Adapter registry with no external capacity service or provider dispatch."""

    def __init__(self, adapter: _RecordingReadOnlyAdapter):
        self.adapter = adapter
        self.guard = None

    def set_capacity_store(self, _store: Any) -> None:
        return None

    def set_execution_guard(self, guard) -> None:
        self.guard = guard

    def get(self, engine_id: str):
        if engine_id != self.adapter.engine_id:
            raise LookupError("adapter_not_registered")
        return self.adapter

    async def reserve_capacity(self, _engine_id: str, _context: Any):
        return None

    async def release_capacity(self, _lease: Any) -> None:
        return None

    async def invoke(self, engine_id: str, context: Any, capacity_lease=None):
        if engine_id != self.adapter.engine_id:
            raise LookupError("adapter_not_registered")
        if self.guard is not None:
            await self.guard(context)
        return await self.adapter.invoke(context)


def _runtime(adapter: _RecordingReadOnlyAdapter) -> MissionOrchestrationRuntime:
    store = MissionRuntimeStore(_PostgresDirectorStore())
    return MissionOrchestrationRuntime(
        store=store,
        adapters=_RecordingRegistry(adapter),
        task_state_callback=lambda *_args: None,
    )


@pytest.mark.asyncio
async def test_wp5_mission_runtime_persists_and_replays_after_runtime_reconstruction():
    _prepare_disposable_schema()
    suffix = uuid.uuid4().hex
    workspace_id = f"wp5-ws-{suffix}"
    mission_id = f"wp5-mission-{suffix}"
    task_id = f"wp5-task-{suffix}"
    plan_id = f"wp5-plan-{suffix}"
    admission_key = f"wp5-admission-{suffix}"
    request_fingerprint = hashlib.sha256(suffix.encode("utf-8")).hexdigest()

    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO public.director_strategic_plans
                (plan_id, objective_id, source_context_fingerprint, payload)
            VALUES (%s, %s, %s, %s::jsonb)
            """,
            (
                plan_id,
                f"objective-{suffix}",
                request_fingerprint,
                Jsonb({"objective": "Prove durable mission lifecycle replay"}),
            ),
        )

    task = {
        "id": task_id,
        "workspace_id": workspace_id,
        "status": "approval_required",
        "payload": {
            "id": task_id,
            "workspace_id": workspace_id,
            "scope_type": "workspace",
            "mission_id": mission_id,
            "status": "approval_required",
            "depends_on": [],
        },
    }
    first_adapter = _RecordingReadOnlyAdapter()
    runtime = _runtime(first_adapter)
    admission = await runtime.store.admit_workspace_mission(
        workspace_id=workspace_id,
        idempotency_key=admission_key,
        plan_id=plan_id,
        mission_id=mission_id,
        request_fingerprint=request_fingerprint,
        tasks=[task],
    )
    assert admission is not None
    assert admission["mission_id"] == mission_id
    assert admission["replayed"] is False

    await runtime.assign_task(
        mission_id=mission_id,
        workspace_id=workspace_id,
        task_id=task_id,
        engine_id=first_adapter.engine_id,
        capability="research.analyze",
        idempotency_key=f"{suffix}:assigned",
        correlation_id=f"{suffix}:correlation",
    )
    await runtime.approve_task(
        mission_id=mission_id,
        workspace_id=workspace_id,
        task_id=task_id,
        operator_id=f"operator-{suffix}",
        approved_at=datetime.now(timezone.utc),
        idempotency_key=f"{suffix}:approved",
        correlation_id=f"{suffix}:correlation",
    )

    completed = await runtime.execute_approved_task(
        mission_id=mission_id,
        workspace_id=workspace_id,
        task_id=task_id,
        engine_id=first_adapter.engine_id,
        objective="Prove persistent mission lifecycle and restart recovery.",
        inputs={"test": "wp5"},
        idempotency_prefix=f"{suffix}:attempt",
        correlation_id=f"{suffix}:correlation",
        operator_id=f"operator-{suffix}",
    )
    assert completed.status == "completed"
    assert completed.evidence == ({"ref": f"wp5-postgres-evidence:{task_id}"},)
    assert len(first_adapter.calls) == 1

    # Reconstruct both the store and orchestration runtime. Every query/RPC
    # below opens a new PostgreSQL session; no Python state from the first
    # runtime is reused as the mission journal or replay source.
    second_adapter = _RecordingReadOnlyAdapter()
    restarted_runtime = _runtime(second_adapter)
    replayed = await restarted_runtime.execute_approved_task(
        mission_id=mission_id,
        workspace_id=workspace_id,
        task_id=task_id,
        engine_id=second_adapter.engine_id,
        objective="Same attempt replay after runtime reconstruction.",
        inputs={"test": "wp5"},
        idempotency_prefix=f"{suffix}:attempt",
        correlation_id=f"{suffix}:correlation",
        operator_id=f"operator-{suffix}",
    )

    assert replayed.status == "completed"
    assert replayed.summary == completed.summary
    assert second_adapter.calls == [], "a durable completion replay must not invoke the adapter"

    with psycopg.connect(DSN, row_factory=dict_row) as conn:
        mission = conn.execute(
            """
            SELECT version, status, phase, state_snapshot
              FROM public.director_missions
             WHERE mission_id = %s AND workspace_id = %s
            """,
            (mission_id, workspace_id),
        ).fetchone()
        task_row = conn.execute(
            """
            SELECT status, payload
              FROM public.director_tasks
             WHERE id = %s AND workspace_id = %s
            """,
            (task_id, workspace_id),
        ).fetchone()
        events = conn.execute(
            """
            SELECT sequence_number, event_type, task_id, workspace_id, payload, evidence_refs
              FROM public.director_mission_events
             WHERE mission_id = %s AND workspace_id = %s
             ORDER BY sequence_number
            """,
            (mission_id, workspace_id),
        ).fetchall()

    assert mission is not None
    assert task_row is not None
    assert mission["version"] == 6
    assert mission["state_snapshot"]["task_status"][task_id] == "completed"
    assert task_row["status"] == "completed"
    assert task_row["payload"]["status"] == "completed"
    assert task_row["payload"]["result"]["summary"] == completed.summary
    assert [row["sequence_number"] for row in events] == list(range(1, 7))
    assert [row["event_type"] for row in events] == [
        "mission.admitted",
        "task.assigned",
        "task.approved",
        "task.started",
        "engine.evidence.submitted",
        "task.completed",
    ]
    assert all(row["workspace_id"] == workspace_id for row in events)
    assert all(row["task_id"] == task_id for row in events[1:])
    assert events[4]["evidence_refs"] == [{"ref": f"wp5-postgres-evidence:{task_id}"}]

    # Simulate process loss after the durable task.started claim. A reconstructed
    # runtime must hold the attempt as outcome_unknown and never redispatch it.
    interrupted_suffix = uuid.uuid4().hex
    interrupted_workspace = f"wp5-ws-{interrupted_suffix}"
    interrupted_mission = f"wp5-mission-{interrupted_suffix}"
    interrupted_task = f"wp5-task-{interrupted_suffix}"
    interrupted_plan = f"wp5-plan-{interrupted_suffix}"
    interrupted_fingerprint = hashlib.sha256(interrupted_suffix.encode("utf-8")).hexdigest()
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO public.director_strategic_plans (plan_id, objective_id, source_context_fingerprint, payload) VALUES (%s, %s, %s, %s::jsonb)",
            (interrupted_plan, f"objective-{interrupted_suffix}", interrupted_fingerprint, Jsonb({"objective": "interrupted recovery"})),
        )
    task_record = {
        "id": interrupted_task, "workspace_id": interrupted_workspace, "status": "approval_required",
        "payload": {"id": interrupted_task, "workspace_id": interrupted_workspace, "scope_type": "workspace", "mission_id": interrupted_mission, "status": "approval_required", "depends_on": []},
    }
    failing_adapter = _InterruptedAdapter()
    first_runtime = _runtime(failing_adapter)
    admitted = await first_runtime.store.admit_workspace_mission(
        workspace_id=interrupted_workspace, idempotency_key=f"wp5-admission-{interrupted_suffix}",
        plan_id=interrupted_plan, mission_id=interrupted_mission, request_fingerprint=interrupted_fingerprint, tasks=[task_record],
    )
    assert admitted and admitted["mission_id"] == interrupted_mission
    await first_runtime.assign_task(
        mission_id=interrupted_mission, workspace_id=interrupted_workspace, task_id=interrupted_task,
        engine_id=failing_adapter.engine_id, capability="research.analyze",
        idempotency_key=f"{interrupted_suffix}:assigned", correlation_id=f"{interrupted_suffix}:correlation",
    )
    await first_runtime.approve_task(
        mission_id=interrupted_mission, workspace_id=interrupted_workspace, task_id=interrupted_task,
        operator_id=f"operator-{interrupted_suffix}", approved_at=datetime.now(timezone.utc),
        idempotency_key=f"{interrupted_suffix}:approved", correlation_id=f"{interrupted_suffix}:correlation",
    )
    attempt_prefix = f"{interrupted_suffix}:attempt"
    with pytest.raises(RuntimeError, match="simulated_worker_process_loss"):
        await first_runtime.execute_approved_task(
            mission_id=interrupted_mission, workspace_id=interrupted_workspace, task_id=interrupted_task,
            engine_id=failing_adapter.engine_id, objective="Simulate process loss after claim.", inputs={"test": "wp5-interrupted"},
            idempotency_prefix=attempt_prefix, correlation_id=f"{interrupted_suffix}:correlation",
            operator_id=f"operator-{interrupted_suffix}",
        )
    assert len(failing_adapter.calls) == 1
    after_restart_adapter = _RecordingReadOnlyAdapter()
    after_restart_adapter.engine_id = failing_adapter.engine_id
    after_restart = _runtime(after_restart_adapter)
    with pytest.raises(Exception, match="canonical_director_approval_not_persisted"):
        await after_restart.execute_approved_task(
            mission_id=interrupted_mission, workspace_id=interrupted_workspace, task_id=interrupted_task,
            engine_id=after_restart_adapter.engine_id, objective="Must not redispatch unresolved attempt.", inputs={"test": "wp5-interrupted"},
            idempotency_prefix=attempt_prefix, correlation_id=f"{interrupted_suffix}:correlation",
            operator_id=f"operator-{interrupted_suffix}",
        )
    assert after_restart_adapter.calls == []
    recovery = await after_restart.assess_task_recovery(
        mission_id=interrupted_mission, workspace_id=interrupted_workspace, task_id=interrupted_task,
        stale_after_seconds=300, now=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    assert recovery.classification == "outcome_unknown"
    assert recovery.reason == "stale_execution_has_no_authoritative_terminal_outcome_hold_and_reconcile"
    assert recovery.attempt_key == attempt_prefix

@pytest.mark.asyncio
async def test_director_workspace_task_hydrates_from_postgres_after_process_reconstruction():
    """Workspace tasks survive restart but never enter the global task scheduler."""
    _prepare_disposable_schema()
    from services.director import Director
    from services.director.stores import AsyncSupabaseStore

    suffix = uuid.uuid4().hex
    workspace_id = f"ws-hydrate-{suffix}"
    mission_id = f"mission-hydrate-{suffix}"
    task_id = f"task-hydrate-{suffix}"
    payload = {
        "id": task_id,
        "sector": "self_improvement",
        "description": "PostgreSQL-backed workspace task",
        "capability": "self_diagnostic",
        "authority": "suggest",
        "risk": "low",
        "status": "completed",
        "workspace_id": workspace_id,
        "scope_type": "workspace",
        "mission_id": mission_id,
    }

    # Seed the canonical row directly. Each subsequent store read opens its
    # own PostgreSQL session, so no Python task object can satisfy hydration.
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO public.director_tasks
                (id, workspace_id, scope_type, status, payload)
            VALUES (%s, %s, 'workspace', 'completed', %s)
            """,
            (task_id, workspace_id, Jsonb(payload)),
        )

    restarted = Director(supabase_client=None)
    restarted.store = AsyncSupabaseStore(_PostgresSupabase())

    # The platform startup projection must not load tenant-owned rows.
    restore = await restarted._restore_tasks()
    assert restore["restored"] == 0
    assert task_id not in restarted.tasks

    # The owning workspace can hydrate the same durable row on demand.
    recovered = await restarted.hydrate_task(
        task_id,
        workspace_id=workspace_id,
        mission_id=mission_id,
    )
    assert recovered is not None
    assert recovered.id == task_id
    assert recovered.workspace_id == workspace_id
    assert recovered.scope_type == "workspace"
    assert recovered.mission_id == mission_id
    assert recovered.status.value == "completed"

    # A different workspace cannot hydrate it from the same canonical row.
    other_workspace = Director(supabase_client=None)
    other_workspace.store = AsyncSupabaseStore(_PostgresSupabase())
    assert await other_workspace.hydrate_task(
        task_id,
        workspace_id=f"ws-other-{suffix}",
        mission_id=mission_id,
    ) is None
    assert task_id not in other_workspace.tasks
    # A canonical row whose JSON payload claims a different task ID must
    # not redirect hydration to that foreign payload identity.
    mismatched_row_id = f"task-canonical-{suffix}"
    mismatched_payload_id = f"task-payload-{suffix}"
    mismatched_payload = {
        **payload,
        "id": mismatched_payload_id,
        "workspace_id": workspace_id,
        "scope_type": "workspace",
        "mission_id": mission_id,
    }
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO public.director_tasks
                (id, workspace_id, scope_type, status, payload)
            VALUES (%s, %s, 'workspace', 'completed', %s)
            """,
            (mismatched_row_id, workspace_id, Jsonb(mismatched_payload)),
        )

    identity_guard = Director(supabase_client=None)
    identity_guard.store = AsyncSupabaseStore(_PostgresSupabase())
    assert await identity_guard.hydrate_task(
        mismatched_row_id,
        workspace_id=workspace_id,
        mission_id=mission_id,
    ) is None
    assert mismatched_row_id not in identity_guard.tasks
    assert mismatched_payload_id not in identity_guard.tasks

