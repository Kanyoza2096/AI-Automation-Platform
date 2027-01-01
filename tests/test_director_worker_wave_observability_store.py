from types import SimpleNamespace

import pytest

from services.director.orchestration.store import MissionRuntimeStore


class FakeQuery:
    def __init__(self, data):
        self.data = data
        self.filters = []
        self.limit_value = None

    def select(self, fields):
        self.fields = fields
        return self

    def eq(self, field, value):
        self.filters.append(("eq", field, value))
        return self

    def in_(self, field, values):
        self.filters.append(("in", field, values))
        return self

    def lt(self, field, value):
        self.filters.append(("lt", field, value))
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
                rows = [r for r in rows if r.get(field) == value]
            elif kind == "in":
                rows = [r for r in rows if r.get(field) in value]
            elif kind == "lt":
                rows = [r for r in rows if r.get(field) < value]
        if self.limit_value is not None:
            rows = rows[: self.limit_value]
        return SimpleNamespace(data=rows)


class FakeSupabase:
    def __init__(self, tables):
        self.tables = tables
        self.queries = []

    def table(self, name):
        query = FakeQuery(self.tables.get(name, []))
        self.queries.append((name, query))
        return query


class FakeDirectorStore:
    def __init__(self, tables):
        self.supabase = FakeSupabase(tables)

    async def _execute_with_retry(self, operation, fn):
        return await fn()


@pytest.mark.asyncio
async def test_worker_wave_list_is_workspace_and_mission_scoped():
    rows = [
        {"wave_id": "a", "workspace_id": "ws-a", "mission_id": "m-a", "status": "completed"},
        {"wave_id": "b", "workspace_id": "ws-b", "mission_id": "m-a", "status": "completed"},
        {"wave_id": "c", "workspace_id": "ws-a", "mission_id": "m-b", "status": "completed"},
    ]
    store = MissionRuntimeStore(FakeDirectorStore({"director_worker_waves": rows}))
    result = await store.list_worker_waves(workspace_id="ws-a", mission_id="m-a", limit=10)
    assert [row["wave_id"] for row in result] == ["a"]


@pytest.mark.asyncio
async def test_worker_wave_replay_lookup_is_workspace_and_mission_scoped():
    rows = [
        {
            "wave_id": "a", "workspace_id": "ws-a", "mission_id": "m-a",
            "idempotency_key": "run-1", "request_fingerprint": "a" * 64,
            "status": "completed",
        },
        {
            "wave_id": "b", "workspace_id": "ws-b", "mission_id": "m-a",
            "idempotency_key": "run-1", "request_fingerprint": "b" * 64,
            "status": "completed",
        },
        {
            "wave_id": "c", "workspace_id": "ws-a", "mission_id": "m-b",
            "idempotency_key": "run-1", "request_fingerprint": "c" * 64,
            "status": "completed",
        },
    ]
    store = MissionRuntimeStore(FakeDirectorStore({"director_worker_waves": rows}))
    result = await store.find_worker_wave_by_idempotency_key(
        workspace_id="ws-a", mission_id="m-a", idempotency_key="run-1"
    )
    assert result["wave_id"] == "a"
    assert result["request_fingerprint"] == "a" * 64

    missing = await store.find_worker_wave_by_idempotency_key(
        workspace_id="ws-a", mission_id="m-a", idempotency_key="run-missing"
    )
    assert missing is None


@pytest.mark.asyncio
async def test_worker_wave_detail_filters_agent_rows_by_mission_and_wave():
    wave = {"wave_id": "a", "workspace_id": "ws-a", "mission_id": "m-a"}
    agents = [
        {"wave_id": "a", "mission_id": "m-a", "agent_id": "agent-a"},
        {"wave_id": "a", "mission_id": "m-b", "agent_id": "foreign-agent"},
    ]
    store = MissionRuntimeStore(FakeDirectorStore({
        "director_worker_waves": [wave],
        "director_worker_wave_agents": agents,
    }))
    result = await store.get_worker_wave(workspace_id="ws-a", mission_id="m-a", wave_id="a")
    assert [agent["agent_id"] for agent in result["agents"]] == ["agent-a"]


