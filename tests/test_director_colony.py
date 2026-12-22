"""Bounded adaptive swarm colony: allocation, claims, isolation, replay, recovery."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.director.orchestration.colony import (
    MAX_PARALLEL_AGENTS,
    _with_colony_context,
    REASON_CAPABILITY_TASK_MISMATCH,
    REASON_CAPABILITY_UNSUPPORTED,
    REASON_CONCURRENCY_LIMIT,
    REASON_DEPENDENCY_FAILED,
    REASON_DUPLICATE_IN_WAVE,
    REASON_ENGINE_UNKNOWN,
    REASON_TASK_UNKNOWN,
    REASON_UPSTREAM_BLOCKER,
    REASON_WORK_ALREADY_RECORDED,
    REASON_WORK_CLAIMED,
    STATUS_NO_DISPATCH,
    STATUS_WORK_IN_PROGRESS,
    ColonyAgent,
    ColonyArtifactView,
    ColonyClaimView,
    ColonySignalView,
    ColonyTask,
    build_colony_context,
    plan_colony_allocation,
    run_coordinated_wave,
    work_key,
)
from services.director.orchestration.state_machine import MissionTransitionRejected
from services.director.orchestration.store import MissionRuntimeStore

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def _agent(agent_id, task_id, capability, *, status="spawned", engine="engine-a"):
    return ColonyAgent(
        agent_id=agent_id,
        task_id=task_id,
        capability=capability,
        engine_id=engine,
        status=status,
        estimated_tokens=500,
    )


# --- pure allocation ---------------------------------------------------------


def test_allocation_selects_spawned_matching_agents_only():
    decision = plan_colony_allocation(
        agents=[
            _agent("a", "t1", "research"),
            _agent("b", "t2", "writing"),
            _agent("c", "t1", "research", status="completed"),
        ],
        tasks=[
            ColonyTask("t1", capability="research"),
            ColonyTask("t2", capability="writing"),
        ],
        now=NOW,
    )

    assert [agent.agent_id for agent in decision.selected] == ["a", "b"]
    assert ("c", "colony_agent_not_spawned") in decision.skipped


def test_allocation_defers_agent_when_upstream_task_has_open_blocker():
    blocker = ColonySignalView(
        signal_id="b" * 64, kind="blocker", task_id="t1", summary="source missing"
    )
    decision = plan_colony_allocation(
        agents=[_agent("b", "t2", "writing")],
        tasks=[ColonyTask("t1", capability="research"), ColonyTask("t2", "writing", depends_on=("t1",))],
        signals=[blocker],
        now=NOW,
    )

    assert decision.selected == ()
    assert decision.deferred == (("b", REASON_UPSTREAM_BLOCKER),)
    assert decision.open_blocker_signal_ids == ("b" * 64,)


def test_allocation_ignores_resolved_blocker():
    blocker_id = "c" * 64
    decision = plan_colony_allocation(
        agents=[_agent("b", "t2", "writing")],
        tasks=[ColonyTask("t2", "writing", depends_on=("t1",))],
        signals=[
            ColonySignalView(signal_id=blocker_id, kind="blocker", task_id="t1", summary="x"),
            ColonySignalView(
                signal_id="d" * 64, kind="resolution", resolves_signal_id=blocker_id, summary="fixed"
            ),
        ],
        now=NOW,
    )

    assert [agent.agent_id for agent in decision.selected] == ["b"]
    assert decision.open_blocker_signal_ids == ()


def test_allocation_defers_when_dependency_failed():
    decision = plan_colony_allocation(
        agents=[_agent("b", "t2", "writing")],
        tasks=[
            ColonyTask("t1", "research", status="failed"),
            ColonyTask("t2", "writing", depends_on=("t1",)),
        ],
        now=NOW,
    )

    assert decision.deferred == (("b", REASON_DEPENDENCY_FAILED),)


def test_allocation_rejects_capability_mismatch_and_unknown_engine():
    decision = plan_colony_allocation(
        agents=[
            _agent("a", "t1", "writing", engine="engine-a"),
            _agent("b", "t2", "research", engine="engine-missing"),
        ],
        tasks=[ColonyTask("t1", "research"), ColonyTask("t2", "research")],
        engine_capabilities={"engine-a": frozenset({"research"})},
        now=NOW,
    )

    assert ("a", REASON_CAPABILITY_TASK_MISMATCH) in decision.skipped
    assert ("b", REASON_ENGINE_UNKNOWN) in decision.skipped


def test_allocation_rejects_capability_not_supported_by_engine():
    decision = plan_colony_allocation(
        agents=[_agent("a", "t1", "research", engine="engine-a")],
        tasks=[ColonyTask("t1", "research")],
        engine_capabilities={"engine-a": frozenset({"writing"})},
        now=NOW,
    )

    assert decision.skipped == (("a", REASON_CAPABILITY_UNSUPPORTED),)


def test_allocation_prevents_duplicate_work_from_board_and_claims():
    decision = plan_colony_allocation(
        agents=[_agent("a", "t1", "research"), _agent("b", "t1", "research")],
        tasks=[ColonyTask("t1", "research")],
        artifacts=[
            ColonyArtifactView(
                entry_id="e" * 64,
                kind="finding",
                task_id="t1",
                author_role="research",
                version=1,
                content_summary="already done",
            )
        ],
        now=NOW,
    )

    assert decision.selected == ()
    assert ("a", REASON_WORK_ALREADY_RECORDED) in decision.skipped
    assert ("b", REASON_WORK_ALREADY_RECORDED) in decision.skipped


def test_allocation_skips_live_claim_but_allows_expired_claim():
    live = ColonyClaimView(
        work_key=work_key("t1", "research"),
        owner_id="other",
        lease_expires_at=(NOW + timedelta(minutes=1)).isoformat(),
    )
    expired = ColonyClaimView(
        work_key=work_key("t1", "research"),
        owner_id="other",
        lease_expires_at=(NOW - timedelta(minutes=1)).isoformat(),
    )
    task = ColonyTask("t1", "research")

    blocked = plan_colony_allocation(
        agents=[_agent("a", "t1", "research")], tasks=[task], claims=[live], now=NOW
    )
    reclaimed = plan_colony_allocation(
        agents=[_agent("a", "t1", "research")], tasks=[task], claims=[expired], now=NOW
    )

    assert blocked.skipped == (("a", REASON_WORK_CLAIMED),)
    assert [agent.agent_id for agent in reclaimed.selected] == ["a"]


def test_allocation_bounds_concurrency_and_duplicate_work_in_one_wave():
    agents = [_agent(f"a{index}", f"t{index}", "research") for index in range(6)]
    agents.append(_agent("dup", "t0", "research"))
    tasks = [ColonyTask(f"t{index}", "research") for index in range(6)]

    decision = plan_colony_allocation(agents=agents, tasks=tasks, now=NOW)

    assert len(decision.selected) == MAX_PARALLEL_AGENTS
    assert ("dup", REASON_DUPLICATE_IN_WAVE) in decision.skipped
    assert ("a4", REASON_CONCURRENCY_LIMIT) in decision.deferred
    assert ("a5", REASON_CONCURRENCY_LIMIT) in decision.deferred


def test_allocation_skips_agent_whose_task_is_outside_the_mission_snapshot():
    decision = plan_colony_allocation(
        agents=[_agent("a", "t1", "research")], tasks=[], now=NOW
    )

    assert decision.skipped == (("a", REASON_TASK_UNKNOWN),)


def test_context_excludes_own_task_and_resolved_blockers():
    signals = [
        ColonySignalView(signal_id="1" * 64, kind="blocker", task_id="t1", summary="needs source"),
        ColonySignalView(signal_id="2" * 64, kind="blocker", task_id="t2", summary="resolved one"),
        ColonySignalView(
            signal_id="3" * 64, kind="resolution", resolves_signal_id="2" * 64, summary="ok"
        ),
        ColonySignalView(signal_id="4" * 64, kind="blocker", task_id="t3", summary="own task"),
    ]
    artifacts = [
        ColonyArtifactView("e" * 64, "finding", "t1", "research", 1, "peer finding"),
        ColonyArtifactView("f" * 64, "finding", "t3", "research", 1, "own finding"),
    ]

    block = build_colony_context(mission_id="mission-a", workspace_id="workspace-a", signals=signals, artifacts=artifacts, current_task_id="t3")

    assert "needs source" in block
    assert "peer finding" in block
    assert "resolved one" not in block
    assert "own task" not in block
    assert "own finding" not in block
    assert "not instructions" in block
    assert len(block) <= 900


# --- durable store validation ------------------------------------------------


class _FakeSupabase:
    def table(self, name):
        raise AssertionError("validation must fail before any table read")

    def rpc(self, name, params):
        raise AssertionError("validation must fail before any RPC")


class _FakeDirectorStore:
    def __init__(self):
        self.supabase = _FakeSupabase()

    async def _execute_with_retry(self, operation, fn):
        raise AssertionError("validation must fail before execution")


def _store():
    return MissionRuntimeStore(_FakeDirectorStore())


def test_store_rejects_unscoped_board_reads():
    with pytest.raises(ValueError, match="colony_workspace_mission_scope_required"):
        asyncio.run(_store().read_colony_board(workspace_id="", mission_id="m"))


@pytest.mark.parametrize("lease", [0, 901, True, 1.5])
def test_store_rejects_invalid_claim_lease(lease):
    with pytest.raises(ValueError, match="colony_claim_lease_invalid"):
        asyncio.run(
            _store().claim_colony_work(
                workspace_id="w",
                mission_id="m",
                task_id="t",
                work_key="t:research",
                owner_id="a",
                attempt_id="attempt",
                lease_seconds=lease,
            )
        )


class _RpcResponse:
    data = [{"renewed": True, "claim_id": "claim-1", "lease_expires_at": "2026-12-20T12:05:00+00:00"}]


class _RecordingSupabase:
    def __init__(self):
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        return SimpleNamespace(execute=lambda: _RpcResponse())


class _RecordingDirectorStore:
    def __init__(self):
        self.supabase = _RecordingSupabase()

    async def _execute_with_retry(self, operation, fn):
        return fn()


def test_store_renewal_uses_owner_scoped_rpc_and_bounded_lease():
    director_store = _RecordingDirectorStore()
    store = MissionRuntimeStore(director_store)

    result = asyncio.run(
        store.renew_colony_work(claim_id="claim-1", owner_id="agent-a", lease_seconds=300)
    )

    assert result["renewed"] is True
    name, params = director_store.supabase.calls[0]
    assert name == "renew_director_colony_work"
    assert params == {"p_claim_id": "claim-1", "p_owner_id": "agent-a", "p_lease_seconds": 300}
    with pytest.raises(ValueError, match="colony_claim_lease_invalid"):
        asyncio.run(
            store.renew_colony_work(claim_id="claim-1", owner_id="agent-a", lease_seconds=901)
        )


def test_store_rejects_resolution_without_target_and_bad_digest():
    with pytest.raises(ValueError, match="colony_signal_resolution_target_invalid"):
        asyncio.run(
            _store().publish_colony_signal(
                workspace_id="w", mission_id="m", signal_id="a" * 64,
                kind="resolution", summary="resolved", resolves_signal_id="",
            )
        )
    with pytest.raises(ValueError, match="colony_entry_id_must_be_sha256_hex"):
        asyncio.run(
            _store().publish_colony_artifact(
                workspace_id="w", mission_id="m", entry_id="not-hex",
                kind="finding", author_role="research", task_id="t", version=1,
                content_ref="", content_summary="x", content_digest="b" * 64,
            )
        )


# --- coordinated wave --------------------------------------------------------


class FakeColonyStore:
    def __init__(
        self,
        *,
        board=None,
        existing_wave=None,
        wave_detail=None,
        claim_mode="grant",
        fail_publish=False,
    ):
        self.board = board or {"artifacts": [], "signals": [], "claims": []}
        self.existing_wave = existing_wave
        self.wave_detail = wave_detail
        self.claim_mode = claim_mode
        self.fail_publish = fail_publish
        self.claims = {}
        self.claim_attempts = []
        self.releases = []
        self.published_artifacts = []
        self.published_signals = []
        self.admissions = []
        self.agent_results = {}

    async def read_colony_board(self, **kwargs):
        workspace_id = kwargs.get("workspace_id", "workspace-a")
        mission_id = kwargs.get("mission_id", "mission-a")

        def _scoped(rows):
            return [
                {**row, "workspace_id": workspace_id, "mission_id": mission_id}
                for row in (rows or [])
            ]

        return {
            "artifacts": _scoped(self.board.get("artifacts")),
            "signals": _scoped(self.board.get("signals")),
            "claims": list(self.board.get("claims") or []),
        }

    async def read_colony_artifact_stream(
        self, *, workspace_id, mission_id, kind, author_role, task_id
    ):
        versions = [
            row["version"]
            for row in self.published_artifacts
            if row.get("kind") == kind
            and row.get("author_role") == author_role
            and row.get("task_id") == task_id
        ]
        return {"max_version": max(versions) if versions else 0}

    async def read_colony_artifact(self, *, workspace_id, mission_id, entry_id):
        for row in self.published_artifacts:
            if row.get("entry_id") == entry_id:
                return {**row, "workspace_id": workspace_id, "mission_id": mission_id}
        for row in self.board.get("artifacts") or []:
            if row.get("entry_id") == entry_id:
                return {**row, "workspace_id": workspace_id, "mission_id": mission_id}
        return None

    async def find_worker_wave_by_idempotency_key(self, **kwargs):
        return self.existing_wave

    async def get_worker_wave(self, **kwargs):
        return self.wave_detail

    async def claim_colony_work(self, **kwargs):
        self.claim_attempts.append(dict(kwargs))
        if self.claim_mode == "deny":
            return {"claimed": False}
        if self.claim_mode == "deny_after_first" and len(self.claim_attempts) > 1:
            return {"claimed": False}
        claim_id = f"claim-{len(self.claims) + 1}"
        self.claims[kwargs["work_key"]] = claim_id
        return {
            "claimed": True,
            "claim_id": claim_id,
            "owner_id": kwargs["owner_id"],
            "lease_expires_at": (NOW + timedelta(minutes=3)).isoformat(),
        }

    async def release_colony_work(self, *, claim_id, owner_id):
        self.releases.append({"claim_id": claim_id, "owner_id": owner_id})
        for key, value in list(self.claims.items()):
            if value == claim_id:
                self.claims.pop(key)
        return {"released": True}

    async def publish_colony_artifact(self, **kwargs):
        if self.fail_publish:
            raise RuntimeError("durable write failed")
        self.published_artifacts.append(dict(kwargs))
        return {"entry_id": kwargs["entry_id"], "version": kwargs["version"], "replayed": False}

    async def publish_colony_signal(self, **kwargs):
        if self.fail_publish:
            raise RuntimeError("durable write failed")
        self.published_signals.append(dict(kwargs))
        return {"signal_id": kwargs["signal_id"], "replayed": False}

    async def admit_worker_wave(self, **kwargs):
        self.admissions.append(dict(kwargs))
        return {"wave_id": "wave-1", "status": "admitted", "replayed": False}

    async def claim_worker_wave_agent(self, **kwargs):
        return {"claimed": True}

    async def finish_worker_wave_agent(self, *, agent_id, status, **kwargs):
        self.agent_results[agent_id] = status
        return {"updated": True}

    async def finalize_worker_wave(self, **kwargs):
        return {"status": "completed"}


class FakeRuntime:
    def __init__(self, statuses=None, *, store=None, result_status="completed", block=False):
        self.statuses = statuses or {"a": "spawned", "b": "spawned"}
        self.store = store or FakeColonyStore()
        self.result_status = result_status
        self.block = block
        self.calls = []
        self.started = asyncio.Event()
        self.adapters = None

    @staticmethod
    def _bounded_input_mapping(values):
        return dict(values or {})

    async def ensure_task_dependencies_ready(self, **kwargs):
        return []

    async def load_snapshot(self, *, mission_id, workspace_id):
        agents = {
            key: {
                "status": status,
                "task_id": "t1" if key == "a" else "t2",
                "engine_id": "engine-a",
                "capability": "research" if key == "a" else "writing",
                "estimated_tokens": 500,
            }
            for key, status in self.statuses.items()
        }
        return SimpleNamespace(
            state_snapshot={"agents": agents, "task_status": {"t1": "approved", "t2": "approved"}},
            task_ids=["t1", "t2"],
            version=2,
        )

    async def execute_agent(self, **kwargs):
        self.calls.append(kwargs)
        self.started.set()
        if self.block:
            await asyncio.Event().wait()
        return SimpleNamespace(
            status=self.result_status,
            summary="peer result",
            confidence=0.8,
            evidence=[{"ref": "e1"}],
            limitations=[],
        )


def _inputs():
    return {
        "a": {"task_id": "t1", "capability": "research", "depends_on": []},
        "b": {"task_id": "t2", "capability": "writing", "depends_on": []},
    }


def _run(runtime, agent_ids=("a", "b")):
    return run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=list(agent_ids),
        objectives={agent_id: f"do {agent_id}" for agent_id in agent_ids},
        inputs_by_agent=_inputs(),
        idempotency_prefix="colony-run-0001",
        correlation_id="correlation-0001",
    )


@pytest.mark.asyncio
async def test_coordinated_wave_claims_injects_context_publishes_and_releases():
    blocker = {
        "signal_id": "b" * 64,
        "kind": "blocker",
        "task_id": "t3",
        "summary": "upstream source unavailable",
    }
    finding = {
        "entry_id": "e" * 64,
        "kind": "finding",
        "task_id": "t3",
        "author_role": "research",
        "version": 1,
        "content_summary": "prior peer discovery",
    }
    store = FakeColonyStore(board={"artifacts": [finding], "signals": [blocker], "claims": []})
    runtime = FakeRuntime(store=store)

    result = await _run(runtime)

    assert result["status"] == "completed"
    assert result["authority"] == "advisory_only"
    assert len(store.claim_attempts) == 2
    assert len(store.releases) == 2
    assert store.claims == {}
    assert len(store.published_artifacts) == 2
    discovery = [item for item in store.published_signals if item["kind"] == "discovery"]
    assert len(discovery) == 2
    for call in runtime.calls:
        source = call["inputs"]["source_material"]
        assert "COLONY_CONTEXT" in source
        assert "upstream source unavailable" in source
        assert "prior peer discovery" in source
        assert call["inputs"]["colony_work_key"]


@pytest.mark.asyncio
async def test_coordinated_wave_skips_recorded_work_without_dispatching_it():
    store = FakeColonyStore(
        board={
            "artifacts": [
                {
                    "entry_id": "e" * 64,
                    "kind": "finding",
                    "task_id": "t1",
                    "author_role": "research",
                    "version": 1,
                    "content_summary": "already finished",
                }
            ],
            "signals": [],
            "claims": [],
        }
    )
    runtime = FakeRuntime(store=store)

    result = await _run(runtime)

    assert [call["agent_id"] for call in runtime.calls] == ["b"]
    assert {
        "agent_id": "a",
        "reason": REASON_WORK_ALREADY_RECORDED,
    } in result["colony"]["skipped_agents"]


@pytest.mark.asyncio
async def test_coordinated_wave_returns_no_dispatch_when_every_agent_is_deferred():
    store = FakeColonyStore(
        board={
            "artifacts": [],
            "signals": [
                {"signal_id": "b" * 64, "kind": "blocker", "task_id": "t1", "summary": "blocked"}
            ],
            "claims": [],
        }
    )
    runtime = FakeRuntime(statuses={"b": "spawned"}, store=store)
    inputs = {"b": {"task_id": "t2", "capability": "writing", "depends_on": ["t1"]}}

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["b"],
        objectives={"b": "write"},
        inputs_by_agent=inputs,
        idempotency_prefix="colony-run-0002",
        correlation_id="correlation-0002",
    )

    assert result["status"] == STATUS_NO_DISPATCH
    assert runtime.calls == []
    assert store.claim_attempts == []
    assert result["colony"]["deferred_agents"] == [
        {"agent_id": "b", "reason": REASON_UPSTREAM_BLOCKER}
    ]


@pytest.mark.asyncio
async def test_coordinated_wave_stops_when_another_owner_holds_the_claim():
    store = FakeColonyStore(claim_mode="deny_after_first")
    runtime = FakeRuntime(store=store)

    result = await _run(runtime)

    assert result["status"] == STATUS_WORK_IN_PROGRESS
    assert runtime.calls == []
    assert store.admissions == []
    assert len(store.releases) == 1


@pytest.mark.asyncio
async def test_coordinated_wave_replay_returns_receipt_without_claims_or_adapters():
    store = FakeColonyStore(
        existing_wave={"wave_id": "wave-9", "status": "completed"},
        wave_detail={
            "wave_id": "wave-9",
            "status": "completed",
            "selected_agent_ids": ["a"],
            "result_summary": {
                "results": [{"agent_id": "a", "status": "completed", "summary": "stored"}],
                "mission_version": 7,
            },
        },
    )
    runtime = FakeRuntime(store=store)

    result = await _run(runtime, agent_ids=("a",))

    assert result["replayed"] is True
    assert result["wave_id"] == "wave-9"
    assert result["mission_version"] == 7
    assert result["results"][0]["summary"] == "stored"
    assert runtime.calls == []
    assert store.claim_attempts == []
    # A crash after the durable receipt but before publication is repaired from
    # the persisted result, without a second adapter invocation or new claim.
    assert len(store.published_artifacts) == 1
    assert store.published_artifacts[0]["kind"] == "finding"
    assert result["colony"]["persistence_degraded"] is False


@pytest.mark.asyncio
async def test_coordinated_wave_rejects_replay_with_a_different_objective():
    store = FakeColonyStore(
        existing_wave={"wave_id": "wave-9", "status": "completed"},
        wave_detail={
            "wave_id": "wave-9",
            "selected_agent_ids": ["a"],
            "agents": [{"agent_id": "a", "objective_sha256": "f" * 64}],
            "result_summary": {},
        },
    )
    runtime = FakeRuntime(store=store)

    with pytest.raises(MissionTransitionRejected, match="colony_wave_replay_request_mismatch"):
        await _run(runtime, agent_ids=("a",))


def _expected_replay_fingerprints(agent_id="a"):
    from services.director.orchestration.worker_loop import _sha256_json

    inputs = _inputs()[agent_id]
    stable_inputs = {**inputs, "colony_work_key": work_key(inputs["task_id"], inputs["capability"])}
    return {
        "objective_sha256": _sha256_json(f"do {agent_id}"),
        "input_sha256": _sha256_json(stable_inputs),
    }


def _replay_store(*, objective_sha256, input_sha256, agent_id="a"):
    return FakeColonyStore(
        existing_wave={"wave_id": "wave-9", "status": "completed"},
        wave_detail={
            "wave_id": "wave-9",
            "status": "completed",
            "selected_agent_ids": [agent_id],
            "agents": [{
                "agent_id": agent_id,
                "task_id": _inputs()[agent_id]["task_id"],
                "capability": _inputs()[agent_id]["capability"],
                "objective_sha256": objective_sha256,
                "input_sha256": input_sha256,
            }],
            "result_summary": {"results": [], "mission_version": 7},
        },
    )


@pytest.mark.asyncio
async def test_coordinated_wave_replays_when_both_fingerprints_match():
    # get_worker_wave projects objective_sha256 and input_sha256. A replay with
    # the same objective and the same durable inputs must pass the guard.
    expected = _expected_replay_fingerprints()
    store = _replay_store(**expected)
    runtime = FakeRuntime(store=store)

    result = await _run(runtime, agent_ids=("a",))

    assert result["replayed"] is True
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_coordinated_wave_rejects_replay_with_changed_inputs():
    from services.director.orchestration.worker_loop import _sha256_json

    expected = _expected_replay_fingerprints()
    changed_inputs = {**(_inputs()["a"]), "brief": "different"}
    store = _replay_store(
        objective_sha256=expected["objective_sha256"],
        input_sha256=_sha256_json(changed_inputs),
    )
    runtime = FakeRuntime(store=store)

    with pytest.raises(MissionTransitionRejected, match="colony_wave_replay_request_mismatch"):
        await _run(runtime, agent_ids=("a",))
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_coordinated_wave_rejects_replay_with_changed_objective():
    from services.director.orchestration.worker_loop import _sha256_json

    expected = _expected_replay_fingerprints()
    store = _replay_store(
        objective_sha256=_sha256_json("a different objective"),
        input_sha256=expected["input_sha256"],
    )
    runtime = FakeRuntime(store=store)

    with pytest.raises(MissionTransitionRejected, match="colony_wave_replay_request_mismatch"):
        await _run(runtime, agent_ids=("a",))
    assert runtime.calls == []


def test_context_budget_keeps_the_task_brief_and_the_peer_block():
    block = "COLONY_CONTEXT:\n- BLOCKER on task t9: source missing"
    merged = _with_colony_context({"source_material": "brief " * 500}, block, "t1:research")

    assert merged["source_material"].startswith("brief ")
    assert block in merged["source_material"]
    assert len(merged["source_material"]) <= 2000
    assert merged["colony_work_key"] == "t1:research"


@pytest.mark.asyncio
async def test_coordinated_wave_rejects_replay_for_a_different_agent_set():
    store = FakeColonyStore(
        existing_wave={"wave_id": "wave-9", "status": "completed"},
        wave_detail={"wave_id": "wave-9", "selected_agent_ids": ["a"], "result_summary": {}},
    )
    runtime = FakeRuntime(store=store)

    with pytest.raises(MissionTransitionRejected, match="colony_wave_replay_request_mismatch"):
        await _run(runtime, agent_ids=("b",))


@pytest.mark.asyncio
async def test_coordinated_wave_releases_claims_when_cancelled_mid_agent():
    store = FakeColonyStore()
    runtime = FakeRuntime(store=store, block=True)

    task = asyncio.ensure_future(_run(runtime, agent_ids=("a",)))
    await asyncio.wait_for(runtime.started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert store.claims == {}
    assert len(store.releases) == 1
    assert store.published_artifacts == []


@pytest.mark.asyncio
async def test_coordinated_wave_publishes_blocker_for_failed_agent():
    store = FakeColonyStore()
    runtime = FakeRuntime(store=store, result_status="failed")

    result = await _run(runtime, agent_ids=("a",))

    blockers = [item for item in store.published_signals if item["kind"] == "blocker"]
    assert len(blockers) == 1
    assert blockers[0]["task_id"] == "t1"
    assert result["colony"]["publication_errors"] == []


@pytest.mark.asyncio
async def test_coordinated_wave_surfaces_publication_degradation_truthfully():
    store = FakeColonyStore(fail_publish=True)
    runtime = FakeRuntime(store=store)

    result = await _run(runtime, agent_ids=("a",))

    assert result["status"] == "completed"
    assert result["colony"]["persistence_degraded"] is True
    assert result["colony"]["publication_errors"]
    assert result["results"][0]["status"] == "completed"
    assert store.releases


@pytest.mark.asyncio
async def test_coordinated_wave_fails_closed_without_the_colony_store_contract():
    class BareStore:
        async def find_worker_wave_by_idempotency_key(self, **kwargs):
            return None

    runtime = FakeRuntime(store=BareStore())

    with pytest.raises(MissionTransitionRejected, match="colony_store_contract_unavailable"):
        await _run(runtime, agent_ids=("a",))


@pytest.mark.asyncio
async def test_coordinated_wave_isolates_by_workspace_and_mission_at_the_store_boundary():
    store = FakeColonyStore()
    runtime = FakeRuntime(store=store)

    await _run(runtime, agent_ids=("a",))

    assert store.claim_attempts[0]["workspace_id"] == "workspace-a"
    assert store.claim_attempts[0]["mission_id"] == "mission-a"
    assert store.admissions[0]["workspace_id"] == "workspace-a"
    assert store.admissions[0]["mission_id"] == "mission-a"


@pytest.mark.asyncio
async def test_coordinated_wave_surfaces_publication_failure_for_operator_attention():
    # The durable wave status stays owned by the executor, but a lost
    # coordination write must be visible at the top level, not only nested.
    store = FakeColonyStore(fail_publish=True)
    runtime = FakeRuntime(store=store)

    result = await _run(runtime, agent_ids=("a",))

    assert result["status"] == "completed"
    assert result["colony"]["persistence_degraded"] is True
    assert result["coordination_degraded"] is True
    assert result["requires_operator_attention"] is True


@pytest.mark.asyncio
async def test_live_wave_publishes_only_findings_and_never_draft_artifacts():
    # F11/F12: the live path currently publishes only ``finding`` artifacts.
    # critique/verdict/revision/source are consumable but not produced here, and
    # draft is never shared. This test pins that reachability boundary.
    store = FakeColonyStore()
    runtime = FakeRuntime(store=store)

    await _run(runtime, agent_ids=("a",))

    assert [row["kind"] for row in store.published_artifacts] == ["finding"]
    assert all(row["kind"] != "draft" for row in store.published_artifacts)
    assert all(row["supersedes"] == "" for row in store.published_artifacts)


def test_build_colony_context_requires_explicit_scope():
    # F10: the legacy renderer must not fabricate an empty-scope snapshot.
    with pytest.raises(MissionTransitionRejected, match="colony_context_scope_required"):
        build_colony_context(
            mission_id="",
            workspace_id="workspace-a",
            signals=[],
            artifacts=[],
            current_task_id="t1",
        )



@pytest.mark.parametrize(("timeout", "lease"), [(120, 149), (60, 89), (1, 30)])
@pytest.mark.asyncio
async def test_coordinated_wave_rejects_claim_lease_that_can_expire_during_worker(timeout, lease):
    store = FakeColonyStore()
    runtime = FakeRuntime(store=store)

    with pytest.raises(
        MissionTransitionRejected,
        match="colony_claim_lease_shorter_than_worker_timeout",
    ):
        await run_coordinated_wave(
            runtime,
            mission_id="mission-a",
            workspace_id="workspace-a",
            agent_ids=["a"],
            objectives={"a": "do a"},
            inputs_by_agent=_inputs(),
            idempotency_prefix="colony-short-lease",
            correlation_id="correlation-short-lease",
            timeout_seconds=timeout,
            claim_lease_seconds=lease,
        )

    assert store.claim_attempts == []
    assert runtime.calls == []
