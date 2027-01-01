import pytest

from services.director.orchestration.swarm_planning import (
    SwarmCandidate,
    SwarmLimits,
    plan_swarm,
)


class Adapter:
    def __init__(self, *capabilities):
        self.capabilities = frozenset(capabilities)


class Registry:
    def __init__(self):
        self.adapters = {
            "research": Adapter("research.analyze"),
            "condition": Adapter("brand.health"),
            "meta": Adapter("platform.health"),
        }

    def get(self, engine_id):
        return self.adapters[engine_id]


def candidate(agent_id, task_id, engine_id, capability, priority=0, tokens=1000):
    return SwarmCandidate(
        agent_id=agent_id,
        task_id=task_id,
        engine_id=engine_id,
        capability=capability,
        role=f"{engine_id} specialist",
        priority=priority,
        estimated_tokens=tokens,
    )


def test_complexity_scales_target_agent_count_dynamically():
    registry = Registry()
    candidates = [
        candidate("a1", "t1", "research", "research.analyze"),
        candidate("a2", "t1", "condition", "brand.health"),
        candidate("a3", "t2", "meta", "platform.health"),
        candidate("a4", "t2", "research", "research.analyze"),
    ]

    simple = plan_swarm(
        complexity_score=0.2, task_ids=["t1", "t2"],
        candidates=candidates, registry=registry,
    )
    complex_plan = plan_swarm(
        complexity_score=0.9, task_ids=["t1", "t2"],
        candidates=candidates, registry=registry,
        limits=SwarmLimits(max_agents=8, max_parallel_agents=8),
    )

    assert simple.target_agent_count == 2
    assert len(simple.selected) == 2
    assert complex_plan.target_agent_count == 8
    assert len(complex_plan.selected) == 4


def test_untrusted_or_out_of_scope_engine_capabilities_are_rejected():
    with pytest.raises(ValueError, match="task_out_of_mission_scope"):
        plan_swarm(
            complexity_score=0.5,
            task_ids=["mission-task"],
            candidates=[candidate("a1", "other-task", "research", "research.analyze")],
            registry=Registry(),
        )

    with pytest.raises(ValueError, match="capability_not_registered"):
        plan_swarm(
            complexity_score=0.5,
            task_ids=["mission-task"],
            candidates=[candidate("a1", "mission-task", "research", "admin.execute")],
            registry=Registry(),
        )


def test_roster_is_bounded_by_concurrency_per_task_and_token_budget():
    plan = plan_swarm(
        complexity_score=1.0,
        task_ids=["t1", "t2"],
        candidates=[
            candidate("a1", "t1", "research", "research.analyze", priority=10, tokens=2000),
            candidate("a2", "t1", "condition", "brand.health", priority=9, tokens=2000),
            candidate("a3", "t1", "meta", "platform.health", priority=8, tokens=2000),
            candidate("a4", "t2", "research", "research.analyze", priority=7, tokens=2000),
            candidate("a5", "t2", "condition", "brand.health", priority=6, tokens=4000),
        ],
        registry=Registry(),
        limits=SwarmLimits(
            max_agents=8,
            max_parallel_agents=3,
            max_agents_per_task=2,
            max_total_estimated_tokens=9000,
        ),
    )

    assert [item.agent_id for item in plan.selected] == ["a1", "a4", "a2"]
    assert [item.agent_id for item in plan.deferred] == ["a3", "a5"]
    assert plan.estimated_tokens == 6000


def test_duplicate_agent_ids_and_assignments_are_rejected():
    with pytest.raises(ValueError, match="duplicate_swarm_agent_id"):
        plan_swarm(
            complexity_score=0.8, task_ids=["t1"],
            candidates=[
                candidate("same", "t1", "research", "research.analyze"),
                candidate("same", "t1", "condition", "brand.health"),
            ],
            registry=Registry(),
        )

    with pytest.raises(ValueError, match="duplicate_swarm_specialist_assignment"):
        plan_swarm(
            complexity_score=0.8, task_ids=["t1"],
            candidates=[
                candidate("a1", "t1", "research", "research.analyze"),
                candidate("a2", "t1", "research", "research.analyze"),
            ],
            registry=Registry(),
        )