@pytest.mark.asyncio
async def test_worker_wave_detail_returns_none_for_foreign_scope():
    store = MissionRuntimeStore(FakeDirectorStore({
        "director_worker_waves": [{"wave_id": "a", "workspace_id": "ws-b", "mission_id": "m-a"}],
        "director_worker_wave_agents": [],
    }))
    result = await store.get_worker_wave(workspace_id="ws-a", mission_id="m-a", wave_id="a")
    assert result is None


@pytest.mark.asyncio
async def test_stale_worker_wave_assessment_can_filter_mission_and_never_retry():
    rows = [{
        "wave_id": "a", "workspace_id": "ws-a", "mission_id": "m-a",
        "status": "needs_reconciliation", "lease_expires_at": "2020-01-01T00:00:00+00:00",
    }, {
        "wave_id": "b", "workspace_id": "ws-a", "mission_id": "m-b",
        "status": "needs_reconciliation", "lease_expires_at": "2020-01-01T00:00:00+00:00",
    }]
    agents = [{
        "wave_id": "a", "mission_id": "m-a", "agent_id": "agent-a", "status": "reserved",
    }]
    store = MissionRuntimeStore(FakeDirectorStore({
        "director_worker_waves": rows,
        "director_worker_wave_agents": agents,
    }))
    result = await store.assess_stale_worker_waves(workspace_id="ws-a", mission_id="m-a", limit=10)
    assert [item["wave_id"] for item in result] == ["a"]
    assert result[0]["recovery_classification"] == "not_dispatched"
    assert result[0]["automatic_retry_permitted"] is False


@pytest.mark.asyncio
async def test_worker_wave_detail_projects_both_request_fingerprints_for_replay_guard():
    # The replay guard compares the persisted objective and input fingerprints.
    # If get_worker_wave omits either hash the guard silently skips, so a reused
    # idempotency key with a changed objective or changed inputs replays.
    wave = {
        "wave_id": "a", "workspace_id": "ws-a", "mission_id": "m-a",
        "request_fingerprint": "d" * 64,
    }
    agents = [{
        "wave_id": "a", "mission_id": "m-a", "agent_id": "agent-a",
        "objective_sha256": "c" * 64,
        "input_sha256": "e" * 64,
    }]
    director_store = FakeDirectorStore({
        "director_worker_waves": [wave],
        "director_worker_wave_agents": agents,
    })
    store = MissionRuntimeStore(director_store)
    result = await store.get_worker_wave(workspace_id="ws-a", mission_id="m-a", wave_id="a")

    assert result["request_fingerprint"] == "d" * 64
    assert result["agents"][0]["objective_sha256"] == "c" * 64
    assert result["agents"][0]["input_sha256"] == "e" * 64
    wave_queries = [
        query for name, query in director_store.supabase.queries
        if name == "director_worker_waves"
    ]
    agent_queries = [
        query for name, query in director_store.supabase.queries
        if name == "director_worker_wave_agents"
    ]
    assert wave_queries, "expected a worker-wave query"
    assert agent_queries, "expected a worker-wave agent query"
    assert "request_fingerprint" in wave_queries[-1].fields
    assert "objective_sha256" in agent_queries[0].fields
    assert "input_sha256" in agent_queries[0].fields


class _ReplayRuntime:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def _bounded_input_mapping(values):
        return dict(values or {})

    async def load_snapshot(self, *, mission_id, workspace_id):
        return SimpleNamespace(
            state_snapshot={
                "agents": {
                    "agent-a": {
                        "task_id": "task-a",
                        "capability": "research",
                        "engine_id": "engine-a",
                        "status": "spawned",
                    }
                },
                "task_status": {"task-a": "approved"},
            },
            task_ids=["task-a"],
            version=3,
        )


def _replay_store(*, objective_sha256, input_sha256):
    return MissionRuntimeStore(FakeDirectorStore({
        "director_worker_waves": [{
            "wave_id": "wave-a",
            "mission_id": "m-a",
            "workspace_id": "ws-a",
            "idempotency_key": "wave-a",
            "status": "completed",
            "selected_agent_ids": ["agent-a"],
        }],
        "director_worker_wave_agents": [{
            "wave_id": "wave-a",
            "mission_id": "m-a",
            "agent_id": "agent-a",
            "task_id": "task-a",
            "capability": "research",
            "objective_sha256": objective_sha256,
            "input_sha256": input_sha256,
        }],
    }))


