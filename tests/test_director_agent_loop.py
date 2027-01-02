"""The Director-independent agent loop.

Every test here runs the real loop against a board double that enforces the same
rule the database enforces: one active claim per ``task:capability``. That is
what makes "one winner" a property of the system rather than of the test.

No Director is constructed anywhere in this file. That is the point.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from services.director.orchestration.agent_loop import (
    CYCLE_COMPLETED,
    CYCLE_FAILED,
    CYCLE_IDLE,
    ColonyAgentLoop,
    run_colony_agent,
)
from services.director.orchestration.stigmergy import work_key as stigmergy_work_key
from services.director.orchestration.task_board import BoardClaim, BoardTask

NOW = datetime.now(timezone.utc)


class MemoryBoard:
    """Shared state with the durable mutex's semantics.

    Mirrors ``director_colony_claims``: a work_key may have one active claim,
    an expired lease no longer holds, and an attempt_id may only be used once.
    """

    def __init__(self, tasks=(), *, now=NOW, lease_expiry=None):
        self._tasks = {task.task_id: task for task in tasks}
        self._claims: dict[str, dict] = {}
        self._attempt_ids: set[str] = set()
        self.now = now
        self.lease_expiry = lease_expiry
        self.executed: list[str] = []
        self.released: list[str] = []

    # --- BoardSource ---

    async def read_board(self, *, workspace_id: str, mission_id: str):
        tasks = tuple(self._tasks.values())
        claims = tuple(
            BoardClaim(
                task_id=row["task_id"],
                work_key=key,
                owner_id=row["owner_id"],
                status=row["status"],
                lease_expires_at=row["lease_expires_at"],
            )
            for key, row in self._claims.items()
        )
        return tasks, claims

    async def mark_task(self, *, task_id: str, status: str, artifact_id=None) -> None:
        existing = self._tasks[task_id]
        self._tasks[task_id] = BoardTask(
            task_id=existing.task_id,
            capability=existing.capability,
            status=status,
            depends_on=existing.depends_on,
            requires_review=existing.requires_review,
            artifact_id=artifact_id or existing.artifact_id,
        )

    # --- durable claim surface (the same calls the real store exposes) ---

    async def claim_colony_work(
        self, *, workspace_id, mission_id, task_id, work_key, owner_id,
        attempt_id, lease_seconds=180,
    ):
        if attempt_id in self._attempt_ids:
            return None
        current = self._claims.get(work_key)
        if current is not None:
            live = (
                current["status"] == "active"
                and current["lease_expires_at"] is not None
                and current["lease_expires_at"] > self.now
            )
            if live:
                return None
        self._attempt_ids.add(attempt_id)
        self._claims[work_key] = {
            "claim_id": f"clm-{len(self._claims) + 1}",
            "task_id": task_id,
            "owner_id": owner_id,
            "status": "active",
            "lease_expires_at": self.lease_expiry or (self.now + timedelta(seconds=lease_seconds)),
        }
        return {"claim_id": self._claims[work_key]["claim_id"], "status": "active"}

    async def release_colony_work(self, *, claim_id: str, owner_id: str):
        for key, row in self._claims.items():
            if row["claim_id"] == claim_id and row["owner_id"] == owner_id:
                row["status"] = "released"
                self.released.append(key)
                return {"claim_id": claim_id, "status": "released"}
        return None

    # --- assertions helpers ---

    def status_of(self, task_id: str) -> str:
        return self._tasks[task_id].status


def task(task_id, capability, **kwargs):
    return BoardTask(task_id=task_id, capability=capability, **kwargs)


def executor(board, *, artifact_for=None, fail_on=()):
    """A real async executor that records what it ran."""

    async def run(work, *, agent_id, attempt_id):
        if work.task_id in fail_on:
            raise RuntimeError("engine_failed")
        board.executed.append(work.task_id)
        result = {"task_id": work.task_id}
        if artifact_for and work.task_id in artifact_for:
            result["artifact_id"] = artifact_for[work.task_id]
        return result

    return run


def loop(board, *, agent_id, capabilities, executor_fn, **kwargs):
    params = dict(
        agent_id=agent_id,
        workspace_id="ws-1",
        mission_id="ms-1",
        capabilities=capabilities,
        source=board,
        executor=executor_fn,
        claimer=board,
        lease_seconds=60,
        max_attempts=3,
        base_backoff_seconds=0.0,
        max_backoff_seconds=0.0,
        clock=lambda: NOW,
    )
    params.update(kwargs)
    return ColonyAgentLoop(**params)


# --- 1. the mission runs with no Director at all ----------------------------


def test_a_mission_completes_with_no_director_and_no_mission_context():
    """No runtime, no Director, no wave, no mission_context. Just a board."""
    board = MemoryBoard(
        [task("draft", "content_engine"), task("review", "quality_gate")]
    )

    report = asyncio.run(
        run_colony_agent(
            agent_id="agent-a",
            workspace_id="ws-1",
            mission_id="ms-1",
            capabilities=["content_engine", "quality_gate"],
            source=board,
            executor=executor(board),
            claimer=board,
            lease_seconds=60,
            max_cycles=3,
            base_backoff_seconds=0.0,
            max_backoff_seconds=0.0,
        )
    )

    assert report.completed == 2
    assert board.status_of("draft") == "completed"
    assert board.status_of("review") == "completed"
    assert report.to_operator_view()["grants_execution_authority"] is False


def test_the_loop_reaches_a_terminal_state_instead_of_spinning():
    board = MemoryBoard([task("draft", "content_engine")])
    report = asyncio.run(
        loop(board, agent_id="a", capabilities=["content_engine"],
             executor_fn=executor(board)).run(max_cycles=5)
    )

    assert report.completed == 1
    assert report.idle >= 1
    assert report.stopped_reason == "max_cycles"


# --- 2. two agents racing one task: exactly one winner ---------------------


def test_two_agents_racing_one_task_execute_it_once():
    board = MemoryBoard([task("draft", "content_engine")])

    async def race():
        first = loop(board, agent_id="agent-a", capabilities=["content_engine"],
                     executor_fn=executor(board))
        second = loop(board, agent_id="agent-b", capabilities=["content_engine"],
                      executor_fn=executor(board))
        return await asyncio.gather(first.run_once(), second.run_once())

    outcomes = asyncio.run(race())
    statuses = sorted(outcome.status for outcome in outcomes)

    assert statuses == [CYCLE_COMPLETED, CYCLE_IDLE]
    assert board.executed == ["draft"]


def test_a_second_agent_picks_up_different_work_when_one_is_taken():
    board = MemoryBoard(
        [task("draft", "content_engine"), task("draft-2", "content_engine")]
    )

    async def race():
        first = loop(board, agent_id="agent-a", capabilities=["content_engine"],
                     executor_fn=executor(board))
        await first.run_once()
        second = loop(board, agent_id="agent-b", capabilities=["content_engine"],
                      executor_fn=executor(board))
        return await second.run_once()

    outcome = asyncio.run(race())

    assert outcome.status == CYCLE_COMPLETED
    assert sorted(board.executed) == ["draft", "draft-2"]


# --- 3. lease expiry and reclaim -------------------------------------------


def test_work_held_by_a_dead_agent_is_reclaimed_after_lease_expiry():
    board = MemoryBoard([task("draft", "content_engine")])
    board._claims[stigmergy_work_key("draft", "content_engine")] = {
        "claim_id": "clm-dead",
        "task_id": "draft",
        "owner_id": "crashed-agent",
        "status": "active",
        "lease_expires_at": NOW - timedelta(seconds=1),
    }

    report = asyncio.run(
        loop(board, agent_id="agent-a", capabilities=["content_engine"],
             executor_fn=executor(board)).run(max_cycles=1)
    )

    assert report.completed == 1
    assert board.executed == ["draft"]


def test_live_work_is_not_stolen_from_a_healthy_agent():
    board = MemoryBoard([task("draft", "content_engine")])

    async def scenario():
        first = loop(board, agent_id="agent-a", capabilities=["content_engine"],
                     executor_fn=executor(board))
        await first.run_once()
        # first agent still holds a live lease on a *new* task
        board._tasks["draft-2"] = task("draft-2", "content_engine")
        board._claims[stigmergy_work_key("draft-2", "content_engine")] = {
            "claim_id": "clm-live",
            "task_id": "draft-2",
            "owner_id": "agent-a",
            "status": "active",
            "lease_expires_at": NOW + timedelta(minutes=5),
        }
        second = loop(board, agent_id="agent-b", capabilities=["content_engine"],
                      executor_fn=executor(board))
        return await second.run_once()

    outcome = asyncio.run(scenario())

    assert outcome.status == CYCLE_IDLE
    assert "draft-2" not in board.executed


# --- 4. cancellation and recovery ------------------------------------------


def test_cancellation_releases_the_claim_and_records_no_completion():
    board = MemoryBoard([task("draft", "content_engine")])

    async def cancelling_executor(work, *, agent_id, attempt_id):
        raise asyncio.CancelledError()

    async def scenario():
        agent = loop(board, agent_id="agent-a", capabilities=["content_engine"],
                     executor_fn=cancelling_executor)
        with pytest.raises(asyncio.CancelledError):
            await agent.run_once()
        return agent

    asyncio.run(scenario())

    assert board.status_of("draft") == "available"
    assert board.released == [stigmergy_work_key("draft", "content_engine")]
    assert board.executed == []


def test_a_cancelled_run_returns_the_work_to_the_board_for_the_next_agent():
    board = MemoryBoard([task("draft", "content_engine")])

    async def cancelling_executor(work, *, agent_id, attempt_id):
        raise asyncio.CancelledError()

    async def scenario():
        agent = loop(board, agent_id="agent-a", capabilities=["content_engine"],
                     executor_fn=cancelling_executor)
        with pytest.raises(asyncio.CancelledError):
            await agent.run_once()
        healthy = loop(board, agent_id="agent-b", capabilities=["content_engine"],
                       executor_fn=executor(board))
        return await healthy.run_once()

    outcome = asyncio.run(scenario())

    assert outcome.status == CYCLE_COMPLETED
    assert board.executed == ["draft"]


def test_executor_failure_is_reported_and_does_not_complete_the_task():
    board = MemoryBoard([task("draft", "content_engine")])

    outcome = asyncio.run(
        loop(board, agent_id="agent-a", capabilities=["content_engine"],
             executor_fn=executor(board, fail_on={"draft"})).run_once()
    )

    assert outcome.status == CYCLE_FAILED
    assert outcome.reason == "RuntimeError"
    assert board.status_of("draft") == "available"
    assert board.executed == []


# --- 5. autonomous handoff through board state -----------------------------


def test_an_artifact_makes_the_dependent_review_discoverable_by_another_agent():
    """Agent A drafts; Agent B finds and claims the review. Nobody assigns it."""
    board = MemoryBoard(
        [
            task("draft", "content_engine"),
            task("review", "quality_gate", depends_on=("draft",), requires_review=True),
        ]
    )

    async def scenario():
        drafting = loop(board, agent_id="agent-a", capabilities=["content_engine"],
                        executor_fn=executor(board, artifact_for={"draft": "art-1"}))
        await drafting.run_once()

        reviewer = loop(board, agent_id="agent-b", capabilities=["quality_gate"],
                        executor_fn=executor(board))
        return await reviewer.run_once()

    outcome = asyncio.run(scenario())

    assert outcome.status == CYCLE_COMPLETED
    assert outcome.task_id == "review"
    assert board.status_of("review") == "completed"
    assert board.executed == ["draft", "review"]


def test_a_reviewer_cannot_claim_work_whose_prerequisite_is_unfinished():
    board = MemoryBoard(
        [
            task("draft", "content_engine"),
            task("review", "quality_gate", depends_on=("draft",)),
        ]
    )

    outcome = asyncio.run(
        loop(board, agent_id="agent-b", capabilities=["quality_gate"],
             executor_fn=executor(board)).run_once()
    )

    assert outcome.status == CYCLE_IDLE
    assert board.executed == []


# --- 6. discovery confers no authority -------------------------------------


def test_the_loop_never_marks_anything_published():
    board = MemoryBoard([task("publish", "publisher")])
    seen_statuses = []
    original = board.mark_task

    async def recording_mark_task(*, task_id, status, artifact_id=None):
        seen_statuses.append(status)
        await original(task_id=task_id, status=status, artifact_id=artifact_id)

    board.mark_task = recording_mark_task  # type: ignore[method-assign]

    report = asyncio.run(
        run_colony_agent(
            agent_id="agent-a", workspace_id="ws-1", mission_id="ms-1",
            capabilities=["publisher"], source=board,
            executor=executor(board), claimer=board, lease_seconds=60,
            max_cycles=1, base_backoff_seconds=0.0, max_backoff_seconds=0.0,
        )
    )

    assert report.completed == 1
    assert "published" not in seen_statuses
    assert report.to_operator_view()["grants_publish_authority"] is False


def test_the_loop_module_does_not_import_the_director():
    """A Director-free loop must not need the Director to be importable.

    Checked against the parsed module: imports and referenced names, so prose in
    a docstring cannot make this pass or fail.
    """
    import ast
    import inspect

    from services.director.orchestration import agent_loop

    tree = ast.parse(inspect.getsource(agent_loop))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
            imported.extend(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)

    assert not [name for name in imported if "director.api" in name], imported
    referenced = {
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
    } | {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }
    assert "mission_context" not in referenced


def test_an_agent_with_no_matching_capability_does_nothing():
    board = MemoryBoard([task("draft", "content_engine")])
    report = asyncio.run(
        loop(board, agent_id="agent-b", capabilities=["quality_gate"],
             executor_fn=executor(board)).run(max_cycles=2)
    )

    assert report.completed == 0
    assert report.idle == 2
    assert board.executed == []
