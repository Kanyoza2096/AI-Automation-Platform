"""Discovery without an assigner.

These tests exercise the question the system could not previously ask: *is there
work here for me?* Everything runs against real code; only the durable store is
doubled, because it is a database boundary and the unique index that arbitrates
races lives there, not here.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from services.director.orchestration.stigmergy import work_key as stigmergy_work_key
from services.director.orchestration.task_board import (
    BoardClaim,
    BoardTask,
    REASON_ALREADY_CLAIMED,
    REASON_CAPABILITY_MISMATCH,
    REASON_DEPENDENCY_BLOCKED,
    REASON_DEPENDENCY_UNFINISHED,
    REASON_NOT_OPEN,
    claim_from_board,
    evaluate_board,
    live_claims,
)

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)


def later(seconds: int) -> datetime:
    return NOW + timedelta(seconds=seconds)


class RecordingStore:
    """Minimal durable-claim double. ``accept`` simulates losing the race."""

    def __init__(self, accept: bool = True) -> None:
        self.accept = accept
        self.calls: list[dict[str, object]] = []

    async def claim_colony_work(self, **kwargs: object) -> dict[str, object] | None:
        self.calls.append(kwargs)
        if not self.accept:
            return None
        return {"claim_id": "clm-1", "status": "active"}


def task(task_id: str, capability: str, **kwargs: object) -> BoardTask:
    return BoardTask(task_id=task_id, capability=capability, **kwargs)  # type: ignore[arg-type]


# --- discovery --------------------------------------------------------------


def test_an_agent_finds_work_matching_its_capability():
    view = evaluate_board(
        tasks=[task("t1", "content_engine"), task("t2", "quality_gate")],
        agent_capabilities=["quality_gate"],
        now=NOW,
    )

    assert [item.task_id for item in view.claimable] == ["t2"]
    assert view.counts["claimable"] == 1


def test_no_agent_capabilities_means_show_all_open_work():
    view = evaluate_board(
        tasks=[task("t1", "content_engine"), task("t2", "quality_gate")], now=NOW
    )

    assert [item.task_id for item in view.claimable] == ["t1", "t2"]


def test_work_for_another_capability_is_reported_not_hidden():
    view = evaluate_board(
        tasks=[task("t1", "content_engine")],
        agent_capabilities=["quality_gate"],
        now=NOW,
    )

    assert view.claimable == ()
    assert view.blocked[0]["reason"] == REASON_CAPABILITY_MISMATCH


def test_an_already_claimed_task_is_held_not_claimable():
    view = evaluate_board(
        tasks=[task("t1", "content_engine")],
        claims=[BoardClaim("t1", stigmergy_work_key("t1", "content_engine"), "agent-a",
                           "active", later(60))],
        agent_capabilities=["content_engine"],
        now=NOW,
    )

    assert view.claimable == ()
    assert view.held[0]["owner_id"] == "agent-a"
    assert view.held[0]["reason"] == REASON_ALREADY_CLAIMED


def test_an_expired_lease_returns_the_work_to_the_board():
    """A crashed worker must not reserve work forever."""
    view = evaluate_board(
        tasks=[task("t1", "content_engine")],
        claims=[BoardClaim("t1", stigmergy_work_key("t1", "content_engine"), "dead-agent",
                           "active", later(-1))],
        agent_capabilities=["content_engine"],
        now=NOW,
    )

    assert [item.task_id for item in view.claimable] == ["t1"]
    assert view.held == ()


def test_a_released_claim_does_not_hold_work():
    held = live_claims(
        [BoardClaim("t1", "t1:content_engine", "agent-a", "released", later(600))], now=NOW
    )
    assert held == {}


def test_a_claim_with_no_expiry_is_not_treated_as_live():
    """Fail closed: an unbounded claim would strand work permanently."""
    assert live_claims([BoardClaim("t1", "t1:content_engine", "a", "active", None)], now=NOW) == {}


def test_completed_and_failed_tasks_are_not_offered():
    view = evaluate_board(
        tasks=[
            task("t1", "content_engine", status="completed"),
            task("t2", "content_engine", status="failed"),
            task("t3", "content_engine", status="available"),
        ],
        now=NOW,
    )

    assert [item.task_id for item in view.claimable] == ["t3"]
    assert {row["reason"] for row in view.blocked} == {REASON_NOT_OPEN}


# --- dependencies -----------------------------------------------------------


def test_a_dependant_waits_for_its_prerequisite():
    view = evaluate_board(
        tasks=[
            task("draft", "content_engine", status="completed"),
            task("review", "quality_gate", depends_on=("draft",)),
        ],
        agent_capabilities=["quality_gate"],
        now=NOW,
    )

    assert [item.task_id for item in view.claimable] == ["review"]


def test_an_unfinished_prerequisite_blocks_but_is_not_permanent():
    view = evaluate_board(
        tasks=[
            task("draft", "content_engine", status="available"),
            task("review", "quality_gate", depends_on=("draft",)),
        ],
        now=NOW,
    )

    reasons = {row["task_id"]: row["reason"] for row in view.blocked}
    assert reasons["review"] == f"{REASON_DEPENDENCY_UNFINISHED}:draft"


def test_a_failed_prerequisite_blocks_permanently():
    view = evaluate_board(
        tasks=[
            task("draft", "content_engine", status="failed"),
            task("review", "quality_gate", depends_on=("draft",)),
        ],
        now=NOW,
    )

    reasons = {row["task_id"]: row["reason"] for row in view.blocked}
    assert reasons["review"] == REASON_DEPENDENCY_BLOCKED


def test_deeper_tasks_are_offered_after_shallower_ones():
    """Depth beats alphabetical order, so a chain is walked from its root.

    ``a-deep`` sorts first by name but sits behind a completed chain, so a
    caller that simply takes the first item would start mid-pipeline.
    """
    view = evaluate_board(
        tasks=[
            task("a-deep", "content_engine", depends_on=("b-mid",)),
            task("b-mid", "content_engine", status="completed"),
            task("y-shallow", "content_engine"),
        ],
        now=NOW,
    )

    assert [item.task_id for item in view.claimable] == ["y-shallow", "a-deep"]


def test_a_prerequisite_that_is_still_open_is_not_claimable_alongside_its_dependant():
    view = evaluate_board(
        tasks=[
            task("draft", "content_engine"),
            task("review", "quality_gate", depends_on=("draft",)),
        ],
        now=NOW,
    )

    assert [item.task_id for item in view.claimable] == ["draft"]


# --- review becomes discoverable work --------------------------------------


def test_a_review_requirement_is_visible_as_its_own_work():
    view = evaluate_board(
        tasks=[task("review-1", "quality_gate", requires_review=True, artifact_id="art-1")],
        agent_capabilities=["quality_gate"],
        now=NOW,
    )

    item = view.claimable[0]
    assert item.requires_review is True
    assert item.artifact_id == "art-1"
    assert view.counts["review_pending"] == 1


def test_discovery_never_grants_authority():
    view = evaluate_board(tasks=[task("t1", "publisher")], now=NOW)
    payload = view.to_operator_view()

    assert payload["grants_execution_authority"] is False
    assert payload["grants_publish_authority"] is False


# --- the claim itself -------------------------------------------------------


def test_claiming_uses_the_same_work_key_the_wave_uses():
    view = evaluate_board(tasks=[task("t1", "content_engine")], now=NOW)
    assert view.claimable[0].work_key == stigmergy_work_key("t1", "content_engine")


def test_an_agent_claims_the_best_work_it_is_qualified_for():
    store = RecordingStore()
    claimed = asyncio.run(
        claim_from_board(
            store,
            workspace_id="ws-1",
            mission_id="ms-1",
            agent_id="agent-a",
            capability="quality_gate",
            attempt_id="att-1",
            tasks=[task("draft", "content_engine"), task("review", "quality_gate")],
            now=NOW,
        )
    )

    assert claimed is not None and claimed.task_id == "review"
    assert store.calls[0]["work_key"] == stigmergy_work_key("review", "quality_gate")


def test_losing_the_race_returns_nothing_and_does_not_retry():
    """Retrying a lost claim is how duplicate work happens."""
    store = RecordingStore(accept=False)
    claimed = asyncio.run(
        claim_from_board(
            store,
            workspace_id="ws-1",
            mission_id="ms-1",
            agent_id="agent-b",
            capability="quality_gate",
            attempt_id="att-2",
            tasks=[task("review", "quality_gate"), task("review2", "quality_gate")],
            now=NOW,
        )
    )

    assert claimed is None
    assert len(store.calls) == 1


def test_no_work_for_this_agent_makes_no_store_call():
    store = RecordingStore()
    claimed = asyncio.run(
        claim_from_board(
            store,
            workspace_id="ws-1",
            mission_id="ms-1",
            agent_id="agent-a",
            capability="quality_gate",
            attempt_id="att-3",
            tasks=[task("draft", "content_engine")],
            now=NOW,
        )
    )

    assert claimed is None
    assert store.calls == []


@pytest.mark.parametrize("attempt", ["att-a", "att-b"])
def test_two_agents_racing_produce_the_same_candidate_order(attempt):
    """Deterministic order is what makes a race resolvable, not random."""
    tasks = [task("b-task", "quality_gate"), task("a-task", "quality_gate")]
    view = evaluate_board(tasks=tasks, agent_capabilities=["quality_gate"], now=NOW)
    assert [item.task_id for item in view.claimable] == ["a-task", "b-task"]
