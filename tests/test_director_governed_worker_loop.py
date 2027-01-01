import asyncio
from types import SimpleNamespace

import pytest

from services.director.orchestration.worker_loop import run_spawned_wave
from services.director.orchestration.runtime import MissionTaskNotReady
from services.director.orchestration.state_machine import MissionTransitionRejected


class FakeStore:
    def __init__(self, *, replay=False, claim=True):
        self.replay = replay
        self.claim = claim
        self.agent_results = {}
        self.admissions = []
        self.wave_detail = None
        self.existing_wave = None

    async def admit_worker_wave(self, **kwargs):
        self.admissions.append(kwargs)
        return {"wave_id": "wave-1", "status": "completed" if self.replay else "admitted",
                "replayed": self.replay}

    async def find_worker_wave_by_idempotency_key(self, **kwargs):
        if self.existing_wave is not None:
            return self.existing_wave
        return {"wave_id": "wave-1"} if self.replay else None

    async def get_worker_wave(self, **kwargs):
        return self.wave_detail

    async def claim_worker_wave_agent(self, **kwargs):
        return {"claimed": self.claim, "status": "dispatching" if self.claim else "completed"}

    async def finish_worker_wave_agent(self, *, agent_id, status, **kwargs):
        self.agent_results[agent_id] = status
        return {"updated": True, "status": status}

    async def finalize_worker_wave(self, **kwargs):
        statuses = list(self.agent_results.values())
        status = "completed" if statuses and all(item == "completed" for item in statuses) else (
            "needs_reconciliation" if "outcome_unknown" in statuses else "partial"
        )
        return {"status": status}