@pytest.mark.asyncio
async def test_colony_replay_guard_rejects_changed_inputs_through_real_store_projection():
    from services.director.orchestration.colony import run_coordinated_wave
    from services.director.orchestration.state_machine import MissionTransitionRejected
    from services.director.orchestration.worker_loop import _sha256_json

    store = _replay_store(
        objective_sha256=_sha256_json("do a"),
        input_sha256=_sha256_json({"task_id": "task-a", "capability": "research", "brief": "different"}),
    )
    runtime = _ReplayRuntime(store)

    with pytest.raises(
        MissionTransitionRejected, match="colony_wave_replay_request_mismatch"
    ):
        await run_coordinated_wave(
            runtime,
            mission_id="m-a",
            workspace_id="ws-a",
            agent_ids=["agent-a"],
            objectives={"agent-a": "do a"},
            inputs_by_agent={
                "agent-a": {"task_id": "task-a", "capability": "research", "brief": "own"}
            },
            idempotency_prefix="wave-a",
            correlation_id="corr-a",
        )


@pytest.mark.asyncio
async def test_colony_replay_guard_rejects_changed_objective_through_real_store_projection():
    from services.director.orchestration.colony import run_coordinated_wave
    from services.director.orchestration.state_machine import MissionTransitionRejected
    from services.director.orchestration.worker_loop import _sha256_json

    stable = {
        "task_id": "task-a",
        "capability": "research",
        "brief": "own",
        "colony_work_key": "task-a:research",
    }
    store = _replay_store(
        objective_sha256=_sha256_json("a different objective"),
        input_sha256=_sha256_json(stable),
    )
    runtime = _ReplayRuntime(store)

    with pytest.raises(
        MissionTransitionRejected, match="colony_wave_replay_request_mismatch"
    ):
        await run_coordinated_wave(
            runtime,
            mission_id="m-a",
            workspace_id="ws-a",
            agent_ids=["agent-a"],
            objectives={"agent-a": "do a"},
            inputs_by_agent={
                "agent-a": {"task_id": "task-a", "capability": "research", "brief": "own"}
            },
            idempotency_prefix="wave-a",
            correlation_id="corr-a",
        )


@pytest.mark.asyncio
async def test_preinvoke_failed_agent_batch_read_is_workspace_and_mission_scoped():
    waves = [
        {"wave_id": "wave-a", "workspace_id": "ws-a", "mission_id": "m-a", "status": "failed"},
        {"wave_id": "wave-b", "workspace_id": "ws-a", "mission_id": "m-a", "status": "running"},
        {"wave_id": "wave-c", "workspace_id": "ws-b", "mission_id": "m-a", "status": "failed"},
        {"wave_id": "wave-d", "workspace_id": "ws-a", "mission_id": "m-b", "status": "failed"},
    ]
    agents = [
        {
            "wave_id": "wave-a", "mission_id": "m-a", "agent_id": "agent-a",
            "status": "failed", "stop_reason": "wave_deadline_exhausted",
        },
        {
            "wave_id": "wave-a", "mission_id": "m-a", "agent_id": "agent-unknown",
            "status": "outcome_unknown", "stop_reason": "adapter_timeout_outcome_requires_reconciliation",
        },
        {
            "wave_id": "wave-b", "mission_id": "m-a", "agent_id": "agent-active",
            "status": "failed", "stop_reason": "wave_deadline_exhausted",
        },
        {
            "wave_id": "wave-c", "mission_id": "m-a", "agent_id": "agent-foreign-workspace",
            "status": "failed", "stop_reason": "wave_deadline_exhausted",
        },
        {
            "wave_id": "wave-d", "mission_id": "m-b", "agent_id": "agent-foreign-mission",
            "status": "failed", "stop_reason": "wave_deadline_exhausted",
        },
    ]
    store = MissionRuntimeStore(FakeDirectorStore({
        "director_worker_waves": waves,
        "director_worker_wave_agents": agents,
    }))

    result = await store.list_preinvoke_failed_worker_wave_agents(
        workspace_id="ws-a",
        mission_id="m-a",
        limit_waves=30,
        limit_agents=100,
    )

    assert [item["agent_id"] for item in result] == ["agent-a"]