@pytest.mark.parametrize("score", [-0.1, 1.1, float("nan"), float("inf"), True])
def test_invalid_complexity_score_is_rejected(score):
    with pytest.raises(ValueError, match="complexity_score_out_of_range"):
        plan_swarm(
            complexity_score=score, task_ids=["t1"],
            candidates=[], registry=Registry(),
        )


def test_no_mission_tasks_means_no_swarm():
    with pytest.raises(ValueError, match="existing_mission_tasks"):
        plan_swarm(
            complexity_score=0.5, task_ids=[],
            candidates=[], registry=Registry(),
        )


def test_plan_records_complexity_target_and_marginal_value_stop():
    plan = plan_swarm(
        complexity_score=0.2,
        task_ids=["t1", "t2"],
        candidates=[
            candidate("a1", "t1", "research", "research.analyze"),
            candidate("a2", "t1", "condition", "brand.health"),
            candidate("a3", "t2", "meta", "platform.health"),
            candidate("a4", "t2", "research", "research.analyze"),
        ],
        registry=Registry(),
    )

    assert plan.target_agent_count == 2
    assert "complexity_target:2" in plan.rationale
    assert "selected:2" in plan.rationale
    assert "deferred_target_reached:2" in plan.rationale
    assert "marginal_value_stop:target_reached" in plan.rationale


def test_plan_records_binding_caps_in_rationale():
    plan = plan_swarm(
        complexity_score=1.0,
        task_ids=["t1", "t2"],
        candidates=[
            candidate("a1", "t1", "research", "research.analyze", priority=10, tokens=2000),
            candidate("a2", "t1", "condition", "brand.health", priority=9, tokens=2000),
            candidate("a3", "t1", "meta", "platform.health", priority=8, tokens=2000),
            candidate("a4", "t2", "research", "research.analyze", priority=7, tokens=2000),
            candidate("a5", "t2", "condition", "brand.health", priority=6, tokens=4000),
        ],
        registry=Registry(),
        limits=SwarmLimits(
            max_agents=8,
            max_parallel_agents=8,
            max_agents_per_task=2,
            max_total_estimated_tokens=9000,
        ),
    )

    assert "deferred_per_task_cap:1" in plan.rationale
    assert "deferred_token_cap:1" in plan.rationale
    assert "cap_hit:max_agents_per_task" in plan.rationale
    assert "cap_hit:max_total_estimated_tokens" in plan.rationale


def test_plan_rationale_is_stable_across_replays():
    kwargs = {
        "complexity_score": 0.9,
        "task_ids": ["t1", "t2"],
        "candidates": [
            candidate("a1", "t1", "research", "research.analyze", priority=3),
            candidate("a2", "t2", "condition", "brand.health", priority=2),
            candidate("a3", "t1", "meta", "platform.health", priority=1),
        ],
        "limits": SwarmLimits(
            max_agents=2, max_parallel_agents=2, max_agents_per_task=2
        ),
    }

    first = plan_swarm(registry=Registry(), **kwargs)
    second = plan_swarm(registry=Registry(), **kwargs)

    assert first.rationale == second.rationale
    assert first.selected == second.selected
    assert first.deferred == second.deferred



def test_swarm_plan_covers_dependency_ordered_tasks_before_extra_specialists():
    plan = plan_swarm(
        complexity_score=0.4,
        task_ids=["task-root", "task-dependent", "task-final"],
        candidates=[
            candidate("agent-final", "task-final", "meta", "platform.health"),
            candidate("agent-dependent", "task-dependent", "condition", "brand.health"),
            candidate("agent-root", "task-root", "research", "research.analyze"),
        ],
        registry=Registry(),
        limits=SwarmLimits(max_agents=4, max_parallel_agents=4),
    )

    assert plan.target_agent_count == 3
    assert [item.agent_id for item in plan.selected] == [
        "agent-root", "agent-dependent", "agent-final"
    ]
    assert "complexity_target:2" in plan.rationale
    assert "task_coverage_floor:3" in plan.rationale


