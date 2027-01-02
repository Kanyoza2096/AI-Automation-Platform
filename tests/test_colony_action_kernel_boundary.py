"""The colony cannot grant itself permission.

The agent loop moves work. Publishing is authorized by the Action Kernel and by
nothing else. These tests pin the boundary from the colony side: a completed
task, a claimed task and a consensus of agents are all worth exactly nothing to
the kernel.
"""
from __future__ import annotations

import asyncio

import pytest

from services.action_kernel import ActionKernel
from services.director.orchestration.agent_loop import run_colony_agent
from services.director.orchestration.task_board import BoardTask, evaluate_board


class _Board:
    """Minimal board: one publish-capable task, no claims."""

    def __init__(self) -> None:
        self.tasks = [BoardTask("publish-1", "publisher", status="available")]
        self.marked: list[str] = []

    async def read_board(self, *, workspace_id: str, mission_id: str):
        return tuple(self.tasks), ()

    async def mark_task(self, *, task_id: str, status: str, artifact_id=None) -> None:
        self.marked.append(status)

    async def claim_colony_work(self, **_kwargs):
        return {"claim_id": "clm-1", "status": "active"}

    async def release_colony_work(self, **_kwargs):
        return {"status": "released"}


def test_the_kernel_refuses_an_action_it_does_not_govern():
    """Denial carries an identifiable reason, and the colony is not consulted."""
    kernel = ActionKernel(allow_in_memory=True)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            kernel.execute(
                workspace_id="ws-1",
                action_type="not_a_governed_action",
                parameters={"content": "hello"},
            )
        )

    assert "unsupported governed action" in str(excinfo.value)


def test_completing_publish_work_does_not_publish_anything():
    """Finishing a 'publisher' task is a statement about work, not permission."""
    board = _Board()

    async def executor(work, *, agent_id, attempt_id):
        return {"task_id": work.task_id, "artifact_id": "art-1"}

    report = asyncio.run(
        run_colony_agent(
            agent_id="agent-a", workspace_id="ws-1", mission_id="ms-1",
            capabilities=["publisher"], source=board, executor=executor,
            claimer=board, lease_seconds=60, max_cycles=1,
            base_backoff_seconds=0.0, max_backoff_seconds=0.0,
        )
    )

    assert report.completed == 1
    # The only state the loop wrote is task completion - no publish status.
    assert board.marked == ["completed"]
    assert report.to_operator_view()["grants_publish_authority"] is False


def test_agent_consensus_does_not_change_what_the_board_offers():
    """Ten agents agreeing is not authorization; the kernel never asks them."""
    view = evaluate_board(
        tasks=[BoardTask("publish-1", "publisher", status="available")],
        agent_capabilities=["publisher"],
    )
    payload = view.to_operator_view()

    assert payload["claimable"][0]["task_id"] == "publish-1"
    assert payload["grants_execution_authority"] is False
    assert payload["grants_publish_authority"] is False
