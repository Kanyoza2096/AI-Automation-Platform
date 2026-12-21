"""Bounded adaptive allocation: ranking, limits, fairness and safety.

These tests are deterministic. Time is injected, signals are explicit, and no
test touches a store, the network, a model, or production state.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.director.adaptive_learning import LearningUpdate
from services.director.orchestration.adaptive_allocation import (
    AdaptiveAllocationError,
    InMemoryPerformanceSignalStore,
    LearningGateSignalProvider,
    MissionAllocationLimits,
    PerformanceSignal,
    allocate_swarm,
    TRUST_GRADED,
    TRUST_UNVERIFIED,
    TRUST_VERIFIED,
)
from services.director.orchestration.swarm_planning import (
    SwarmCandidate,
    SwarmLimits,
    plan_swarm,
)

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
FRESH = (NOW - timedelta(hours=1)).isoformat()
STALE = (NOW - timedelta(days=30)).isoformat()


class Adapter:
    def __init__(self, *capabilities: str) -> None:
        self.capabilities = frozenset(capabilities)


class Registry:
    def __init__(self, engines: dict[str, str] | None = None) -> None:
        engines = engines or {
            "research": "research.analyze",
            "drafting": "content.draft_text",
            "meta": "research.analyze",
        }
        self.adapters = {engine: Adapter(capability) for engine, capability in engines.items()}

    def get(self, engine_id: str) -> Adapter:
        return self.adapters[engine_id]


def candidate(
    agent_id: str,
    task_id: str = "t1",
    engine_id: str = "research",
    capability: str = "research.analyze",
    priority: int = 0,
    tokens: int = 1000,
) -> SwarmCandidate:
    return SwarmCandidate(
        agent_id=agent_id,
        task_id=task_id,
        engine_id=engine_id,
        capability=capability,
        role=f"{engine_id} specialist",
        priority=priority,
        estimated_tokens=tokens,
    )


def signal(
    *,
    engine_id: str,
    capability: str = "research.analyze",
    score: float = 0.9,
    sample_count: int = 10,
    trust: str = TRUST_VERIFIED,
    observed_at: str = FRESH,
    produced_by: str = "independent_verifier",
    independent: bool = True,
    workspace_id: str = "ws",
    mission_id: str | None = None,
    source: str = "test",
) -> PerformanceSignal:
    return PerformanceSignal(
        capability=capability,
        engine_id=engine_id,
        workspace_id=workspace_id,
        mission_id=mission_id,
        source=source,
        trust=trust,
        score=score,
        sample_count=sample_count,
        observed_at=observed_at,
        produced_by=produced_by,
        independent=independent,
    )


def allocate(candidates, signals=None, **kwargs):
    params = dict(
        candidates=candidates,
        task_ids=["t1"],
        registry=Registry(),
        complexity_score=0.2,
        limits=MissionAllocationLimits(max_agents=1, max_parallel_agents=1, max_agents_per_task=1),
        signals=signals,
        workspace_id="ws",
        mission_id="m1",
        now=NOW,
    )
    params.update(kwargs)
    return allocate_swarm(**params)


# --------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------


def test_verified_performance_reorders_within_the_bounded_shift():
    store = InMemoryPerformanceSignalStore()
    store.record(signal(engine_id="research", score=0.9))
    store.record(signal(engine_id="meta", score=0.1))

    plan = allocate(
        [
            candidate("a-meta", engine_id="meta", priority=5),
            candidate("a-research", engine_id="research", priority=4),
        ],
        store,
    )

    # The lower base-priority but higher-performance specialist wins.
    assert plan.selected_agent_ids == ("a-research",)
    shift = {score.engine_id: score.adaptive_shift for score in plan.scores}
    assert 0 < shift["research"] <= 10
    assert -10 <= shift["meta"] < 0


def test_adaptive_shift_never_exceeds_max_priority_shift():
    store = InMemoryPerformanceSignalStore()
    for observed_at in (FRESH, (NOW - timedelta(minutes=5)).isoformat()):
        store.record(signal(engine_id="research", score=1.0, sample_count=1000, observed_at=observed_at))

    plan = allocate(
        [candidate("a-research", engine_id="research", priority=0)],
        store,
        limits=MissionAllocationLimits(
            max_agents=1, max_parallel_agents=1, max_agents_per_task=1, max_priority_shift=7
        ),
    )

    assert plan.scores[0].adaptive_shift == 7


def test_graded_signal_moves_ranking_less_than_a_verified_one():
    verified = InMemoryPerformanceSignalStore()
    verified.record(signal(engine_id="research", score=0.9, trust=TRUST_VERIFIED))
    graded = InMemoryPerformanceSignalStore()
    graded.record(signal(engine_id="research", score=0.9, trust=TRUST_GRADED))

    verified_plan = allocate([candidate("a", engine_id="research")], verified)
    graded_plan = allocate([candidate("a", engine_id="research")], graded)

    assert verified_plan.scores[0].adaptive_shift == 6
    assert graded_plan.scores[0].adaptive_shift == 2


def test_unverified_signal_never_moves_ranking():
    store = InMemoryPerformanceSignalStore()
    store.record(signal(engine_id="research", score=1.0, trust=TRUST_UNVERIFIED))

    plan = allocate([candidate("a", engine_id="research")], store)

    assert plan.scores[0].adaptive_shift == MissionAllocationLimits().exploration_bonus
    assert "unverified_signal_ignored" in plan.scores[0].reason_codes
    assert plan.scores[0].contributions[0].applied_weight == 0.0


def test_self_produced_signal_is_ignored():
    store = InMemoryPerformanceSignalStore()
    store.record(signal(engine_id="research", score=1.0, produced_by="research"))

    plan = allocate([candidate("a", engine_id="research")], store)

    assert "self_signal_ignored" in plan.scores[0].reason_codes
    assert plan.scores[0].contributions[0].applied_weight == 0.0


def test_non_independent_signal_is_ignored():
    store = InMemoryPerformanceSignalStore()
    store.record(signal(engine_id="research", score=1.0, independent=False))

    plan = allocate([candidate("a", engine_id="research")], store)

    assert "signal_not_independent" in plan.scores[0].reason_codes
    assert plan.scores[0].contributions[0].applied_weight == 0.0


# --------------------------------------------------------------------------
# Stale and out-of-scope signals
# --------------------------------------------------------------------------


def test_stale_signal_is_ignored_and_falls_back_to_exploration():
    store = InMemoryPerformanceSignalStore()
    store.record(signal(engine_id="research", score=0.95, observed_at=STALE))

    plan = allocate([candidate("a", engine_id="research")], store)

    assert "signal_stale" in plan.scores[0].reason_codes
    assert "exploration_no_signal" in plan.scores[0].reason_codes
    assert plan.scores[0].usable_samples == 0


@pytest.mark.parametrize(
    "override, reason",
    [
        ({"workspace_id": "other-ws"}, "signal_workspace_mismatch"),
        ({"mission_id": "other-mission"}, "signal_mission_mismatch"),
        ({"engine_id": "meta"}, "signal_engine_mismatch"),
        ({"capability": "content.draft_text"}, "signal_capability_mismatch"),
    ],
)
def test_out_of_scope_signal_is_ignored(override, reason):
    store = InMemoryPerformanceSignalStore()
    record = signal(engine_id="research", score=1.0)
    store.record(record)
    # Inject the out-of-scope variant directly; the store filters by lookup, so
    # use a provider that returns it regardless of the query scope.
    class EagerProvider:
        def signals_for(self, **_kwargs):
            return (signal(**{"engine_id": "research", "score": 1.0, **override}),)

    plan = allocate([candidate("a", engine_id="research")], EagerProvider())

    assert reason in plan.scores[0].reason_codes
    assert plan.scores[0].usable_samples == 0


def test_duplicate_signals_are_counted_once():
    duplicate = signal(engine_id="research", score=0.9)

    class DuplicatingProvider:
        def signals_for(self, **_kwargs):
            return (duplicate, duplicate)

    plan = allocate([candidate("a", engine_id="research")], DuplicatingProvider())

    assert "signal_duplicate_ignored" in plan.scores[0].reason_codes
    applied = [item for item in plan.scores[0].contributions if item.applied_weight > 0]
    assert len(applied) == 1


# --------------------------------------------------------------------------
# Adversarial inputs
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field, value",
    [
        ("score", 1.5),
        ("score", -0.1),
        ("score", float("nan")),
        ("score", float("inf")),
        ("sample_count", -1),
        ("sample_count", 10**9),
        ("trust", "trusted"),
        ("observed_at", "not-a-date"),
    ],
)
def test_malformed_signal_is_rejected_at_construction(field, value):
    kwargs = dict(capability="research.analyze", engine_id="research", workspace_id="ws",
                  source="test", trust=TRUST_VERIFIED, score=0.5, sample_count=1,
                  observed_at=FRESH, produced_by="verifier")
    kwargs[field] = value
    with pytest.raises(AdaptiveAllocationError):
        PerformanceSignal(**kwargs)


def test_malformed_provider_output_is_dropped_not_fatal():
    class GarbageProvider:
        def signals_for(self, **_kwargs):
            return ("not-a-signal", 42, None)

    plan = allocate([candidate("a", engine_id="research")], GarbageProvider())

    assert "signal_invalid_dropped" in plan.scores[0].reason_codes
    assert plan.scores[0].usable_samples == 0
    assert plan.selected_agent_ids == ("a",)


def test_provider_failure_does_not_block_the_wave():
    class BrokenProvider:
        def signals_for(self, **_kwargs):
            raise RuntimeError("signal source down")

    plan = allocate([candidate("a", engine_id="research")], BrokenProvider())

    assert "exploration_no_signal" in plan.scores[0].reason_codes
    assert plan.selected_agent_ids == ("a",)


def test_candidate_limit_and_scope_are_enforced():
    with pytest.raises(AdaptiveAllocationError, match="candidate_task_out_of_scope"):
        allocate([candidate("a", task_id="outside")])

    with pytest.raises(AdaptiveAllocationError, match="duplicate_agent_id"):
        allocate([candidate("a"), candidate("a", engine_id="meta")])

    with pytest.raises(AdaptiveAllocationError, match="candidate_limit_exceeded"):
        allocate([candidate(f"a{index}") for index in range(65)])


# --------------------------------------------------------------------------
# Per-mission limits
# --------------------------------------------------------------------------


def test_token_budget_defers_without_overrun():
    plan = allocate(
        [candidate("a1", tokens=8000), candidate("a2", engine_id="meta", tokens=8000)],
        complexity_score=1.0,
        limits=MissionAllocationLimits(
            max_agents=2,
            max_parallel_agents=2,
            max_agents_per_task=2,
            max_total_estimated_tokens=8000,
        ),
    )

    assert len(plan.selected_agent_ids) == 1
    assert plan.estimated_tokens <= 8000


def test_spend_ceiling_defers_the_lowest_ranked_specialist():
    plan = allocate(
        [candidate("a1", priority=5), candidate("a2", engine_id="meta", priority=4)],
        complexity_score=1.0,
        limits=MissionAllocationLimits(
            max_agents=2,
            max_parallel_agents=2,
            max_agents_per_task=2,
            max_total_cost_usd=1.0,
        ),
        cost_by_agent={"a1": 0.6, "a2": 0.6},
    )

    assert len(plan.selected_agent_ids) == 1
    assert "spend_cap" in plan.reason_codes
    assert plan.selected_agent_ids == ("a1",)


def test_retry_attempt_ceiling_defers_exhausted_agent():
    plan = allocate(
        [candidate("a1", priority=5), candidate("a2", engine_id="meta", priority=4)],
        limits=MissionAllocationLimits(
            max_agents=2,
            max_parallel_agents=2,
            max_agents_per_task=2,
            max_attempts_per_agent=1,
        ),
        attempts_by_agent={"a1": 1},
    )

    assert "a1" not in plan.selected_agent_ids
    assert "retry_cap" in plan.reason_codes
    assert plan.selected_agent_ids == ("a2",)


def test_wall_time_ceiling_defers_oversized_agent():
    plan = allocate(
        [candidate("a1", priority=5), candidate("a2", engine_id="meta", priority=4)],
        limits=MissionAllocationLimits(
            max_agents=2,
            max_parallel_agents=2,
            max_agents_per_task=2,
            max_wall_seconds=60.0,
        ),
        seconds_by_agent={"a1": 120.0},
    )

    assert "a1" not in plan.selected_agent_ids
    assert "time_cap" in plan.reason_codes


def test_unavailable_engine_is_deferred():
    plan = allocate(
        [candidate("a1", priority=5), candidate("a2", engine_id="meta", priority=4)],
        limits=MissionAllocationLimits(max_agents=2, max_parallel_agents=2, max_agents_per_task=2),
        availability_by_engine={"research": 0},
    )

    assert "a1" not in plan.selected_agent_ids
    assert "engine_unavailable" in plan.reason_codes
    assert plan.selected_agent_ids == ("a2",)


def test_per_engine_selection_cap_prevents_monopoly():
    plan = allocate_swarm(
        candidates=[
            candidate("a1", task_id="t1", engine_id="research", priority=9),
            candidate("a2", task_id="t2", engine_id="research", priority=8),
            candidate("a3", task_id="t2", engine_id="meta", priority=1),
        ],
        task_ids=["t1", "t2"],
        registry=Registry(),
        complexity_score=1.0,
        limits=MissionAllocationLimits(
            max_agents=3,
            max_parallel_agents=3,
            max_agents_per_task=2,
            max_selections_per_engine=1,
        ),
        workspace_id="ws",
        mission_id="m1",
        now=NOW,
    )

    research_selected = [item for item in plan.selected if item.engine_id == "research"]
    assert len(research_selected) <= 1
    assert "engine_selection_cap" in plan.reason_codes


# --------------------------------------------------------------------------
# Fairness and starvation
# --------------------------------------------------------------------------


def test_unknown_specialist_is_not_starved_by_established_ones():
    store = InMemoryPerformanceSignalStore()
    store.record(signal(engine_id="research", score=0.5))

    plan = allocate(
        [candidate("a-research", engine_id="research", priority=6),
         candidate("a-meta", engine_id="meta", priority=6)],
        store,
    )

    # Neutral established performance does not outrank an unknown peer; the
    # unknown specialist gets a bounded exploration bonus.
    assert plan.selected_agent_ids == ("a-meta",)
    reasons = {score.agent_id: score.reason_codes for score in plan.scores}
    assert "exploration_no_signal" in reasons["a-meta"]


def test_prior_deferrals_let_a_starved_specialist_win():
    store = InMemoryPerformanceSignalStore()
    store.record(signal(engine_id="research", score=0.6))
    store.record(signal(engine_id="meta", score=0.6))

    plan = allocate(
        [candidate("a-research", engine_id="research", priority=6),
         candidate("a-meta", engine_id="meta", priority=5)],
        store,
        prior_deferral_counts={"a-meta": 2},
    )

    assert plan.selected_agent_ids == ("a-meta",)
    reasons = {score.agent_id: score.reason_codes for score in plan.scores}
    assert "starvation_guard" in reasons["a-meta"]


# --------------------------------------------------------------------------
# Reversibility and determinism
# --------------------------------------------------------------------------


def test_disabling_adaptation_reproduces_plan_swarm():
    store = InMemoryPerformanceSignalStore()
    store.record(signal(engine_id="research", score=0.0))
    store.record(signal(engine_id="meta", score=1.0))

    candidates = [
        candidate("a-meta", engine_id="meta", priority=9),
        candidate("a-research", engine_id="research", priority=1),
    ]
    # plan_swarm's baseline is the runtime's existing deterministic pre-order.
    ordered = sorted(candidates, key=lambda item: (-item.priority, item.engine_id, item.agent_id))
    baseline = plan_swarm(
        complexity_score=0.2,
        task_ids=["t1"],
        candidates=ordered,
        registry=Registry(),
        limits=SwarmLimits(max_agents=1, max_parallel_agents=1, max_agents_per_task=1),
    )

    plan = allocate(candidates, store, adaptation_enabled=False)

    assert [item.agent_id for item in plan.selected] == [item.agent_id for item in baseline.selected]
    assert all(score.adaptive_shift == 0 for score in plan.scores)
    assert "adaptation_disabled" in plan.reason_codes


def test_allocation_is_deterministic_across_replays():
    store = InMemoryPerformanceSignalStore()
    store.record(signal(engine_id="research", score=0.8))
    store.record(signal(engine_id="meta", score=0.3))
    candidates = [candidate("a-research", engine_id="research", priority=3),
                  candidate("a-meta", engine_id="meta", priority=3)]

    first = allocate(candidates, store)
    second = allocate(candidates, store)

    assert first.selected_agent_ids == second.selected_agent_ids
    assert first.deferred_agent_ids == second.deferred_agent_ids
    assert [s.to_operator_view() for s in first.scores] == [s.to_operator_view() for s in second.scores]


def test_allocation_never_grants_authority_or_invents_candidates():
    store = InMemoryPerformanceSignalStore()
    store.record(signal(engine_id="research", score=1.0))

    plan = allocate([candidate("a", engine_id="research", priority=0)], store)

    assert plan.execution_authority_granted is False
    assert plan.grants_publish_authority is False
    view = plan.to_operator_view()
    assert view["authority"] == "advisory_only"
    assert view["execution_authority_granted"] is False
    assert view["grants_publish_authority"] is False
    assert set(plan.selected_agent_ids) <= {"a"}
    assert len(plan.selected_agent_ids) <= 1


# --------------------------------------------------------------------------
# Verified gate adapter
# --------------------------------------------------------------------------


class _FakeGate:
    def __init__(self, updates):
        self.updates = tuple(updates)


def test_learning_gate_provider_emits_verified_signals():
    update = LearningUpdate(
        update_id="learning:1",
        workspace_id="ws",
        key="engine:research:research.analyze",
        previous_value=0.4,
        new_value=0.8,
        sample_count=5,
        confidence=0.7,
        reason="verified outcome",
        evidence_refs=("evidence:1",),
        applied_at=FRESH,
    )
    provider = LearningGateSignalProvider(_FakeGate([update]))

    signals = provider.signals_for(
        workspace_id="ws", mission_id="m1", engine_id="research", capability="research.analyze"
    )

    assert len(signals) == 1
    assert signals[0].trust == TRUST_VERIFIED
    assert signals[0].score == 0.8
    assert signals[0].sample_count == 5


def test_learning_gate_provider_returns_nothing_for_unrecorded_key():
    provider = LearningGateSignalProvider(_FakeGate([]))

    assert provider.signals_for(
        workspace_id="ws", mission_id="m1", engine_id="research", capability="research.analyze"
    ) == ()