def test_swarm_plan_selects_one_candidate_per_task_before_second_candidate():
    plan = plan_swarm(
        complexity_score=0.2,
        task_ids=["task-a", "task-b"],
        candidates=[
            candidate("a1", "task-a", "research", "research.analyze"),
            candidate("a2", "task-a", "condition", "brand.health"),
            candidate("b1", "task-b", "meta", "platform.health"),
        ],
        registry=Registry(),
        limits=SwarmLimits(max_agents=4, max_parallel_agents=4),
    )

    assert [item.agent_id for item in plan.selected] == ["a1", "b1"]
    assert [item.agent_id for item in plan.deferred] == ["a2"]


def test_partition_existing_swarm_assignments_reuses_exact_matches():
    from services.director.orchestration.swarm_planning import partition_existing_candidates

    existing_candidate = candidate("existing", "t1", "research", "research.analyze")
    new_candidate = candidate("new", "t2", "meta", "platform.health")
    existing_agents = {
        "existing": {
            "task_id": "t1",
            "engine_id": "research",
            "capability": "research.analyze",
            "role": "research specialist",
            "estimated_tokens": 1000,
            "status": "spawned",
        }
    }

    new_candidates, reused = partition_existing_candidates(
        [existing_candidate, new_candidate],
        existing_agents,
    )

    assert new_candidates == [new_candidate]
    assert reused == ["existing"]


def test_partition_existing_swarm_assignments_rejects_conflicting_agent_reuse():
    from services.director.orchestration.swarm_planning import partition_existing_candidates

    existing_candidate = candidate("existing", "t1", "research", "research.analyze")
    existing_agents = {
        "existing": {
            "task_id": "different-task",
            "engine_id": "research",
            "capability": "research.analyze",
            "role": "research specialist",
            "estimated_tokens": 1000,
            "status": "spawned",
        }
    }

    with pytest.raises(ValueError, match="existing_agent_assignment_conflict"):
        partition_existing_candidates([existing_candidate], existing_agents)



def test_partition_retries_unavailable_research_with_one_stable_new_agent_id():
    from services.director.orchestration.swarm_planning import partition_existing_candidates

    original = candidate("research-agent", "task-research", "content_intelligence", "research.analyze")
    existing_agents = {
        "research-agent": {
            "task_id": "task-research",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "content_intelligence specialist",
            "estimated_tokens": 1000,
            "status": "completed",
            "contribution": {"status": "unavailable"},
        }
    }

    new_candidates, reused = partition_existing_candidates([original], existing_agents)

    assert [item.agent_id for item in new_candidates] == ["research-agent-retry1"]
    assert reused == []


def test_partition_reuses_existing_retry_agent_on_replay_without_spawning_duplicate():
    from services.director.orchestration.swarm_planning import partition_existing_candidates

    original = candidate("research-agent", "task-research", "content_intelligence", "research.analyze")
    existing_agents = {
        "research-agent": {
            "task_id": "task-research",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "content_intelligence specialist",
            "estimated_tokens": 1000,
            "status": "completed",
            "contribution": {"status": "unavailable"},
        },
        "research-agent-retry1": {
            "task_id": "task-research",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "content_intelligence specialist",
            "estimated_tokens": 1000,
            "status": "spawned",
        },
    }

    new_candidates, reused = partition_existing_candidates([original], existing_agents)

    assert new_candidates == []
    assert reused == ["research-agent-retry1"]


