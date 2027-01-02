"""Discoverable work: what can an agent claim right now, with nobody assigning it.

This is the missing half of self-organization. The colony already had durable
claims (migration 234, one active claim per ``task:capability``) and stigmergic
*preference* over a Director-supplied agent list. What it had no way to do was
answer "is there work here for me?" - so the only entity that could start work
was the Director.

Nothing here assigns anything. It reads the board and reports what an agent is
allowed to pick up; the agent picks, and the database's unique index decides who
wins. Selection is deterministic so two agents racing produce the same candidate
order and the loser gets a clear reason instead of a mystery.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .stigmergy import work_key

#: Task states an agent may still claim.
OPEN_STATUSES = frozenset({"available", "open", "pending"})

#: Task states that make the task itself unclaimable.
CLOSED_STATUSES = frozenset({"completed", "cancelled", "failed"})

#: Dependency states that make a task permanently unreachable until a human acts.
BLOCKING_STATUSES = frozenset({"failed", "cancelled", "blocked"})

#: Why a task was not offered. These are reported, never swallowed.
REASON_NOT_OPEN = "task_not_open"
REASON_UNKNOWN_TASK = "task_unknown"
REASON_DEPENDENCY_BLOCKED = "dependency_blocked"
REASON_DEPENDENCY_UNFINISHED = "dependency_unfinished"
REASON_ALREADY_CLAIMED = "work_claimed_elsewhere"
REASON_CAPABILITY_MISMATCH = "capability_mismatch"

_ORDER_LIMIT = 200


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class BoardTask:
    """One node of the mission's task board."""

    task_id: str
    capability: str
    status: str = "available"
    depends_on: tuple[str, ...] = ()
    requires_review: bool = False
    artifact_id: str | None = None

    @property
    def work_key(self) -> str:
        return work_key(self.task_id, self.capability)


@dataclass(frozen=True)
class BoardClaim:
    """A durable claim row. Only ``active`` and unexpired claims hold work."""

    task_id: str
    work_key: str
    owner_id: str
    status: str = "active"
    lease_expires_at: datetime | None = None


@dataclass(frozen=True)
class ClaimableWork:
    """Work an agent may claim. ``reason`` says why it is offerable."""

    task_id: str
    capability: str
    work_key: str
    requires_review: bool = False
    artifact_id: str | None = None
    reason: str = "task_open"
    claim_id: str | None = None

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "capability": self.capability,
            "work_key": self.work_key,
            "requires_review": self.requires_review,
            "artifact_id": self.artifact_id,
            "reason": self.reason,
            "claim_id": self.claim_id,
        }


@dataclass(frozen=True)
class BoardView:
    claimable: tuple[ClaimableWork, ...] = ()
    held: tuple[dict[str, str], ...] = ()
    blocked: tuple[dict[str, str], ...] = ()
    counts: Mapping[str, int] = field(default_factory=dict)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "claimable": [item.to_operator_view() for item in self.claimable],
            "held": [dict(item) for item in self.held],
            "blocked": [dict(item) for item in self.blocked],
            "counts": dict(self.counts),
            # Discovery is not authorization. Stated on every read so a caller
            # can never mistake a claimable task for a permitted action.
            "grants_execution_authority": False,
            "grants_publish_authority": False,
        }


def live_claims(
    claims: Sequence[BoardClaim], *, now: datetime | None = None
) -> dict[str, BoardClaim]:
    """Claims that currently hold work, keyed by ``work_key``.

    An expired lease is not holding anything: a crashed worker must not keep
    work reserved forever, and the task becomes claimable again.
    """
    moment = now or datetime.now(timezone.utc)
    held: dict[str, BoardClaim] = {}
    for claim in claims:
        if claim.status != "active":
            continue
        expires = claim.lease_expires_at
        if expires is None or expires <= moment:
            continue
        held[claim.work_key] = claim
    return held


def _dependency_depth(
    task_id: str, by_id: Mapping[str, BoardTask]
) -> int:
    """Longest chain behind this task. Keeps prerequisites ahead of dependants."""
    seen: set[str] = set()
    frontier = [task_id]
    depth = 0
    while frontier:
        current = frontier.pop()
        task = by_id.get(current)
        if task is None or current in seen:
            continue
        seen.add(current)
        if task.depends_on:
            depth += 1
            frontier.extend(task.depends_on)
    return depth


