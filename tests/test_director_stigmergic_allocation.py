"""Stigmergic ordering wired into the live colony wave.

The allocator is NOT retired here. Auditing it first showed it does four things -
legality, selection, classification and blocker reporting - and only one of them
is a choice. So the change replaces the *ordering* and leaves every legality
check where it was. These tests pin that: a preference can rank an agent, and can
never admit one.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.director.orchestration.colony import (
    ALLOCATION_MODES,
    CAPABILITY_VERBS,
    ColonyAgent,
    ColonyArtifactView,
    ColonyClaimView,
    ColonySignalView,
    ColonyTask,
    plan_colony_allocation,
    stigmergic_preference,
    work_key,
)
from services.director.orchestration.state_machine import MissionTransitionRejected
from tests.system.colony_integration_harness import (
    make_colony_agent as _agent,
    make_colony_harness as _harness,
)

NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _task(task_id: str, capability: str = "", depends_on: tuple[str, ...] = ()) -> ColonyTask:
    return ColonyTask(task_id=task_id, capability=capability, depends_on=depends_on, status="pending")


def _artifact(
    entry_id: str, kind: str, task_id: str, author_role: str = "", version: int = 1
) -> ColonyArtifactView:
    return ColonyArtifactView(
        entry_id=entry_id,
        kind=kind,
        task_id=task_id,
        author_role=author_role,
        version=version,
        content_summary="summary",
        created_at=NOW.isoformat(),
    )


def _writer(agent_id: str, task_id: str) -> ColonyAgent:
    return ColonyAgent(agent_id=agent_id, task_id=task_id, capability="content_drafting")


# --- the allocator's contract is unchanged ----------------------------------


def test_without_a_preference_the_order_is_the_historical_agent_id_order():
    agents = [_writer("c", "t3"), _writer("a", "t1"), _writer("b", "t2")]
    decision = plan_colony_allocation(
        agents=agents,
        tasks=[
            _task("t1", "content_drafting"),
            _task("t2", "content_drafting"),
            _task("t3", "content_drafting"),
        ],
        max_parallel=2,
    )

    assert [agent.agent_id for agent in decision.selected] == ["a", "b"]


def test_a_preference_moves_an_agent_to_the_front():
    agents = [_writer("a", "t1"), _writer("b", "t2")]
    decision = plan_colony_allocation(
        agents=agents,
        tasks=[_task("t1", "content_drafting"), _task("t2", "content_drafting")],
        max_parallel=1,
        preferred_agent_ids=["b"],
    )

    assert [agent.agent_id for agent in decision.selected] == ["b"]


def test_a_preference_cannot_admit_an_ineligible_agent():
    """The whole safety property: ordering changes, legality does not."""
    agents = [
        ColonyAgent(agent_id="a", task_id="t1", capability="content_drafting", status="completed"),
        _writer("b", "t2"),
    ]
    decision = plan_colony_allocation(
        agents=agents,
        tasks=[_task("t1", "content_drafting"), _task("t2", "content_drafting")],
        max_parallel=2,
        preferred_agent_ids=["a", "b"],
    )

    assert [agent.agent_id for agent in decision.selected] == ["b"]
    assert ("a", "colony_agent_not_spawned") in decision.skipped


def test_a_preference_cannot_override_the_concurrency_ceiling():
    agents = [_writer(letter, f"t{index}") for index, letter in enumerate("abcd", start=1)]
    decision = plan_colony_allocation(
        agents=agents,
        tasks=[_task(f"t{index}", "content_drafting") for index in range(1, 5)],
        max_parallel=1,
        preferred_agent_ids=["d", "c", "b", "a"],
    )

    assert [agent.agent_id for agent in decision.selected] == ["d"]


def test_a_preference_cannot_override_an_open_upstream_blocker():
    agents = [_writer("a", "t2")]
    blocker = ColonySignalView(signal_id="sig-1", kind="blocker", task_id="t1", summary="held")
    decision = plan_colony_allocation(
        agents=agents,
        tasks=[_task("t1", "content_drafting"), _task("t2", "content_drafting", depends_on=("t1",))],
        signals=[blocker],
        preferred_agent_ids=["a"],
    )

    assert decision.selected == ()
    assert decision.deferred == (("a", "colony_upstream_blocker_open"),)


def test_a_preference_cannot_override_a_live_claim():
    agents = [_writer("a", "t1")]
    claim = ColonyClaimView(
        work_key=work_key("t1", "content_drafting"),
        owner_id="other-wave",
        status="active",
        lease_expires_at=(NOW + timedelta(minutes=5)).isoformat(),
    )
    decision = plan_colony_allocation(
        agents=agents,
        tasks=[_task("t1", "content_drafting")],
        claims=[claim],
        now=NOW,
        preferred_agent_ids=["a"],
    )

    assert decision.selected == ()
    assert ("a", "colony_work_claimed_elsewhere") in decision.skipped


# --- what the frontier prefers ----------------------------------------------


def test_an_empty_board_produces_no_preference_so_a_fresh_mission_is_unchanged():
    preferred, frontier = stigmergic_preference(
        agents=[_writer("a", "t1")], tasks=[_task("t1", "content_drafting")], now=NOW
    )

    assert preferred == ()
    assert frontier.idle


def test_evidence_on_a_task_prefers_the_writer_for_that_task():
    agents = [_writer("writer-b", "t2"), _writer("writer-a", "t1")]
    artifacts = [_artifact("art-1", "source", "t1", author_role="knowledge_base")]

    preferred, frontier = stigmergic_preference(
        agents=agents,
        tasks=[_task("t1", "content_drafting"), _task("t2", "content_drafting")],
        artifacts=artifacts,
        now=NOW,
    )

    assert preferred == ("writer-a",)
    assert [item.role_verb for item in frontier.items] == ["draft"]
    assert frontier.items[0].task_id == "t1"


def test_a_draft_with_no_reviewer_capability_is_reported_as_a_gap_not_worked():
    """This is the measured gap: nothing in the registry can critique."""
    agents = [_writer("writer", "t1")]
    artifacts = [_artifact("art-1", "draft", "t1", author_role="content_drafting")]

    preferred, frontier = stigmergic_preference(
        agents=agents, tasks=[_task("t1", "content_drafting")], artifacts=artifacts, now=NOW
    )

    assert preferred == ()
    assert frontier.items == ()
    assert [request.role_verb for request in frontier.recruitment_requests] == ["critique"]
    assert "critique" not in set(CAPABILITY_VERBS.values())


def test_publishing_is_not_in_the_grammar():
    assert "content_publish" not in CAPABILITY_VERBS
    assert "publish" not in set(CAPABILITY_VERBS.values())


def test_an_agent_whose_capability_binds_no_verb_is_never_preferred():
    agents = [ColonyAgent(agent_id="mystery", task_id="t1", capability="unknown_capability")]
    artifacts = [_artifact("art-1", "source", "t1", author_role="knowledge_base")]

    preferred, _ = stigmergic_preference(
        agents=agents, tasks=[_task("t1", "unknown_capability")], artifacts=artifacts, now=NOW
    )

    assert preferred == ()


def test_an_open_blocker_on_the_task_stops_it_recruiting():
    agents = [_writer("writer", "t1")]
    artifacts = [_artifact("art-1", "source", "t1", author_role="knowledge_base")]
    blocker = ColonySignalView(signal_id="sig-1", kind="blocker", task_id="t1", summary="held")

    preferred, frontier = stigmergic_preference(
        agents=agents,
        tasks=[_task("t1", "content_drafting")],
        artifacts=artifacts,
        signals=[blocker],
        now=NOW,
    )

    assert preferred == ()
    assert frontier.items == ()


def test_stale_evidence_stops_recruiting_so_the_preference_empties():
    agents = [_writer("writer", "t1")]
    artifacts = [
        ColonyArtifactView(
            entry_id="art-1",
            kind="source",
            task_id="t1",
            author_role="knowledge_base",
            version=1,
            content_summary="summary",
            created_at=(NOW - timedelta(hours=6)).isoformat(),
        )
    ]

    preferred, frontier = stigmergic_preference(
        agents=agents, tasks=[_task("t1", "content_drafting")], artifacts=artifacts, now=NOW
    )

    assert preferred == ()
    assert "stigmergy_below_threshold" in frontier.reason_codes


# --- live wave --------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_wave_reports_which_mode_actually_applied():
    harness = _harness({"agent-a": _agent("task-1", "content_drafting")})

    result = await harness.run_colony(agent_ids=["agent-a"], idempotency_prefix="mode-0001")

    allocation = result["colony"]["allocation"]
    assert allocation["requested_mode"] == "planned"
    assert allocation["applied_mode"] == "planned"
    assert allocation["stigmergy"] is None
    assert allocation["execution_authority_granted"] is False
    assert allocation["publish_authority_granted"] is False


@pytest.mark.asyncio
async def test_a_fresh_mission_in_stigmergic_mode_falls_back_and_says_so():
    harness = _harness({"agent-a": _agent("task-1", "content_drafting")})

    result = await harness.run_colony(
        agent_ids=["agent-a"], idempotency_prefix="mode-0002", allocation_mode="stigmergic"
    )

    allocation = result["colony"]["allocation"]
    assert allocation["requested_mode"] == "stigmergic"
    assert allocation["applied_mode"] == "planned"
    assert "stigmergy_no_recruited_work" in allocation["reason_codes"]
    assert allocation["stigmergy"] is not None


@pytest.mark.asyncio
async def test_the_live_wave_still_dispatches_in_stigmergic_mode():
    """Falling back must not change what the wave actually does."""
    planned = _harness({"agent-a": _agent("task-1", "content_drafting")})
    stigmergic = _harness({"agent-a": _agent("task-1", "content_drafting")})

    await planned.run_colony(agent_ids=["agent-a"], idempotency_prefix="mode-0004")
    await stigmergic.run_colony(
        agent_ids=["agent-a"], idempotency_prefix="mode-0005", allocation_mode="stigmergic"
    )

    assert len(stigmergic.runtime.calls) == len(planned.runtime.calls) == 1
    assert len(stigmergic.store.claim_attempts) == len(planned.store.claim_attempts)


@pytest.mark.asyncio
async def test_an_unknown_allocation_mode_is_rejected_before_any_work():
    harness = _harness({"agent-a": _agent("task-1", "content_drafting")})

    with pytest.raises(MissionTransitionRejected, match="colony_allocation_mode_unsupported"):
        await harness.run_colony(
            agent_ids=["agent-a"], idempotency_prefix="mode-0003", allocation_mode="swarmy"
        )

    assert harness.store.claim_attempts == []
    assert harness.runtime.calls == []


def test_both_modes_are_declared():
    assert ALLOCATION_MODES == {"planned", "stigmergic"}
