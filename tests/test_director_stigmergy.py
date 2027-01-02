"""Behavioural tests for stigmergic work coordination."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.director.orchestration.stigmergy import (
    REASON_BELOW_THRESHOLD,
    REASON_BUDGET_EXHAUSTED,
    REASON_CHAIN_DEPTH_EXHAUSTED,
    REASON_FRONTIER_TRUNCATED,
    REASON_IDLE_NO_STIMULUS,
    REASON_NO_DISTINCT_AUTHOR,
    REASON_QUARANTINED,
    REASON_UNBOUND_VERB,
    REASON_UPSTREAM_BLOCKER,
    StigmergyPolicy,
    Trace,
    build_work_frontier,
    reinforcement_ratio,
    select_work,
    stimulus_for,
    work_key,
)

NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def at(seconds_ago: int) -> str:
    return (NOW - timedelta(seconds=seconds_ago)).isoformat()


def trace(artifact_id: str, kind: str, task_id: str = "t1", **kwargs) -> Trace:
    return Trace(
        artifact_id=artifact_id,
        task_id=task_id,
        kind=kind,
        created_at=kwargs.pop("created_at", at(0)),
        **kwargs,
    )


# --- the grammar ------------------------------------------------------------


def test_draft_recruits_a_critic_and_nothing_else():
    frontier = build_work_frontier([trace("a1", "draft", author_role="writer")], now=NOW)

    assert [item.role_verb for item in frontier.items] == ["critique"]
    assert frontier.items[0].task_id == "t1"
    assert frontier.items[0].source_artifact_ids == ("a1",)
    assert not frontier.idle


def test_verdict_is_terminal_so_the_colony_goes_quiet():
    frontier = build_work_frontier(
        [trace("a1", "source", created_at=at(500)),
         trace("a2", "draft", created_at=at(400)),
         trace("a3", "critique", created_at=at(300)),
         trace("a4", "revision", created_at=at(200)),
         trace("a5", "verdict", created_at=at(100))],
        now=NOW,
    )

    assert frontier.idle
    assert frontier.items == ()
    assert REASON_IDLE_NO_STIMULUS in frontier.reason_codes


def test_source_recruits_a_writer():
    frontier = build_work_frontier([trace("a1", "source")], now=NOW)

    assert [item.role_verb for item in frontier.items] == ["draft"]


def test_finding_recruits_nothing_because_it_is_a_recorded_outcome():
    frontier = build_work_frontier([trace("a1", "finding")], now=NOW)

    assert frontier.idle


# --- consumption ------------------------------------------------------------


def test_a_used_trace_stops_pulling():
    traces = [
        trace("a1", "draft", created_at=at(600)),
        trace("a2", "critique", created_at=at(300)),
    ]
    frontier = build_work_frontier(traces, now=NOW)

    # draft -> critique is answered, critique -> revision is the only pull
    assert [item.role_verb for item in frontier.items] == ["revision"]
    assert frontier.items[0].source_artifact_ids == ("a2",)


def test_an_earlier_critique_does_not_consume_a_later_draft():
    traces = [
        trace("a1", "critique", created_at=at(600)),
        trace("a2", "draft", created_at=at(300)),
    ]
    frontier = build_work_frontier(traces, now=NOW)

    verbs = {item.role_verb for item in frontier.items}
    assert "critique" in verbs


# --- decay ------------------------------------------------------------------


def test_stimulus_halves_at_the_half_life():
    policy = StigmergyPolicy(half_life_seconds=600)
    fresh = trace("a1", "draft", created_at=at(0))
    aged = trace("a2", "draft", created_at=at(600))

    assert stimulus_for(fresh, now=NOW, policy=policy) == pytest.approx(1.0)
    assert stimulus_for(aged, now=NOW, policy=policy) == pytest.approx(0.5, abs=1e-9)


def test_a_stale_trace_falls_below_the_threshold_and_is_not_dispatchable():
    policy = StigmergyPolicy(half_life_seconds=60, threshold=0.25)
    frontier = build_work_frontier(
        [trace("a1", "draft", created_at=at(600))], now=NOW, policy=policy
    )

    assert frontier.items == ()
    assert [item.work_key for item in frontier.blocked] == [work_key("t1", "critique")]
    assert frontier.blocked[0].reason_codes == (REASON_BELOW_THRESHOLD,)
    assert not frontier.blocked[0].dispatchable


def test_a_trace_without_a_timestamp_is_treated_as_fresh_but_unproven():
    policy = StigmergyPolicy()
    anonymous = Trace(artifact_id="a1", task_id="t1", kind="draft", created_at="")

    assert stimulus_for(anonymous, now=NOW, policy=policy) == policy.base_stimulus


# --- reinforcement ----------------------------------------------------------


def test_two_unresolved_critiques_pull_a_revision_twice_as_hard():
    one = build_work_frontier(
        [trace("a1", "draft"), trace("a2", "critique", created_at=at(10))], now=NOW
    )
    two = build_work_frontier(
        [trace("a1", "draft"), trace("a2", "critique", created_at=at(10)),
         trace("a3", "critique", created_at=at(5))],
        now=NOW,
    )

    single = next(item.stimulus for item in one.items if item.role_verb == "revision")
    double = next(item.stimulus for item in two.items if item.role_verb == "revision")
    assert double > single
    assert double == pytest.approx(single * 2, rel=0.05)


def test_reinforcement_ratio_identifies_the_under_served_task():
    traces = [
        trace("a1", "draft", task_id="t1"),
        trace("a2", "draft", task_id="t2", created_at=at(500)),
        trace("a3", "draft", task_id="t3", created_at=at(500)),
    ]
    frontier = build_work_frontier(traces, now=NOW, policy=StigmergyPolicy(half_life_seconds=300))

    assert reinforcement_ratio(frontier, task_id="t1", role_verb="critique") > 1.5
    assert reinforcement_ratio(frontier, task_id="t2", role_verb="critique") <= 1.0 + 1e-9


# --- the governor -----------------------------------------------------------


def test_outcome_unknown_work_is_quarantined_and_never_re_offered():
    frontier = build_work_frontier(
        [trace("a1", "draft")],
        now=NOW,
        quarantined_work_keys=[work_key("t1", "critique")],
    )

    assert frontier.items == ()
    assert frontier.quarantined_work_keys == (work_key("t1", "critique"),)
    assert [item.reason_codes for item in frontier.blocked] == [(REASON_QUARANTINED,)]
    assert frontier.automatic_retry_permitted is False


def test_a_runaway_revision_loop_is_clamped_by_chain_depth():
    policy = StigmergyPolicy(max_chain_length=4)
    traces = [trace(f"a{i}", kind, created_at=at(100 - i)) for i, kind in
              enumerate(["source", "draft", "critique", "revision"])]
    frontier = build_work_frontier(traces, now=NOW, policy=policy)

    assert frontier.items == ()
    assert frontier.blocked[0].reason_codes == (REASON_CHAIN_DEPTH_EXHAUSTED,)
    assert frontier.blocked[0].chain_depth == 4


def test_an_exhausted_budget_blocks_dispatch_without_dropping_the_work():
    frontier = build_work_frontier(
        [trace("a1", "draft")], now=NOW, budget_remaining_seconds=5
    )

    assert frontier.items == ()
    assert frontier.blocked[0].reason_codes == (REASON_BUDGET_EXHAUSTED,)


def test_an_upstream_blocker_stops_the_task_recruiting():
    frontier = build_work_frontier(
        [trace("a1", "draft")], now=NOW, blocked_task_ids=["t1"]
    )

    assert frontier.items == ()
    assert frontier.blocked[0].reason_codes == (REASON_UPSTREAM_BLOCKER,)


def test_the_frontier_is_capped():
    traces = [trace(f"a{i}", "draft", task_id=f"t{i}") for i in range(20)]
    frontier = build_work_frontier(
        traces, now=NOW, policy=StigmergyPolicy(max_frontier_items=3)
    )

    assert len(frontier.items) == 3
    assert REASON_FRONTIER_TRUNCATED in frontier.reason_codes


def test_highest_stimulus_sorts_first():
    traces = [
        trace("a1", "draft", task_id="stale", created_at=at(800)),
        trace("a2", "draft", task_id="fresh", created_at=at(0)),
    ]
    frontier = build_work_frontier(traces, now=NOW, policy=StigmergyPolicy(half_life_seconds=300))

    assert frontier.items[0].task_id == "fresh"


# --- recruitment ------------------------------------------------------------


def test_a_verb_no_agent_binds_becomes_a_gap_not_dispatchable_work():
    frontier = build_work_frontier(
        [trace("a1", "draft")], now=NOW, bound_verbs={"draft"}
    )

    assert frontier.items == ()
    assert [request.role_verb for request in frontier.recruitment_requests] == ["critique"]
    assert frontier.recruitment_requests[0].reason_code == REASON_UNBOUND_VERB
    assert not frontier.idle


def test_a_writer_cannot_be_the_theologian_who_reviews_the_writer():
    frontier = build_work_frontier(
        [trace("a1", "draft", author_role="writer")],
        now=NOW,
        bound_verbs={"critique"},
        role_by_verb={"critique": ("writer",)},
    )

    assert frontier.items == ()
    assert frontier.blocked[0].reason_codes == (REASON_NO_DISTINCT_AUTHOR,)
    assert frontier.blocked[0].excluded_author_roles == ("writer",)


def test_a_distinct_reviewer_role_is_dispatchable():
    frontier = build_work_frontier(
        [trace("a1", "draft", author_role="writer")],
        now=NOW,
        bound_verbs={"critique"},
        role_by_verb={"critique": ("writer", "theologian")},
    )

    assert [item.role_verb for item in frontier.items] == ["critique"]
    assert frontier.items[0].excluded_author_roles == ("writer",)


# --- self-selection ---------------------------------------------------------


def test_an_agent_picks_the_strongest_work_it_can_do_without_asking_anyone():
    frontier = build_work_frontier(
        [trace("a1", "draft", task_id="hot", created_at=at(0)),
         trace("a2", "source", task_id="cold", created_at=at(600))],
        now=NOW,
        policy=StigmergyPolicy(half_life_seconds=300),
    )

    picked = select_work(frontier, agent_verbs={"draft", "critique"})
    assert picked is not None
    assert picked.task_id == "hot"
    assert picked.role_verb == "critique"


def test_an_agent_cannot_pick_work_it_is_excluded_from():
    frontier = build_work_frontier(
        [trace("a1", "draft", author_role="writer")],
        now=NOW,
        bound_verbs={"critique"},
        role_by_verb={"critique": ("writer", "theologian")},
    )

    assert select_work(frontier, agent_verbs={"critique"}, agent_role="writer") is None
    assert select_work(frontier, agent_verbs={"critique"}, agent_role="theologian") is not None


def test_an_agent_with_no_matching_verb_picks_nothing():
    frontier = build_work_frontier([trace("a1", "draft")], now=NOW)

    assert select_work(frontier, agent_verbs={"draft"}) is None


def test_preference_breaks_a_stimulus_tie_deterministically():
    traces = [trace("a1", "draft", task_id="t1"), trace("a2", "source", task_id="t2")]
    frontier = build_work_frontier(traces, now=NOW)

    picked = select_work(frontier, agent_verbs={"draft", "critique"}, prefer=["draft"])
    assert picked is not None and picked.role_verb == "draft"
    picked = select_work(frontier, agent_verbs={"draft", "critique"}, prefer=["critique"])
    assert picked is not None and picked.role_verb == "critique"


def test_replay_over_the_same_board_state_makes_the_same_choice():
    traces = [trace(f"a{i}", "draft", task_id=f"t{i}") for i in range(5)]
    first = build_work_frontier(traces, now=NOW)
    second = build_work_frontier(traces, now=NOW)

    assert first.to_operator_view() == second.to_operator_view()
    first_pick = select_work(first, agent_verbs={"critique"})
    second_pick = select_work(second, agent_verbs={"critique"})
    assert first_pick is not None and second_pick is not None
    assert first_pick.work_key == second_pick.work_key


# --- authority --------------------------------------------------------------

def test_coordination_never_carries_authority():
    frontier = build_work_frontier([trace("a1", "draft")], now=NOW)
    view = frontier.to_operator_view()

    assert frontier.execution_authority_granted is False
    assert frontier.publish_authority_granted is False
    assert frontier.verification_granted is False
    assert view["execution_authority_granted"] is False
    assert view["publish_authority_granted"] is False
    assert view["verification_granted"] is False
    assert view["automatic_retry_permitted"] is False


def test_an_unsupported_trace_kind_is_rejected_at_construction():
    with pytest.raises(ValueError, match="stigmergy_trace_kind_unsupported"):
        Trace(artifact_id="a1", task_id="t1", kind="approval")


def test_policy_bounds_are_validated():
    with pytest.raises(ValueError, match="stigmergy_half_life_invalid"):
        StigmergyPolicy(half_life_seconds=0)
    with pytest.raises(ValueError, match="stigmergy_frontier_limit_invalid"):
        StigmergyPolicy(max_frontier_items=1000)


# --- does the loop actually terminate? --------------------------------------


def test_a_colony_works_a_thread_to_a_verdict_and_then_goes_quiet():
    """The whole point: no scheduler, and the work still finishes.

    Each round an agent picks its own next task from the medium, does it, and
    leaves a trace. Nobody assigns anything.
    """
    board: list[Trace] = [trace("s1", "source", created_at=at(500))]
    clock = 400
    produced: list[str] = []

    for _ in range(10):
        frontier = build_work_frontier(
            board, now=NOW, policy=StigmergyPolicy(half_life_seconds=3600)
        )
        item = select_work(frontier, agent_verbs={"draft", "critique", "revision", "verdict"})
        if item is None:
            break
        produced.append(item.role_verb)
        clock -= 10
        board.append(
            Trace(
                artifact_id=f"n{len(board)}",
                task_id=item.task_id,
                kind=item.role_verb,
                author_role=f"agent-{item.role_verb}",
                created_at=at(clock),
            )
        )

    assert produced == ["draft", "critique", "revision", "verdict"]
    assert build_work_frontier(board, now=NOW).idle


def test_the_grammar_is_acyclic_so_the_colony_terminates_without_a_counter():
    """Termination is structural, not a round limit.

    ``verdict`` is terminal and no kind recruits a kind that came before it, so a
    thread cannot loop. ``max_chain_length`` is therefore defence in depth for a
    future grammar extension, not the mechanism that stops this one.
    """
    board: list[Trace] = [trace("s1", "source", created_at=at(900))]
    clock = 800
    rounds = 0

    for _ in range(50):
        frontier = build_work_frontier(board, now=NOW)
        item = select_work(frontier, agent_verbs={"draft", "critique", "revision", "verdict"})
        if item is None:
            break
        rounds += 1
        clock -= 10
        board.append(
            Trace(
                artifact_id=f"n{rounds}",
                task_id=item.task_id,
                kind=item.role_verb,
                created_at=at(clock),
            )
        )

    assert rounds == 4
    assert build_work_frontier(board, now=NOW).idle


def test_an_over_deep_board_is_blocked_for_an_operator_not_worked_forever():
    """If a grammar extension ever makes a thread cyclic, the cap catches it."""
    policy = StigmergyPolicy(max_chain_length=3)
    board = [
        trace("a1", "source", created_at=at(400)),
        trace("a2", "draft", created_at=at(300)),
        trace("a3", "critique", created_at=at(200)),
        trace("a4", "revision", created_at=at(100)),
    ]

    frontier = build_work_frontier(board, now=NOW, policy=policy)

    assert frontier.items == ()
    assert frontier.dispatchable == ()
    assert frontier.blocked[0].reason_codes == (REASON_CHAIN_DEPTH_EXHAUSTED,)
    assert frontier.blocked[0].dispatchable is False
    assert frontier.automatic_retry_permitted is False


def test_a_writer_and_a_reviewer_do_not_take_each_others_work():
    board = [trace("s1", "source", author_role="writer", created_at=at(300))]
    frontier = build_work_frontier(
        board,
        now=NOW,
        bound_verbs={"draft", "critique"},
        role_by_verb={"draft": ("writer",), "critique": ("writer", "theologian")},
    )

    # the writer's own evidence recruits a writer, which it may take
    assert select_work(frontier, agent_verbs={"draft"}, agent_role="writer") is not None

    board.append(trace("d1", "draft", author_role="writer", created_at=at(200)))
    frontier = build_work_frontier(
        board,
        now=NOW,
        bound_verbs={"draft", "critique"},
        role_by_verb={"draft": ("writer",), "critique": ("writer", "theologian")},
    )

    # the review it attracts is off-limits to the writer that wrote the draft
    assert select_work(frontier, agent_verbs={"critique"}, agent_role="writer") is None
    assert select_work(frontier, agent_verbs={"critique"}, agent_role="theologian") is not None
