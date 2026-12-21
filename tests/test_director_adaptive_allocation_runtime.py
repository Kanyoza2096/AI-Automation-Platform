"""Adaptive allocation is wired into the real swarm planning path.

These tests exercise ``MissionOrchestrationRuntime._plan_swarm_wave`` (the same
function ``spawn_swarm`` uses) through ``preview_swarm`` so no agent is
registered and no workspace policy is exercised.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.adaptive_allocation import (
    InMemoryPerformanceSignalStore,
    PerformanceSignal,
    TRUST_VERIFIED,
)
from services.director.orchestration.swarm_planning import SwarmCandidate, SwarmLimits
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore
from tests.workforce_support import workspace_manifest

NOW = datetime.now(timezone.utc)
# Keep the verified signal fresh relative to wall-clock: the default signal TTL
# is 24h, so a hard-coded date silently rots into a false failure.
OBSERVED = (NOW - timedelta(hours=2)).isoformat()

TASK_ID = "task-runtime-test"
MISSION_ID = "mission-runtime-test"
WORKSPACE_ID = "workspace-runtime-test"


class EngineSignals:
    """Route each engine to its own validated signal store."""

    def __init__(self, **stores: InMemoryPerformanceSignalStore) -> None:
        self._by_engine = stores

    def signals_for(self, *, workspace_id, mission_id, engine_id, capability):
        store = self._by_engine.get(engine_id)
        if store is None:
            return ()
        return store.signals_for(
            workspace_id=workspace_id,
            mission_id=mission_id,
            engine_id=engine_id,
            capability=capability,
        )


def _store(engine_id: str, capability: str, score: float) -> InMemoryPerformanceSignalStore:
    store = InMemoryPerformanceSignalStore()
    store.record(
        PerformanceSignal(
            capability=capability,
            engine_id=engine_id,
            workspace_id=WORKSPACE_ID,
            mission_id=None,
            source="verified_outcomes",
            trust=TRUST_VERIFIED,
            score=score,
            sample_count=10,
            observed_at=OBSERVED,
            produced_by="independent_verifier",
        )
    )
    return store


def _registry() -> AdapterRegistry:
    registry = AdapterRegistry()
    engines = {"research": "research.analyze", "drafting": "content.draft_text"}
    for engine_id, capability in engines.items():
        adapter = FakeNativeAdapter(engine_id, "Advisory contribution.", capability=capability)
        registry.register(
            adapter,
            manifest=workspace_manifest(engine_id, (capability,)),
        )
    return registry


def _runtime(signals=None) -> MissionOrchestrationRuntime:
    return MissionOrchestrationRuntime(
        store=MemoryMissionStore(),
        adapters=_registry(),
        task_state_callback=lambda *args: None,
        performance_signals=signals,
    )


def _candidates() -> list[SwarmCandidate]:
    return [
        SwarmCandidate(
            agent_id="a-research", task_id=TASK_ID, engine_id="research",
            capability="research.analyze", role="research specialist",
            priority=9, estimated_tokens=1000,
        ),
        SwarmCandidate(
            agent_id="a-drafting", task_id=TASK_ID, engine_id="drafting",
            capability="content.draft_text", role="drafting specialist",
            priority=1, estimated_tokens=1000,
        ),
    ]


def _limits() -> SwarmLimits:
    return SwarmLimits(max_agents=1, max_parallel_agents=1, max_agents_per_task=1)


@pytest.mark.asyncio
async def test_preview_without_signals_uses_base_priority():
    runtime = _runtime(signals=None)

    plan, _ = await runtime.preview_swarm(
        mission_id=MISSION_ID,
        workspace_id=WORKSPACE_ID,
        task_ids=[TASK_ID],
        candidates=_candidates(),
        complexity_score=0.5,
        limits=_limits(),
    )

    assert [item.agent_id for item in plan.selected] == ["a-research"]


@pytest.mark.asyncio
async def test_preview_with_signals_prefers_verified_performance():
    runtime = _runtime(
        signals=EngineSignals(
            research=_store("research", "research.analyze", 0.1),
            drafting=_store("drafting", "content.draft_text", 0.9),
        )
    )

    plan, _ = await runtime.preview_swarm(
        mission_id=MISSION_ID,
        workspace_id=WORKSPACE_ID,
        task_ids=[TASK_ID],
        candidates=_candidates(),
        complexity_score=0.5,
        limits=_limits(),
    )

    # Base priority favours research, but verified performance favours drafting.
    assert [item.agent_id for item in plan.selected] == ["a-drafting"]


@pytest.mark.asyncio
async def test_plan_swarm_adaptive_returns_explainable_decision():
    runtime = _runtime(
        signals=EngineSignals(
            research=_store("research", "research.analyze", 0.1),
            drafting=_store("drafting", "content.draft_text", 0.9),
        )
    )

    decision, _ = await runtime.plan_swarm_adaptive(
        mission_id=MISSION_ID,
        workspace_id=WORKSPACE_ID,
        task_ids=[TASK_ID],
        candidates=_candidates(),
        complexity_score=0.5,
        limits=_limits(),
    )

    view = decision.to_operator_view()
    assert view["authority"] == "advisory_only"
    assert view["execution_authority_granted"] is False
    assert view["grants_publish_authority"] is False
    assert view["selected_agent_ids"] == ["a-drafting"]
    shifts = {score["engine_id"]: score["adaptive_shift"] for score in view["scores"]}
    assert shifts["drafting"] > 0 > shifts["research"]


@pytest.mark.asyncio
async def test_plan_swarm_adaptive_without_signals_is_disabled():
    runtime = _runtime(signals=None)

    decision, _ = await runtime.plan_swarm_adaptive(
        mission_id=MISSION_ID,
        workspace_id=WORKSPACE_ID,
        task_ids=[TASK_ID],
        candidates=_candidates(),
        complexity_score=0.5,
        limits=_limits(),
    )

    assert decision.adaptation_enabled is False
    assert all(score.adaptive_shift == 0 for score in decision.scores)
    assert [item.agent_id for item in decision.selected] == ["a-research"]

