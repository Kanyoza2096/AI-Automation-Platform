"""The dispatch gate, and its enforcement at the actual dispatch boundary."""
from __future__ import annotations

import math

import pytest

from services.director.orchestration import worker_loop
from services.director.orchestration.admission_gate import AdmissionVerdict
from services.director.orchestration.dispatch_gate import (
    PUBLISH_BLOCKER_VETO,
    REASON_AGENT_ID_REQUIRED,
    REASON_DUPLICATE_AGENT,
    REASON_NO_AGENTS,
    REASON_ROUTE_BUDGET_INSUFFICIENT,
    REASON_ROUTE_BUDGET_INVALID,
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


# --- route-aware deadline budget -------------------------------------------


def test_route_requirement_above_wave_deadline_is_blocked():
    # An adapter that declares 300s cannot run inside a 120s bounded wave; the
    # runtime would truncate it to 120s and turn any overrun into outcome_unknown.
    decision = _gate(
        (WaveAgent("slow", capability="system.verify.read_only", required_seconds=300.0),),
        timeout=MAX,
    )

    assert decision.permitted is False
    assert REASON_ROUTE_BUDGET_INSUFFICIENT in decision.reason_codes
    assert decision.route_limited_agent_ids == ("slow",)


def test_shared_route_budget_overrides_additive_provider_chain():
    class Adapter:
        timeout_seconds = 75.0
        route_budget_seconds = 65.0
        route_chain = (
            {"provider": "nvidia_nim", "timeout_seconds": 90.0},
            {"provider": "cloudflare_ai", "timeout_seconds": 30.0},
        )

    class Registry:
        def get(self, engine_id):
            assert engine_id == "content_intelligence"
            return Adapter()

    class Runtime:
        adapters = Registry()

    assert worker_loop._adapter_route_requirement(Adapter()) == 65.0
    assert worker_loop._agent_route_budget(Runtime(), "content_intelligence") == (65.0, 75.0)


def test_route_requirement_equal_to_deadline_is_permitted():
    decision = _gate(
        (WaveAgent("exact", capability="content.draft_text", required_seconds=120.0),),
        timeout=MAX,
    )

    assert decision.permitted is True
    assert decision.reason_codes == ()
    assert decision.route_limited_agent_ids == ()


def test_incident_provider_chain_exceeding_effective_budget_is_blocked():
    # 2026-12-17: a 75s adapter budget against a 90s + 30s provider chain.
    decision = _gate(
        (
            WaveAgent(
                "research",
                capability="research.analyze",
                required_seconds=120.0,
                budget_seconds=75.0,
            ),
        ),
        timeout=MAX,
    )

    assert decision.permitted is False
    assert REASON_ROUTE_BUDGET_INSUFFICIENT in decision.reason_codes
    assert decision.route_limited_agent_ids == ("research",)


@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf, True, "90"])
def test_invalid_route_requirement_is_blocked(bad):
    decision = _gate(
        (WaveAgent("a", capability="research", required_seconds=bad),), timeout=MAX
    )

    assert decision.permitted is False
    assert REASON_ROUTE_BUDGET_INVALID in decision.reason_codes
    assert decision.route_limited_agent_ids == ("a",)


def test_invalid_route_budget_override_is_blocked():
    decision = _gate(
        (
            WaveAgent(
                "a", capability="research", required_seconds=30.0, budget_seconds=math.nan
            ),
        ),
        timeout=MAX,
    )

    assert decision.permitted is False
    assert REASON_ROUTE_BUDGET_INVALID in decision.reason_codes


def test_route_budget_absent_is_backward_compatible():
    decision = _gate((WaveAgent("a", capability="research"),), timeout=MAX)

    assert decision.permitted is True
    assert decision.route_limited_agent_ids == ()


def test_route_budget_is_a_dispatch_blocker_not_a_publish_blocker():
    decision = _gate(
        (WaveAgent("a", capability="research", required_seconds=300.0),), timeout=MAX
    )

    assert decision.permitted is False
    assert decision.publish_permitted is False
    assert PUBLISH_BLOCKER_VETO not in decision.publish_blockers


def test_route_limited_agent_ids_are_reported_in_operator_view():
    decision = _gate(
        (
            WaveAgent("slow", capability="x", required_seconds=300.0),
            WaveAgent("fast", capability="y", required_seconds=30.0),
        ),
        timeout=MAX,
    )

    view = decision.to_operator_view()
    assert view["route_limited_agent_ids"] == ["slow"]
    assert view["publish_permitted"] is False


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
    def _blocked(_request):
        return AdmissionVerdict(allowed=False, dispatch_blockers=("wave_timeout_invalid",))

    monkeypatch.setattr(worker_loop, "evaluate", _blocked)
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
    def _blocked(_request):
        return AdmissionVerdict(allowed=False, dispatch_blockers=("wave_timeout_invalid",))

    monkeypatch.setattr(worker_loop, "evaluate", _blocked)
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


class _FakeAdapter:
    def __init__(self, timeout_seconds, route_chain=None):
        self.timeout_seconds = timeout_seconds
        if route_chain is not None:
            self.route_chain = route_chain


class _FakeRegistry:
    def __init__(self, adapters):
        self._adapters = adapters

    def get(self, engine_id):
        return self._adapters[engine_id]


