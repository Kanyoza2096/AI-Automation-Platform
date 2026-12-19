"""The dispatch gate, and its enforcement at the actual dispatch boundary."""
from __future__ import annotations

import math

import pytest

from services.director.orchestration import worker_loop
from services.director.orchestration.dispatch_gate import (
    PUBLISH_BLOCKER_VETO,
    REASON_AGENT_ID_REQUIRED,
    REASON_DUPLICATE_AGENT,
    REASON_NO_AGENTS,
    REASON_TIMEOUT_EXCEEDS_MAX,
    REASON_TIMEOUT_INVALID,
    DispatchGateDecision,
    WaveAgent,
    evaluate_dispatch_gate,
)
from services.director.orchestration.state_machine import MissionTransitionRejected
from services.director.orchestration.worker_loop import run_spawned_wave
from tests.test_director_governed_worker_loop import FakeRuntime

MAX = 120.0


def _gate(agents, timeout=30.0, vetoes=()):
    return evaluate_dispatch_gate(
        agents=agents, timeout_seconds=timeout, max_run_seconds=MAX, unresolved_veto_ids=vetoes
    )


# --- gate logic -------------------------------------------------------------


def test_healthy_wave_is_permitted_with_execution_authority():
    decision = _gate((WaveAgent("a", capability="research"), WaveAgent("b", capability="writing")))

    assert decision.permitted is True
    assert decision.reason_codes == ()
    assert decision.execution_agent_ids == ("a", "b")
    assert decision.advisory_agent_ids == ()
    assert decision.capability_limitations == ()


def test_empty_wave_is_blocked():
    decision = _gate(())

    assert decision.permitted is False
    assert REASON_NO_AGENTS in decision.reason_codes


@pytest.mark.parametrize("timeout", [0, -1, math.nan, math.inf, True])
def test_invalid_timeout_is_blocked(timeout):
    decision = _gate((WaveAgent("a", capability="research"),), timeout=timeout)

    assert decision.permitted is False
    assert REASON_TIMEOUT_INVALID in decision.reason_codes


def test_timeout_above_max_run_seconds_is_blocked():
    decision = _gate((WaveAgent("a", capability="research"),), timeout=MAX + 1)

    assert decision.permitted is False
    assert REASON_TIMEOUT_EXCEEDS_MAX in decision.reason_codes


def test_duplicate_agents_are_blocked():
    decision = _gate((WaveAgent("a", capability="research"), WaveAgent("a", capability="research")))

    assert decision.permitted is False
    assert REASON_DUPLICATE_AGENT in decision.reason_codes


def test_blank_agent_id_is_blocked():
    decision = _gate((WaveAgent("  ", capability="research"),))

    assert decision.permitted is False
    assert REASON_AGENT_ID_REQUIRED in decision.reason_codes


def test_agent_without_capability_participates_as_advisory():
    decision = _gate((WaveAgent("strategy"), WaveAgent("writer", capability="content_writer")))

    assert decision.permitted is True
    assert decision.advisory_agent_ids == ("strategy",)
    assert decision.execution_agent_ids == ("writer",)
    assert decision.capability_limitations == (("strategy", "no_backing_capability"),)


def test_explicit_advisory_flag_overrides_capability():
    decision = _gate((WaveAgent("critic", capability="review", advisory_only=True),))

    assert decision.advisory_agent_ids == ("critic",)
    assert decision.execution_agent_ids == ()
    assert decision.capability_limitations == ()


def test_unresolved_veto_does_not_block_dispatch():
    decision = _gate((WaveAgent("a", capability="research"),), vetoes=("veto-1",))

    assert decision.permitted is True
    assert decision.reason_codes == ()
    assert PUBLISH_BLOCKER_VETO in decision.publish_blockers


def test_gate_never_grants_publication():
    decision = _gate((WaveAgent("a", capability="research"),))

    assert decision.publish_permitted is False
    assert decision.to_operator_view()["publish_permitted"] is False


def test_gate_is_deterministic():
    agents = (WaveAgent("b", capability="x"), WaveAgent("a"))

    assert _gate(agents) == _gate(agents)


# --- enforcement at the boundary -------------------------------------------


class NoCapabilityRuntime(FakeRuntime):
    """A runtime whose persisted agents declare no backing capability."""

    async def load_snapshot(self, *, mission_id, workspace_id):
        snapshot = await super().load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        for agent in snapshot.state_snapshot["agents"].values():
            agent["capability"] = ""
        return snapshot


@pytest.mark.asyncio
async def test_boundary_runs_advisory_agents_and_records_the_limitation():
    runtime = NoCapabilityRuntime()

    result = await run_spawned_wave(
        runtime,
        mission_id="m",
        workspace_id="w",
        agent_ids=["a", "b"],
        objectives={"a": "inspect", "b": "compare"},
        idempotency_prefix="worker-run-01",
        correlation_id="correlation-01",
    )

    assert result["status"] == "completed"
    assert len(runtime.calls) == 2
    assert result["advisory_agent_ids"] == ["a", "b"]
    assert result["capability_limitations"] == [
        {"agent_id": "a", "limitation": "no_backing_capability"},
        {"agent_id": "b", "limitation": "no_backing_capability"},
    ]
    assert result["external_actions_permitted"] is False


@pytest.mark.asyncio
async def test_boundary_refuses_a_blocked_wave_before_any_durable_write(monkeypatch):
    def _blocked(**_kwargs):
        return DispatchGateDecision(permitted=False, reason_codes=("wave_timeout_invalid",))

    monkeypatch.setattr(worker_loop, "evaluate_dispatch_gate", _blocked)
    runtime = FakeRuntime()

    with pytest.raises(MissionTransitionRejected, match="worker_wave_dispatch_blocked"):
        await run_spawned_wave(
            runtime,
            mission_id="m",
            workspace_id="w",
            agent_ids=["a"],
            objectives={"a": "inspect"},
            idempotency_prefix="worker-run-01",
            correlation_id="correlation-01",
        )

    assert runtime.store.admissions == []
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_boundary_does_not_block_a_replay_of_an_existing_wave(monkeypatch):
    def _blocked(**_kwargs):
        return DispatchGateDecision(permitted=False, reason_codes=("wave_timeout_invalid",))

    monkeypatch.setattr(worker_loop, "evaluate_dispatch_gate", _blocked)
    runtime = FakeRuntime({"a": "completed"}, replay=True)

    result = await run_spawned_wave(
        runtime,
        mission_id="m-replay",
        workspace_id="w",
        agent_ids=["a"],
        objectives={"a": "inspect"},
        idempotency_prefix="worker-run-01",
        correlation_id="correlation-01",
    )

    assert result["replayed"] is True