class FakeRuntime:
    def __init__(self, agent_statuses=None, *, replay=False, claim=True):
        self.statuses = agent_statuses or {"a": "spawned", "b": "spawned"}
        self.task_ids = ["t1", "t2"]
        self.version = 1
        self.calls = []
        self.blocked_dependencies = set()
        self.agent_status_calls = []
        self.store = FakeStore(replay=replay, claim=claim)

    @staticmethod
    def _bounded_input_mapping(values):
        return dict(values or {})

    async def ensure_task_dependencies_ready(self, *, mission_id, workspace_id, task_id):
        if task_id in self.blocked_dependencies:
            raise MissionTaskNotReady("mission_dependency_not_completed")

    async def load_snapshot(self, *, mission_id, workspace_id):
        return SimpleNamespace(
            state_snapshot={"agents": {
                key: {"status": status, "task_id": "t1" if key == "a" else "t2",
                      "engine_id": "content_intelligence", "capability": "research",
                      "estimated_tokens": 1500}
                for key, status in self.statuses.items()
            }},
            task_ids=self.task_ids,
            version=self.version,
        )

    async def update_agent_status(self, *, agent_id, status, reason, **kwargs):
        self.agent_status_calls.append({
            "agent_id": agent_id,
            "status": status,
            "reason": reason,
            **kwargs,
        })
        self.statuses[agent_id] = status

    async def execute_agent(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(status="completed", summary="evidence", confidence=0.8,
                              evidence=[{"ref": "e"}], limitations=[])


@pytest.mark.asyncio
async def test_worker_loop_runs_only_persisted_spawned_agents_and_is_advisory():
    runtime = FakeRuntime()
    result = await run_spawned_wave(
        runtime, mission_id="m", workspace_id="w", agent_ids=["a", "b"],
        objectives={"a": "inspect", "b": "compare"},
        idempotency_prefix="worker-run-01", correlation_id="correlation-01",
    )
    assert result["status"] == "completed"
    assert len(runtime.calls) == 2
    assert result["authority"] == "advisory_only"
    assert result["external_actions_permitted"] is False
    assert result["task_approval_or_verification_performed"] is False


@pytest.mark.asyncio
async def test_worker_loop_allows_completed_agent_to_reach_durable_replay_check():
    runtime = FakeRuntime({"a": "completed"}, replay=True)
    result = await run_spawned_wave(
        runtime, mission_id="m-replay", workspace_id="w", agent_ids=["a"],
        objectives={"a": "inspect"}, idempotency_prefix="worker-run-01",
        correlation_id="correlation-01",
    )
    assert result["replayed"] is True
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_worker_loop_rejects_missing_objective_and_over_capacity():
    runtime = FakeRuntime()
    with pytest.raises(MissionTransitionRejected, match="objectives_must_match_selected_agents"):
        await run_spawned_wave(
            runtime, mission_id="m", workspace_id="w", agent_ids=["a"],
            objectives={}, idempotency_prefix="worker-run-01",
            correlation_id="correlation-01",
        )
    with pytest.raises(MissionTransitionRejected, match="objective_required_per_agent"):
        await run_spawned_wave(
            runtime, mission_id="m", workspace_id="w", agent_ids=["a"],
            objectives={"a": ""}, idempotency_prefix="worker-run-01",
            correlation_id="correlation-01",
        )
    with pytest.raises(MissionTransitionRejected, match="agent_count_out_of_range"):
        await run_spawned_wave(
            runtime, mission_id="m", workspace_id="w", agent_ids=["a", "b", "c", "d", "e"],
            objectives={key: "inspect" for key in ["a", "b", "c", "d", "e"]},
            idempotency_prefix="worker-run-01", correlation_id="correlation-01",
        )


@pytest.mark.asyncio
async def test_worker_loop_rejects_duplicate_agent_ids_before_execution():
    runtime = FakeRuntime()
    with pytest.raises(MissionTransitionRejected, match="duplicate_agent_ids"):
        await run_spawned_wave(
            runtime, mission_id="m", workspace_id="w", agent_ids=["a", "a"],
            objectives={"a": "inspect"}, idempotency_prefix="worker-run-01",
            correlation_id="correlation-01",
        )
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_worker_loop_requires_exact_objective_and_input_scope():
    runtime = FakeRuntime()
    with pytest.raises(MissionTransitionRejected, match="objectives_must_match"):
        await run_spawned_wave(
            runtime, mission_id="m", workspace_id="w", agent_ids=["a"],
            objectives={"a": "inspect", "b": "extra"}, idempotency_prefix="worker-run-01",
            correlation_id="correlation-01",
        )
    with pytest.raises(MissionTransitionRejected, match="inputs_outside_selected"):
        await run_spawned_wave(
            runtime, mission_id="m", workspace_id="w", agent_ids=["a"],
            objectives={"a": "inspect"}, inputs_by_agent={"b": {"x": 1}},
            idempotency_prefix="worker-run-01", correlation_id="correlation-01",
        )
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_worker_loop_rejects_overlapping_wave_for_same_mission():
    runtime = FakeRuntime()
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_execute(**kwargs):
        runtime.calls.append(kwargs)
        started.set()
        await release.wait()
        return SimpleNamespace(status="completed", summary="evidence", confidence=0.8,
                              evidence=[{"ref": "e"}], limitations=[])

    runtime.execute_agent = slow_execute
    first = asyncio.create_task(run_spawned_wave(
        runtime, mission_id="concurrent-m", workspace_id="w", agent_ids=["a"],
        objectives={"a": "inspect"}, idempotency_prefix="worker-run-first",
        correlation_id="correlation-01",
    ))
    await started.wait()
    with pytest.raises(MissionTransitionRejected, match="already_running"):
        await run_spawned_wave(
            runtime, mission_id="concurrent-m", workspace_id="w", agent_ids=["b"],
            objectives={"b": "inspect"}, idempotency_prefix="worker-run-second",
            correlation_id="correlation-02",
        )
    release.set()
    result = await first
    assert result["status"] == "completed"



@pytest.mark.asyncio
async def test_worker_loop_replay_never_redispatches_agents():
    runtime = FakeRuntime(replay=True)
    result = await run_spawned_wave(
        runtime, mission_id="m-replay", workspace_id="w", agent_ids=["a"],
        objectives={"a": "inspect"}, idempotency_prefix="worker-run-replay",
        correlation_id="correlation-replay",
    )
    assert result["replayed"] is True
    assert result["wave_id"] == "wave-1"
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_worker_loop_holds_new_wave_before_admission_when_dependency_is_not_ready():
    runtime = FakeRuntime()
    runtime.blocked_dependencies = {"t1"}
    with pytest.raises(
        MissionTransitionRejected,
        match="worker_wave_dependency_not_ready:mission_dependency_not_completed",
    ):
        await run_spawned_wave(
            runtime, mission_id="m-blocked", workspace_id="w", agent_ids=["a"],
            objectives={"a": "inspect"}, idempotency_prefix="worker-run-blocked",
            correlation_id="correlation-blocked",
        )
    assert runtime.store.admissions == []
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_worker_loop_replay_returns_persisted_results():
    runtime = FakeRuntime(replay=True)
    runtime.blocked_dependencies = {"t1"}
    runtime.store.wave_detail = {
        "status": "completed",
        "result_summary": {
            "results": [{
                "agent_id": "a",
                "status": "completed",
                "summary": "Persisted advisory result.",
            }],
            "mission_version": 7,
        },
    }
    result = await run_spawned_wave(
        runtime, mission_id="m-replay", workspace_id="w", agent_ids=["a"],
        objectives={"a": "inspect"}, idempotency_prefix="worker-run-replay",
        correlation_id="correlation-replay",
    )
    assert result["replayed"] is True
    assert result["status"] == "completed"
    assert result["mission_version"] == 7
    assert result["results"][0]["summary"] == "Persisted advisory result."
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_worker_loop_requires_durable_agent_claim():
    runtime = FakeRuntime(claim=False)
    result = await run_spawned_wave(
        runtime, mission_id="m-claim", workspace_id="w", agent_ids=["a"],
        objectives={"a": "inspect"}, idempotency_prefix="worker-run-claim",
        correlation_id="correlation-claim",
    )
    assert runtime.calls == []
    assert result["results"][0]["status"] == "not_started"


@pytest.mark.asyncio
async def test_worker_loop_timeout_is_persisted_as_unknown():
    runtime = FakeRuntime()

    async def timeout_execute(**kwargs):
        runtime.calls.append(kwargs)
        raise asyncio.TimeoutError()

    runtime.execute_agent = timeout_execute
    result = await run_spawned_wave(
        runtime, mission_id="m-timeout", workspace_id="w", agent_ids=["a"],
        objectives={"a": "inspect"}, idempotency_prefix="worker-run-timeout",
        correlation_id="correlation-timeout",
    )
    assert runtime.store.agent_results["a"] == "outcome_unknown"
    assert result["status"] == "needs_reconciliation"


@pytest.mark.asyncio
async def test_skill_deadline_skip_terminalizes_mission_agent_before_any_adapter_call():
    runtime = FakeRuntime()
    steps = {
        "a": SimpleNamespace(
            step_id="step-a",
            skill_id="kdo.skill.test.fast",
            skill_version="1.0.0",
            depends_on=(),
            timeout_seconds=0.01,
        ),
        "b": SimpleNamespace(
            step_id="step-b",
            skill_id="kdo.skill.test.slow",
            skill_version="1.0.0",
            depends_on=("step-a",),
            timeout_seconds=10.0,
        ),
    }
    plan = SimpleNamespace(
        execution_guard=object(),
        groups=(("a",), ("b",)),
        step_by_agent=steps,
    )

    result = await run_spawned_wave(
        runtime,
        mission_id="m-preinvoke-skip",
        workspace_id="w",
        agent_ids=["a", "b"],
        objectives={"a": "inspect", "b": "draft"},
        idempotency_prefix="worker-run-preinvoke-skip",
        correlation_id="correlation-preinvoke-skip",
        timeout_seconds=0.2,
        skill_wave_plan=plan,
    )

    assert [item["agent_id"] for item in runtime.calls] == ["a"]
    assert runtime.statuses["a"] == "spawned"
    assert runtime.statuses["b"] == "failed"
    assert runtime.store.agent_results["b"] == "failed"
    assert runtime.agent_status_calls == [{
        "agent_id": "b",
        "status": "failed",
        "reason": "wave_deadline_exhausted",
        "mission_id": "m-preinvoke-skip",
        "workspace_id": "w",
        "idempotency_key": runtime.agent_status_calls[0]["idempotency_key"],
        "correlation_id": "correlation-preinvoke-skip",
        "director_id": "director",
    }]
    assert runtime.agent_status_calls[0]["idempotency_key"].startswith("wave:wave-1:")
    assert runtime.agent_status_calls[0]["idempotency_key"].endswith(":not-started")
    assert result["results"][1]["adapter_invoked"] is False