class RoutedRuntime(FakeRuntime):
    """FakeRuntime that exposes an adapter registry, as the real runtime does."""

    def __init__(self, adapters, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.adapters = _FakeRegistry(adapters)


def _wave(runtime, timeout_seconds=MAX, agent_ids=("a",)):
    objectives = {agent_id: "inspect" for agent_id in agent_ids}
    return run_spawned_wave(
        runtime,
        mission_id="m-route",
        workspace_id="w",
        agent_ids=list(agent_ids),
        objectives=objectives,
        idempotency_prefix="worker-run-route",
        correlation_id="correlation-route",
        timeout_seconds=timeout_seconds,
    )


@pytest.mark.asyncio
async def test_boundary_permits_wave_when_adapter_budget_fits():
    # content_intelligence declares 75s inside the 120s bounded wave.
    runtime = RoutedRuntime({"content_intelligence": _FakeAdapter(75.0)})

    result = await _wave(runtime)

    assert result["status"] == "completed"
    assert len(runtime.calls) == 1
    assert runtime.store.admissions, "a permitted wave must persist its admission"
    assert result["route_budget"] == [
        {"agent_id": "a", "required_seconds": 75.0, "effective_budget_seconds": 75.0}
    ]
    # The 120s wave envelope must not be passed to a 75s adapter.
    assert runtime.calls[0]["timeout_seconds"] == 75.0


@pytest.mark.asyncio
async def test_boundary_refuses_wave_when_adapter_budget_exceeds_deadline():
    # kdo_system_testing declares 300s; the wave can never grant it without
    # silently truncating the adapter.
    runtime = RoutedRuntime({"content_intelligence": _FakeAdapter(300.0)})

    with pytest.raises(MissionTransitionRejected) as excinfo:
        await _wave(runtime)

    assert "wave_route_budget_insufficient" in str(excinfo.value)
    assert runtime.store.admissions == []
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_boundary_refuses_incident_provider_chain_before_any_durable_write():
    # 2026-12-17 regression: 90s + 30s chain against a 75s adapter budget.
    adapter = _FakeAdapter(
        75.0, route_chain=[{"timeout_seconds": 90}, {"timeout_seconds": 30}]
    )
    runtime = RoutedRuntime({"content_intelligence": adapter})

    with pytest.raises(MissionTransitionRejected) as excinfo:
        await _wave(runtime)

    assert "wave_route_budget_insufficient" in str(excinfo.value)
    assert "route_limited=a" in str(excinfo.value)
    assert runtime.store.admissions == []
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_boundary_permits_incident_chain_when_budget_covers_it():
    # The same 120s chain fits when the adapter budget itself is 120s.
    adapter = _FakeAdapter(
        120.0, route_chain=[{"timeout_seconds": 90}, {"timeout_seconds": 30}]
    )
    runtime = RoutedRuntime({"content_intelligence": adapter})

    result = await _wave(runtime)

    assert result["status"] == "completed"
    assert len(runtime.calls) == 1


@pytest.mark.asyncio
async def test_boundary_refuses_a_short_wave_that_would_truncate_the_adapter():
    # A caller-requested 60s wave would truncate a 75s adapter budget.
    runtime = RoutedRuntime({"content_intelligence": _FakeAdapter(75.0)})

    with pytest.raises(MissionTransitionRejected) as excinfo:
        await _wave(runtime, timeout_seconds=60.0)

    assert "wave_route_budget_insufficient" in str(excinfo.value)
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_boundary_still_runs_when_no_adapter_registry_is_exposed():
    # Test doubles and legacy runtimes without a registry keep working; the
    # runtime's own execute path fails closed for an unregistered engine.
    runtime = FakeRuntime()

    result = await _wave(runtime, agent_ids=("a", "b"))

    assert result["status"] == "completed"
    assert len(runtime.calls) == 2


# --- adapter route requirement parsing -------------------------------------


def test_route_requirement_prefers_declared_chain():
    adapter = _FakeAdapter(75.0, route_chain=[90, 30])

    assert worker_loop._adapter_route_requirement(adapter) == 120.0


def test_route_requirement_falls_back_to_adapter_timeout():
    adapter = _FakeAdapter(45.0)

    assert worker_loop._adapter_route_requirement(adapter) == 45.0


@pytest.mark.parametrize("chain", [[90, 0], [90, -1], [90, math.nan], [90, "x"]])
def test_route_requirement_rejects_invalid_chain(chain):
    adapter = _FakeAdapter(75.0, route_chain=chain)

    assert worker_loop._adapter_route_requirement(adapter) is None


def test_route_requirement_rejects_missing_or_invalid_timeout():
    class _NoTimeout:
        pass

    class _BadTimeout:
        timeout_seconds = "not-a-number"

    assert worker_loop._adapter_route_requirement(_NoTimeout()) is None
    assert worker_loop._adapter_route_requirement(_BadTimeout()) is None


def test_agent_route_budget_requires_adapter_timeout_even_with_chain():
    class _ChainOnly:
        route_chain = [90, 30]

    registry = _FakeRegistry({"engine": _ChainOnly()})

    class _Runtime:
        adapters = registry

    assert worker_loop._agent_route_budget(_Runtime(), "engine") is None


def test_agent_route_budget_returns_none_for_unregistered_engine():
    class _Runtime:
        adapters = _FakeRegistry({})

    assert worker_loop._agent_route_budget(_Runtime(), "missing") is None