def evaluate_board(
    *,
    tasks: Sequence[BoardTask],
    claims: Sequence[BoardClaim] = (),
    agent_capabilities: Sequence[str] = (),
    now: datetime | None = None,
) -> BoardView:
    """Everything an agent can claim, everything held, and why the rest is not.

    ``agent_capabilities`` empty means "show all open work" - used by operator
    reads. A specific agent passes its own capabilities and sees only its work.
    """
    moment = now or datetime.now(timezone.utc)
    held = live_claims(claims, now=moment)
    by_id = {task.task_id: task for task in tasks}
    capabilities = {str(value).strip() for value in agent_capabilities if str(value).strip()}

    claimable: list[ClaimableWork] = []
    held_view: list[dict[str, str]] = []
    blocked: list[dict[str, str]] = []

    for task in tasks:
        key = task.work_key
        holder = held.get(key)
        if holder is not None:
            held_view.append(
                {"task_id": task.task_id, "work_key": key, "owner_id": holder.owner_id,
                 "reason": REASON_ALREADY_CLAIMED}
            )
            continue
        if task.status in CLOSED_STATUSES or task.status not in OPEN_STATUSES:
            blocked.append(
                {"task_id": task.task_id, "work_key": key, "reason": REASON_NOT_OPEN}
            )
            continue

        unfinished: list[str] = []
        permanently: list[str] = []
        for dependency in task.depends_on:
            upstream = by_id.get(dependency)
            if upstream is None:
                permanently.append(REASON_UNKNOWN_TASK)
            elif upstream.status in BLOCKING_STATUSES:
                permanently.append(REASON_DEPENDENCY_BLOCKED)
            elif upstream.status != "completed":
                unfinished.append(dependency)
        if permanently:
            blocked.append(
                {"task_id": task.task_id, "work_key": key, "reason": permanently[0]}
            )
            continue
        if unfinished:
            blocked.append(
                {"task_id": task.task_id, "work_key": key,
                 "reason": f"{REASON_DEPENDENCY_UNFINISHED}:{unfinished[0]}"}
            )
            continue
        if capabilities and str(task.capability).strip() not in capabilities:
            blocked.append(
                {"task_id": task.task_id, "work_key": key,
                 "reason": REASON_CAPABILITY_MISMATCH}
            )
            continue

        claimable.append(
            ClaimableWork(
                task_id=task.task_id,
                capability=task.capability,
                work_key=key,
                requires_review=task.requires_review,
                artifact_id=task.artifact_id,
            )
        )

    claimable.sort(key=lambda item: (_dependency_depth(item.task_id, by_id), item.task_id))
    claimable = claimable[:_ORDER_LIMIT]

    counts = {
        "tasks": len(tasks),
        "claimable": len(claimable),
        "held": len(held_view),
        "blocked": len(blocked),
        "review_pending": len([item for item in claimable if item.requires_review]),
    }
    return BoardView(
        claimable=tuple(claimable),
        held=tuple(held_view),
        blocked=tuple(blocked),
        counts=counts,
    )


async def claim_from_board(
    store: Any,
    *,
    workspace_id: str,
    mission_id: str,
    agent_id: str,
    capability: str,
    attempt_id: str,
    lease_seconds: int = 180,
    tasks: Sequence[BoardTask],
    claims: Sequence[BoardClaim] = (),
    now: datetime | None = None,
) -> ClaimableWork | None:
    """Claim the best piece of work this agent is qualified for.

    Returns ``None`` when there is nothing to do - which is a normal answer, not
    an error. Losing a race to another agent is also normal: the database's
    unique index rejects the second claim and this returns ``None`` rather than
    retrying, because retrying a lost race is how duplicate work happens.

    Authorization is untouched: claiming work is not permission to perform a
    restricted action, and every external action still goes to the Action Kernel.
    """
    view = evaluate_board(
        tasks=tasks, claims=claims, agent_capabilities=(capability,), now=now
    )
    for item in view.claimable:
        if item.capability != capability:
            continue
        result = await store.claim_colony_work(
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=item.task_id,
            work_key=item.work_key,
            owner_id=agent_id,
            attempt_id=attempt_id,
            lease_seconds=lease_seconds,
        )
        if not result:
            return None
        claim_id = str(result.get("claim_id") or "").strip() or None
        return replace(item, claim_id=claim_id)
    return None
