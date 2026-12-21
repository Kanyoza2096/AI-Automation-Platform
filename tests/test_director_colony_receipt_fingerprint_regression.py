"""Focused regression tests for the durable worker-wave request fingerprint.

The bounded colony replay path must bind a retry to the exact durable request
that produced the persisted receipt. The two fingerprints are computed by the
real worker loop and persisted through the real admission RPC:

* ``objective_sha256`` covers the normalized objective;
* ``input_sha256`` covers the stable durable inputs (caller inputs plus the
  deterministic colony work key), never the derived peer-context block.

These tests drive the real ``colony.run_coordinated_wave`` and the real
``worker_loop.run_spawned_wave``. Only the durable port and the provider adapter
are in memory. The projection test uses the real ``MissionRuntimeStore`` so the
guard is proven against the real column projection, not a hand-injected hash.

Coverage:

* a changed objective with the same idempotency key is rejected before dispatch;
* changed inputs with the same idempotency key are rejected before dispatch;
* a stale/uncertain receipt replays truthfully without redispatch or retry;
* an identical retry is idempotent and keeps the persisted fingerprints stable;
* the same idempotency key is tenant scoped (workspace + mission);
* the real store projection exposes both fingerprints;
* the digest is deterministic and independent of mapping order.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.director.orchestration.colony import MAX_PARALLEL_AGENTS
from services.director.orchestration.state_machine import MissionTransitionRejected
from services.director.orchestration.store import MissionRuntimeStore
from services.director.orchestration.worker_loop import _sha256_json
from tests.system.colony_integration_harness import (
    ColonyHarness,
    InMemoryDurableColonyStore,
)


def _agent(task_id: str, capability: str, *, engine: str = "engine-a", tokens: int = 500) -> dict:
    return {
        "status": "spawned",
        "task_id": task_id,
        "engine_id": engine,
        "capability": capability,
        "estimated_tokens": tokens,
    }


def _harness(
    agents: dict[str, dict],
    *,
    store: InMemoryDurableColonyStore | None = None,
    mission_id: str = "mission-a",
    workspace_id: str = "workspace-a",
) -> ColonyHarness:
    return ColonyHarness(
        store=store,
        mission_id=mission_id,
        workspace_id=workspace_id,
        agents=agents,
    )


def _inputs(agent_id: str = "agent-a", *, source: str = "v1") -> dict:
    return {
        "agent-a": {
            "task_id": "task-1",
            "capability": "research",
            "depends_on": [],
            "source_material": source,
        }
    } if agent_id == "agent-a" else {}


def _single_wave(store: InMemoryDurableColonyStore) -> dict:
    assert len(store.waves) == 1
    return next(iter(store.waves.values()))


def _persisted_fingerprints(store: InMemoryDurableColonyStore, agent_id: str) -> dict:
    wave = _single_wave(store)
    row = next(item for item in wave["agents"] if item["agent_id"] == agent_id)
    return {
        "objective_sha256": row["objective_sha256"],
        "input_sha256": row["input_sha256"],
    }


# --- changed objective ------------------------------------------------------


@pytest.mark.asyncio
async def test_changed_objective_with_same_key_is_rejected_before_dispatch():
    harness = _harness({"agent-a": _agent("task-1", "research")})
    await harness.run_colony(
        agent_ids=["agent-a"],
        objectives={"agent-a": "original objective"},
        idempotency_prefix="fp-objective-0001",
    )
    calls = len(harness.runtime.calls)
    claims = len(harness.store.claim_attempts)
    wave = _single_wave(harness.store)
    status_before = wave["status"]

    with pytest.raises(
        MissionTransitionRejected, match="colony_wave_replay_request_mismatch"
    ):
        await harness.run_colony(
            agent_ids=["agent-a"],
            objectives={"agent-a": "changed objective"},
            idempotency_prefix="fp-objective-0001",
        )

    assert len(harness.runtime.calls) == calls, "rejection must not dispatch an adapter"
    assert len(harness.store.claim_attempts) == claims, "rejection must not reacquire a claim"
    assert wave["status"] == status_before, "a rejected replay must not mutate the receipt"


# --- changed inputs ---------------------------------------------------------


@pytest.mark.asyncio
async def test_changed_inputs_with_same_key_are_rejected_before_dispatch():
    harness = _harness({"agent-a": _agent("task-1", "research")})
    await harness.run_colony(
        agent_ids=["agent-a"],
        objectives={"agent-a": "original objective"},
        inputs_by_agent=_inputs(source="v1"),
        idempotency_prefix="fp-inputs-0001",
    )
    calls = len(harness.runtime.calls)

    with pytest.raises(
        MissionTransitionRejected, match="colony_wave_replay_request_mismatch"
    ):
        await harness.run_colony(
            agent_ids=["agent-a"],
            objectives={"agent-a": "original objective"},
            inputs_by_agent=_inputs(source="v2"),
            idempotency_prefix="fp-inputs-0001",
        )

    assert len(harness.runtime.calls) == calls


# --- stale receipt ----------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_uncertain_receipt_replays_without_redispatch_or_retry():
    harness = _harness({"agent-a": _agent("task-1", "research")})
    first = await harness.run_colony(
        agent_ids=["agent-a"],
        objectives={"agent-a": "original objective"},
        idempotency_prefix="fp-stale-0001",
    )
    wave = _single_wave(harness.store)
    # Simulate an operator-visible uncertain receipt: the wave held for review,
    # not a success and not a failure.
    wave["status"] = "needs_reconciliation"
    calls = len(harness.runtime.calls)
    claims = len(harness.store.claim_attempts)

    replay = await harness.run_colony(
        agent_ids=["agent-a"],
        objectives={"agent-a": "original objective"},
        idempotency_prefix="fp-stale-0001",
    )

    assert replay["replayed"] is True
    assert replay["wave_id"] == first["wave_id"]
    assert replay["status"] == "needs_reconciliation"
    assert replay["colony"]["automatic_retry_permitted"] is False
    assert replay["external_actions_permitted"] is False
    assert len(harness.runtime.calls) == calls, "a stale receipt must never re-dispatch"
    assert len(harness.store.claim_attempts) == claims


# --- idempotency / stability ------------------------------------------------


@pytest.mark.asyncio
async def test_identical_retry_is_idempotent_and_keeps_fingerprints_stable():
    harness = _harness({"agent-a": _agent("task-1", "research")})
    first = await harness.run_colony(
        agent_ids=["agent-a"],
        objectives={"agent-a": "original objective"},
        inputs_by_agent=_inputs(source="v1"),
        idempotency_prefix="fp-idem-0001",
    )
    before = _persisted_fingerprints(harness.store, "agent-a")
    calls = len(harness.runtime.calls)

    replay = await harness.run_colony(
        agent_ids=["agent-a"],
        objectives={"agent-a": "original objective"},
        inputs_by_agent=_inputs(source="v1"),
        idempotency_prefix="fp-idem-0001",
    )

    assert replay["replayed"] is True
    assert replay["wave_id"] == first["wave_id"]
    assert len(harness.runtime.calls) == calls
    # The persisted binding is append-only: a retry never rewrites it.
    assert _persisted_fingerprints(harness.store, "agent-a") == before
    assert before["objective_sha256"] == _sha256_json("original objective")


# --- tenant boundaries ------------------------------------------------------


@pytest.mark.asyncio
async def test_same_idempotency_key_is_scoped_by_workspace_and_mission():
    store = InMemoryDurableColonyStore()
    tenant_a = _harness(
        {"agent-a": _agent("task-1", "research")},
        store=store,
        mission_id="mission-a",
        workspace_id="workspace-a",
    )
    tenant_b = _harness(
        {"agent-a": _agent("task-1", "research")},
        store=store,
        mission_id="mission-b",
        workspace_id="workspace-b",
    )

    wave_a = await tenant_a.run_colony(
        agent_ids=["agent-a"],
        objectives={"agent-a": "shared objective"},
        idempotency_prefix="tenant-shared-key",
    )
    wave_b = await tenant_b.run_colony(
        agent_ids=["agent-a"],
        objectives={"agent-a": "shared objective"},
        idempotency_prefix="tenant-shared-key",
    )

    assert wave_a["wave_id"] != wave_b["wave_id"]
    assert wave_b["replayed"] is False, "another tenant must never receive a foreign receipt"
    assert len(tenant_a.runtime.calls) == 1
    assert len(tenant_b.runtime.calls) == 1
    assert len(store.waves) == 2

    # Replaying tenant A returns tenant A's receipt and never touches tenant B.
    replay_a = await tenant_a.run_colony(
        agent_ids=["agent-a"],
        objectives={"agent-a": "shared objective"},
        idempotency_prefix="tenant-shared-key",
    )
    assert replay_a["wave_id"] == wave_a["wave_id"]
    assert replay_a["replayed"] is True
    assert len(tenant_b.runtime.calls) == 1


# --- real store projection --------------------------------------------------


class _FakeQuery:
    def __init__(self, data):
        self.data = data
        self.filters = []
        self.limit_value = None
        self.fields = None

    def select(self, fields):
        self.fields = fields
        return self

    def eq(self, field, value):
        self.filters.append(("eq", field, value))
        return self

    def order(self, field, desc=False):
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    async def execute(self):
        rows = list(self.data)
        for kind, field, value in self.filters:
            if kind == "eq":
                rows = [row for row in rows if row.get(field) == value]
        if self.limit_value is not None:
            rows = rows[: self.limit_value]
        return SimpleNamespace(data=rows)


class _FakeSupabase:
    def __init__(self, tables):
        self.tables = tables
        self.queries = []

    def table(self, name):
        query = _FakeQuery(self.tables.get(name, []))
        self.queries.append((name, query))
        return query


class _FakeDirectorStore:
    def __init__(self, tables):
        self.supabase = _FakeSupabase(tables)

    async def _execute_with_retry(self, operation, fn):
        return await fn()


@pytest.mark.asyncio
async def test_real_store_projection_exposes_both_fingerprints_for_the_replay_guard():
    objective = "original objective"
    stable_inputs = {**_inputs(source="v1")["agent-a"], "colony_work_key": "task-1:research"}
    tables = {
        "director_worker_waves": [{
            "wave_id": "wave-real",
            "workspace_id": "workspace-a",
            "mission_id": "mission-a",
            "status": "completed",
            "selected_agent_ids": ["agent-a"],
            "result_summary": {},
        }],
        "director_worker_wave_agents": [{
            "wave_id": "wave-real",
            "mission_id": "mission-a",
            "agent_id": "agent-a",
            "task_id": "task-1",
            "engine_id": "engine-a",
            "capability": "research",
            "objective_sha256": _sha256_json(objective),
            "input_sha256": _sha256_json(stable_inputs),
            "status": "completed",
            "result_summary": {},
            "created_at": "2026-12-20T00:00:00+00:00",
        }],
    }
    store = MissionRuntimeStore(_FakeDirectorStore(tables))

    wave = await store.get_worker_wave(
        workspace_id="workspace-a", mission_id="mission-a", wave_id="wave-real"
    )

    agent = wave["agents"][0]
    assert agent["objective_sha256"] == _sha256_json(objective)
    assert agent["input_sha256"] == _sha256_json(stable_inputs)
    agent_selects = [
        query.fields
        for name, query in store._store.supabase.queries
        if name == "director_worker_wave_agents"
    ]
    assert agent_selects and "objective_sha256" in agent_selects[0]
    assert "input_sha256" in agent_selects[0]


# --- digest stability -------------------------------------------------------


def test_objective_and_input_digest_are_deterministic_and_order_independent():
    # A retry must reproduce the persisted digest byte-for-byte, independent of
    # mapping insertion order. This is what makes the replay guard stable.
    assert _sha256_json("original objective") == _sha256_json("original objective")
    assert _sha256_json({"task_id": "t", "capability": "c"}) == _sha256_json(
        {"capability": "c", "task_id": "t"}
    )
    assert _sha256_json("original objective") != _sha256_json("changed objective")
