"""Bounded budget handling for a skill-bound worker wave.

The KB-only retrieve -> draft chain declares 45s + 120s = 165s of per-step
timeouts, which exceeds the legacy 120s wave budget. These tests prove the wave
extends to a bounded effective budget, never truncates a step below its
declaration, and holds explicitly when a chain cannot fit the ceiling.
"""
from __future__ import annotations

import pytest

from services.director.orchestration import AdapterRegistry
from services.director.orchestration.worker_loop import (
    MAX_RUN_SECONDS,
    _run_skill_groups,
    run_spawned_wave,
)
from services.director.skills.contracts import (
    MAX_SKILL_WAVE_SECONDS,
    SKILL_WAVE_BUDGET_MARGIN_SECONDS,
)
from services.director.skills.wave_integration import build_wave_skill_plan
from tests.test_director_skill_wave_execution import (
    CAPABILITY,
    ENGINE,
    MISSION,
    TASK,
    WORKSPACE,
    WaveMemoryStore,
    _adapter,
    _builtin_service,
    _runtime_with_agent,
)


def _single_agent_plan(service, *, budget_seconds: float):
    return build_wave_skill_plan(
        service,
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        agents={
            "agent-1": {
                "task_id": TASK,
                "engine_id": ENGINE,
                "capability": CAPABILITY,
            }
        },
        objectives={"agent-1": "draft the gospel post"},
        inputs_by_agent={"agent-1": {"topic": "grace", "brand_id": "brand-1"}},
        tasks=[{"task_id": TASK, "depends_on": []}],
        budget_seconds=budget_seconds,
        max_budget_seconds=MAX_SKILL_WAVE_SECONDS,
    )


def _service_and_registry():
    registry = AdapterRegistry()
    adapter = _adapter()
    registry.register(adapter)
    return _builtin_service(registry), registry, adapter


@pytest.mark.asyncio
async def test_wave_extends_to_the_declared_critical_path_and_runs_once():
    service, registry, adapter = _service_and_registry()
    # The caller asks for 60s but the draft skill declares 120s.
    plan = _single_agent_plan(service, budget_seconds=60)
    assert plan.budget_source == "plan_critical_path"
    assert plan.effective_budget_seconds >= 120
    assert plan.effective_budget_seconds <= MAX_SKILL_WAVE_SECONDS

    runtime = await _runtime_with_agent(WaveMemoryStore(), registry)
    result = await run_spawned_wave(
        runtime,
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        agent_ids=["agent-1"],
        objectives={"agent-1": "draft the gospel post"},
        inputs_by_agent={"agent-1": {"topic": "grace", "brand_id": "brand-1"}},
        idempotency_prefix="wave-budget-1",
        correlation_id="corr-1",
        timeout_seconds=60.0,
        skill_wave_plan=plan,
    )
    # The wave runs under the extended, bounded budget, not the caller's 60s.
    assert result["wave_budget_seconds"] >= 120
    assert result["wave_budget_seconds"] <= MAX_SKILL_WAVE_SECONDS
    assert result["wave_budget_ceiling_seconds"] == MAX_SKILL_WAVE_SECONDS
    assert len(adapter.calls) == 1
    assert result["results"][0]["status"] == "completed"


@pytest.mark.asyncio
async def test_legacy_wave_without_a_plan_stays_capped_at_120():
    service, registry, adapter = _service_and_registry()
    runtime = await _runtime_with_agent(WaveMemoryStore(), registry)
    result = await run_spawned_wave(
        runtime,
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        agent_ids=["agent-1"],
        objectives={"agent-1": "draft the gospel post"},
        inputs_by_agent={"agent-1": {"topic": "grace", "brand_id": "brand-1"}},
        idempotency_prefix="wave-legacy-1",
        correlation_id="corr-1",
        timeout_seconds=500.0,
        skill_wave_plan=None,
    )
    assert result["wave_budget_seconds"] == MAX_RUN_SECONDS
    assert result["wave_budget_ceiling_seconds"] == MAX_RUN_SECONDS


@pytest.mark.asyncio
async def test_step_is_skipped_not_truncated_when_remaining_budget_is_short():
    calls: list[tuple[str, float | None, str | None]] = []

    async def execute(agent_id, *, execution_timeout=None, skip_reason=None):
        calls.append((agent_id, execution_timeout, skip_reason))
        if skip_reason:
            return {"agent_id": agent_id, "status": "failed", "reason": skip_reason}
        return {"agent_id": agent_id, "status": "completed"}

    from types import SimpleNamespace

    step_by_agent = {
        "agent-a": SimpleNamespace(step_id="step-a", depends_on=()),
        "agent-b": SimpleNamespace(step_id="step-b", depends_on=("step-a",)),
    }
    # Group A consumes the budget (required 0 so it always runs); group B needs
    # more time than remains, so it must be skipped explicitly.
    required = {"agent-a": 0.0, "agent-b": 10_000.0}
    results = await _run_skill_groups(
        (("agent-a",), ("agent-b",)),
        execute,
        step_by_agent=step_by_agent,
        timeout=5.0,
        required_by_agent=required,
    )
    by_agent = {item["agent_id"]: item for item in results}
    assert by_agent["agent-a"]["status"] == "completed"
    assert by_agent["agent-b"]["status"] == "failed"
    assert by_agent["agent-b"]["reason"] == "wave_deadline_exhausted"
    # The step that fits runs with a positive timeout; the short-budget step is
    # skipped explicitly and never invoked with a truncated timeout.
    executed = {agent: timeout for agent, timeout, skip in calls if skip is None}
    skipped = {agent: skip for agent, _, skip in calls if skip is not None}
    assert executed.get("agent-a") is not None and executed["agent-a"] > 0
    assert skipped == {"agent-b": "wave_deadline_exhausted"}
    assert "agent-b" not in executed


@pytest.mark.asyncio
async def test_exact_requested_step_timeout_reserves_startup_margin():
    service, registry, adapter = _service_and_registry()
    # The draft skill's declared 120s timeout exactly matches the caller's
    # requested budget. Planning/claim/setup time must not consume that floor.
    plan = _single_agent_plan(service, budget_seconds=120)
    assert plan.plan.critical_path_seconds >= 120
    assert plan.effective_budget_seconds >= (
        plan.plan.critical_path_seconds + SKILL_WAVE_BUDGET_MARGIN_SECONDS
    )
    assert plan.budget_source == "plan_critical_path"

    runtime = await _runtime_with_agent(WaveMemoryStore(), registry)
    result = await run_spawned_wave(
        runtime,
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        agent_ids=["agent-1"],
        objectives={"agent-1": "draft the gospel post"},
        inputs_by_agent={"agent-1": {"topic": "grace", "brand_id": "brand-1"}},
        idempotency_prefix="wave-exact-budget-1",
        correlation_id="corr-exact-budget",
        timeout_seconds=120.0,
        skill_wave_plan=plan,
    )
    assert result["wave_budget_seconds"] >= 125.0
    assert result["results"][0]["status"] == "completed"
    assert len(adapter.calls) == 1