def test_partition_bounds_unavailable_research_to_one_retry():
    from services.director.orchestration.swarm_planning import partition_existing_candidates

    original = candidate("research-agent", "task-research", "content_intelligence", "research.analyze")
    retry = candidate("research-agent-retry1", "task-research", "content_intelligence", "research.analyze")
    existing_agents = {
        "research-agent": {
            "task_id": "task-research",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "content_intelligence specialist",
            "estimated_tokens": 1000,
            "status": "completed",
            "contribution": {"status": "unavailable"},
        },
        "research-agent-retry1": {
            "task_id": "task-research",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "content_intelligence specialist",
            "estimated_tokens": 1000,
            "status": "completed",
            "contribution": {"status": "unavailable"},
        },
    }

    new_candidates, reused = partition_existing_candidates([original], existing_agents)

    assert new_candidates == []
    assert reused == ["research-agent-retry1"]


def test_partition_retries_proven_preinvoke_skip_with_one_fresh_identity():
    from services.director.orchestration.swarm_planning import partition_existing_candidates

    original = candidate("draft-agent", "task-draft", "content_drafting", "content.draft_text", tokens=800)
    existing_agents = {
        "draft-agent": {
            "task_id": "task-draft",
            "engine_id": "content_drafting",
            "capability": "content.draft_text",
            "role": "content_drafting specialist",
            "estimated_tokens": 800,
            "status": "failed",
            "reason": "wave_deadline_exhausted",
        }
    }

    new_candidates, reused = partition_existing_candidates([original], existing_agents)

    assert [item.agent_id for item in new_candidates] == ["draft-agent-retry1"]
    assert reused == []


def test_partition_reuses_preinvoke_retry_on_replay_without_duplicate_spawn():
    from services.director.orchestration.swarm_planning import partition_existing_candidates

    original = candidate("draft-agent", "task-draft", "content_drafting", "content.draft_text", tokens=800)
    retry = candidate("draft-agent-retry1", "task-draft", "content_drafting", "content.draft_text", tokens=800)
    existing_agents = {
        "draft-agent": {
            "task_id": "task-draft",
            "engine_id": "content_drafting",
            "capability": "content.draft_text",
            "role": "content_drafting specialist",
            "estimated_tokens": 800,
            "status": "failed",
            "reason": "wave_deadline_exhausted",
        },
        "draft-agent-retry1": {
            "task_id": "task-draft",
            "engine_id": "content_drafting",
            "capability": "content.draft_text",
            "role": "content_drafting specialist",
            "estimated_tokens": 800,
            "status": "spawned",
        },
    }

    new_candidates, reused = partition_existing_candidates([original], existing_agents)

    assert new_candidates == []
    assert reused == [retry.agent_id]


def test_partition_never_retries_unknown_outcomes_or_exhausted_preinvoke_retry():
    from services.director.orchestration.swarm_planning import partition_existing_candidates

    original = candidate("draft-agent", "task-draft", "content_drafting", "content.draft_text", tokens=800)
    unknown = {
        "draft-agent": {
            "task_id": "task-draft",
            "engine_id": "content_drafting",
            "capability": "content.draft_text",
            "role": "content_drafting specialist",
            "estimated_tokens": 800,
            "status": "outcome_unknown",
            "reason": "adapter_timeout_outcome_requires_reconciliation",
        }
    }
    new_candidates, reused = partition_existing_candidates([original], unknown)
    assert new_candidates == []
    assert reused == ["draft-agent"]

    exhausted = {
        **unknown,
        "draft-agent": {
            **unknown["draft-agent"],
            "status": "failed",
            "reason": "wave_deadline_exhausted",
        },
        "draft-agent-retry1": {
            "task_id": "task-draft",
            "engine_id": "content_drafting",
            "capability": "content.draft_text",
            "role": "content_drafting specialist",
            "estimated_tokens": 800,
            "status": "failed",
            "reason": "wave_deadline_exhausted",
        },
    }
    with pytest.raises(ValueError, match="preinvoke_retry_exhausted"):
        partition_existing_candidates([original], exhausted)
