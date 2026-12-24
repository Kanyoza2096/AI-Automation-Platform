"""WP9 — adaptive intelligence local proof.

Deterministic local fakes only. No provider, worker, database or production
data is used.
"""
from __future__ import annotations

import pytest

from services.director.orchestration.director_swarm import SwarmAssessmentError
from services.director.orchestration.swarm_planning import SwarmLimits

from tests.reliability.wp9_adaptive_intelligence_harness import (
    WP9_CAPABILITY,
    WP9_ENGINE,
    build_strategic_plan,
    make_gateway,
    run_adaptive_swarm,
    tasks_from_plan,
)


def _assignment(
    task_id: str,
    *,
    engine_id: str = WP9_ENGINE,
    capability: str = WP9_CAPABILITY,
    tokens: int = 800,
    priority: int = 10,
) -> dict:
    return {
        "task_id": task_id,
        "engine_id": engine_id,
        "capability": capability,
        "role": "Evidence specialist",
        "priority": priority,
        "estimated_tokens": tokens,
    }


def _default_limits() -> SwarmLimits:
    return SwarmLimits(
        max_agents=8,
        max_parallel_agents=4,
        max_agents_per_task=3,
        max_total_estimated_tokens=12000,
    )


def test_strategic_plan_decomposes_objective_into_ordered_advisory_steps():
    plan = build_strategic_plan()

    assert plan["schema_version"] == "kdo.director.strategic-plan.v1"
    assert plan["step_count"] == 2
    assert plan["dependency_edge_count"] == 1
    assert plan["steps"][1]["depends_on"] == ["review"]
    assert plan["advisory_only"] is True
    assert plan["execution_started"] is False
    assert plan["tasks_created"] is False
    assert all(step["authority"] == "none" for step in plan["steps"])

    tasks = tasks_from_plan(plan)
    assert [task["task_id"] for task in tasks] == ["review", "recommend"]
    assert tasks[1]["depends_on"] == ["review"]


@pytest.mark.asyncio
async def test_complexity_assessment_selects_registered_specialists_and_spawns():
    plan = build_strategic_plan()
    gateway = make_gateway(
        complexity_score=0.65,
        assignments=[
            _assignment("review"),
            _assignment("recommend", priority=9),
        ],
    )

    result = await run_adaptive_swarm(
        gateway=gateway,
        plan=plan,
        limits=_default_limits(),
    )

    assert result.assessment.complexity_score == 0.65
    assert result.assessment.spawn_recommended is True
    assert len(result.assessment.candidates) == 2
    assert result.plan is not None
    assert len(result.plan.selected) == 2
    assert result.plan.estimated_tokens == 1600
    assert result.wave is not None
    assert result.wave["status"] == "completed"
    assert result.wave["authority"] == "advisory_only"
    assert result.wave["external_actions_permitted"] is False
    assert result.runtime is not None
    assert len(result.runtime.calls) == 2
    assert "registered_native_adapters" in gateway.prompts[0]


@pytest.mark.asyncio
async def test_no_evidence_gap_stops_spawn_and_uses_prior_findings():
    plan = build_strategic_plan()
    gateway = make_gateway(
        complexity_score=0.2,
        spawn_recommended=False,
        assignments=[],
    )

    result = await run_adaptive_swarm(
        gateway=gateway,
        plan=plan,
        limits=_default_limits(),
        existing_agents={
            "agent-previous": {
                "task_id": "review",
                "engine_id": WP9_ENGINE,
                "capability": WP9_CAPABILITY,
                "status": "completed",
                "contribution": {
                    "status": "completed",
                    "summary": "Evidence gap is closed.",
                    "findings": ["The quality evidence is already sufficient."],
                },
            }
        },
    )

    assert result.assessment.spawn_recommended is False
    assert result.plan is None
    assert result.wave is None
    assert result.stopped_reason == "no_evidence_gap"
    assert "The quality evidence is already sufficient." in gateway.prompts[0]


@pytest.mark.asyncio
async def test_unregistered_specialist_is_rejected_before_spawn():
    plan = build_strategic_plan()
    gateway = make_gateway(
        assignments=[
            _assignment("review", engine_id="unknown_engine", capability="admin.execute")
        ],
    )

    with pytest.raises(SwarmAssessmentError, match="outside_registered_scope"):
        await run_adaptive_swarm(
            gateway=gateway,
            plan=plan,
            limits=_default_limits(),
        )


@pytest.mark.asyncio
async def test_completed_assignment_is_not_repeated_in_followup_wave():
    plan = build_strategic_plan()
    gateway = make_gateway(assignments=[_assignment("review")])

    result = await run_adaptive_swarm(
        gateway=gateway,
        plan=plan,
        limits=_default_limits(),
        existing_agents={
            "agent-previous": {
                "task_id": "review",
                "engine_id": WP9_ENGINE,
                "capability": WP9_CAPABILITY,
                "status": "completed",
            }
        },
    )

    assert result.assessment.spawn_recommended is False
    assert result.assessment.candidates == ()
    assert result.plan is None
    assert result.wave is None
    assert result.stopped_reason == "no_evidence_gap"


@pytest.mark.asyncio
async def test_parallel_budget_caps_selected_roster_and_records_stop_reason():
    plan = build_strategic_plan()
    gateway = make_gateway(
        complexity_score=1.0,
        assignments=[
            _assignment("review", tokens=800),
            _assignment("recommend", tokens=800),
        ],
    )
    limits = SwarmLimits(
        max_agents=4,
        max_parallel_agents=1,
        max_agents_per_task=2,
        max_total_estimated_tokens=12000,
    )

    result = await run_adaptive_swarm(gateway=gateway, plan=plan, limits=limits)

    assert result.plan is not None
    assert len(result.plan.selected) == 1
    assert len(result.plan.deferred) == 1
    assert result.plan.max_parallel_agents == 1
    assert "cap_hit:max_parallel_agents" in result.plan.rationale
    assert result.wave is not None
    assert result.wave["status"] == "completed"


@pytest.mark.asyncio
async def test_token_budget_caps_selected_roster_and_records_stop_reason():
    plan = build_strategic_plan()
    gateway = make_gateway(
        complexity_score=1.0,
        assignments=[
            _assignment("review", tokens=800),
            _assignment("recommend", tokens=800),
        ],
    )
    limits = SwarmLimits(
        max_agents=4,
        max_parallel_agents=4,
        max_agents_per_task=2,
        max_total_estimated_tokens=1000,
    )

    result = await run_adaptive_swarm(gateway=gateway, plan=plan, limits=limits)

    assert result.plan is not None
    assert len(result.plan.selected) == 1
    assert len(result.plan.deferred) == 1
    assert result.plan.estimated_tokens == 800
    assert "cap_hit:max_total_estimated_tokens" in result.plan.rationale
