"""A colony agent that works without being told what to do.

One agent, one loop: read the board, claim the best work it is qualified for,
execute it with whatever executor it was given, record the outcome, repeat.
There is no Director in this path and nothing here needs a Director-built
``mission_context`` - the agent finds its own work.

This is a *worker*, not a coordinator. It assigns nothing, approves nothing and
grants nothing. Concurrency is resolved by the durable claim mutex underneath
(one active claim per ``task:capability``), so two agents racing the same task
produce exactly one execution.

Cancellation is a first-class state, not an afterthought: a claim is released on
cancel and on failure, because a claim held by a dead loop is work that nobody
can do.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence

from .task_board import (
    BoardClaim,
    BoardTask,
    ClaimableWork,
    claim_from_board,
)

#: Cycle outcomes. These are the only things a loop may report.
CYCLE_COMPLETED = "completed"
CYCLE_FAILED = "failed"
CYCLE_IDLE = "idle"
CYCLE_STOPPED = "stopped"

#: Task states this loop writes. Nothing else is invented.
TASK_COMPLETED = "completed"
TASK_AVAILABLE = "available"

#: What an engine adapter or the store may raise while work is in flight. An
#: error outside this tuple is a bug in the loop and should crash it loudly
#: rather than be swallowed into a "task failed" record.
WORK_ERRORS: tuple[type[BaseException], ...] = (
    RuntimeError,
    ValueError,
    KeyError,
    TypeError,
    OSError,
    TimeoutError,
)


class BoardSource(Protocol):
    """The shared environmental state an agent reacts to.

    Deliberately narrow: read the board, record an outcome. An implementation
    backed by the mission store and one backed by a test double are
    interchangeable, which is how the same loop is testable without a database.
    """

    async def read_board(
        self, *, workspace_id: str, mission_id: str
    ) -> tuple[Sequence[BoardTask], Sequence[BoardClaim]]: ...

    async def mark_task(
        self, *, task_id: str, status: str, artifact_id: str | None = None
    ) -> None: ...


class WorkExecutor(Protocol):
    """Executes claimed work. Wraps the existing engine/executor path."""

    def __call__(
        self, work: ClaimableWork, *, agent_id: str, attempt_id: str
    ) -> Awaitable[Mapping[str, Any]]: ...


@dataclass(frozen=True)
class CycleOutcome:
    status: str
    task_id: str | None = None
    work_key: str | None = None
    artifact_id: str | None = None
    reason: str | None = None

    @property
    def did_work(self) -> bool:
        return self.status in (CYCLE_COMPLETED, CYCLE_FAILED)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "task_id": self.task_id,
            "work_key": self.work_key,
            "artifact_id": self.artifact_id,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LoopReport:
    cycles: int = 0
    completed: int = 0
    failed: int = 0
    idle: int = 0
    outcomes: tuple[CycleOutcome, ...] = ()
    stopped_reason: str = ""

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "cycles": self.cycles,
            "completed": self.completed,
            "failed": self.failed,
            "idle": self.idle,
            "stopped_reason": self.stopped_reason,
            "outcomes": [item.to_operator_view() for item in self.outcomes],
            # The loop moves work; it never confers permission to act on it.
            "grants_execution_authority": False,
            "grants_publish_authority": False,
        }


async def _noop_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


class ColonyAgentLoop:
    """One agent discovering and completing colony work."""

    def __init__(
        self,
        *,
        agent_id: str,
        workspace_id: str,
        mission_id: str,
        capabilities: Sequence[str],
        source: BoardSource,
        executor: WorkExecutor,
        claimer: Any,
        lease_seconds: int,
        max_attempts: int = 3,
        base_backoff_seconds: float = 0.5,
        max_backoff_seconds: float = 30.0,
        sleeper: Callable[[float], Awaitable[None]] = _noop_sleep,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not str(agent_id or "").strip():
            raise ValueError("agent_loop_agent_id_required")
        if not str(workspace_id or "").strip() or not str(mission_id or "").strip():
            raise ValueError("agent_loop_scope_required")
        if not list(capabilities):
            raise ValueError("agent_loop_capability_required")
        if not isinstance(lease_seconds, int) or lease_seconds <= 0:
            raise ValueError("agent_loop_lease_invalid")
        if not isinstance(max_attempts, int) or max_attempts <= 0:
            raise ValueError("agent_loop_max_attempts_invalid")
        if base_backoff_seconds < 0 or max_backoff_seconds < base_backoff_seconds:
            raise ValueError("agent_loop_backoff_invalid")
        self._agent_id = str(agent_id).strip()
        self._workspace_id = str(workspace_id).strip()
        self._mission_id = str(mission_id).strip()
        self._capabilities = tuple(str(value).strip() for value in capabilities)
        self._source = source
        self._executor = executor
        self._claimer = claimer
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts
        self._base_backoff = base_backoff_seconds
        self._max_backoff = max_backoff_seconds
        self._sleep = sleeper
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._cycle = 0
        self._attempts: dict[str, int] = {}

    @property
    def agent_id(self) -> str:
        return self._agent_id

    def _next_attempt_id(self, task_id: str) -> str:
        """Deterministic, so a retried cycle is deduped by the attempt mutex."""
        self._attempts[task_id] = self._attempts.get(task_id, 0) + 1
        return (
            f"{self._mission_id}:{self._agent_id}:{task_id}:"
            f"{self._attempts[task_id]}:{self._cycle}"
        )

    async def _release(self, work: ClaimableWork) -> None:
        release = getattr(self._claimer, "release_colony_work", None)
        if release is None:
            return
        try:
            await release(claim_id=work.claim_id or work.work_key, owner_id=self._agent_id)
        except WORK_ERRORS:
            # Releasing is best effort: the lease will expire and the work will
            # be reclaimed. Raising here would mask the real outcome.
            pass

    async def run_once(self) -> CycleOutcome:
        """One discover -> claim -> execute -> record cycle."""
        self._cycle += 1
        tasks, claims = await self._source.read_board(
            workspace_id=self._workspace_id, mission_id=self._mission_id
        )

        for capability in self._capabilities:
            attempt_id = self._next_attempt_id(f"candidate:{capability}")
            work = await claim_from_board(
                self._claimer,
                workspace_id=self._workspace_id,
                mission_id=self._mission_id,
                agent_id=self._agent_id,
                capability=capability,
                attempt_id=attempt_id,
                lease_seconds=self._lease_seconds,
                tasks=tasks,
                claims=claims,
                now=self._clock(),
            )
            if work is None:
                continue

            try:
                result = await self._executor(
                    work, agent_id=self._agent_id, attempt_id=attempt_id
                )
            except asyncio.CancelledError:
                await self._release(work)
                raise
            except WORK_ERRORS as exc:
                await self._release(work)
                await self._source.mark_task(task_id=work.task_id, status=TASK_AVAILABLE)
                return CycleOutcome(
                    status=CYCLE_FAILED,
                    task_id=work.task_id,
                    work_key=work.work_key,
                    reason=type(exc).__name__,
                )

            artifact_id = None
            if isinstance(result, Mapping):
                raw = result.get("artifact_id")
                artifact_id = str(raw) if raw else None
            await self._source.mark_task(
                task_id=work.task_id, status=TASK_COMPLETED, artifact_id=artifact_id
            )
            await self._release(work)
            return CycleOutcome(
                status=CYCLE_COMPLETED,
                task_id=work.task_id,
                work_key=work.work_key,
                artifact_id=artifact_id,
            )

        return CycleOutcome(status=CYCLE_IDLE)

    async def run(self, *, max_cycles: int | None = None) -> LoopReport:
        """Bounded loop with idle backoff. Cancellation is honoured promptly."""
        outcomes: list[CycleOutcome] = []
        completed = failed = idle = 0
        cycles = 0
        stopped_reason = "max_cycles"
        try:
            while max_cycles is None or cycles < max_cycles:
                outcome = await self.run_once()
                cycles += 1
                outcomes.append(outcome)
                if outcome.status == CYCLE_COMPLETED:
                    completed += 1
                elif outcome.status == CYCLE_FAILED:
                    failed += 1
                else:
                    idle += 1
                    # Back off instead of spinning: idle cycles must not become
                    # a poll storm against the database.
                    delay = min(
                        self._base_backoff * idle,
                        self._max_backoff,
                    )
                    await self._sleep(delay)
        except asyncio.CancelledError:
            stopped_reason = "cancelled"
            raise
        finally:
            if cycles and stopped_reason != "cancelled" and max_cycles is not None:
                stopped_reason = "max_cycles"
        return LoopReport(
            cycles=cycles,
            completed=completed,
            failed=failed,
            idle=idle,
            outcomes=tuple(outcomes),
            stopped_reason=stopped_reason,
        )


async def run_colony_agent(
    *,
    agent_id: str,
    workspace_id: str,
    mission_id: str,
    capabilities: Sequence[str],
    source: BoardSource,
    executor: WorkExecutor,
    claimer: Any,
    lease_seconds: int,
    max_cycles: int | None = None,
    max_attempts: int = 3,
    base_backoff_seconds: float = 0.5,
    max_backoff_seconds: float = 30.0,
    sleeper: Callable[[float], Awaitable[None]] = _noop_sleep,
) -> LoopReport:
    """Director-independent entrypoint.

    Nothing in this signature references the Director, a wave, an approval or a
    ``mission_context``. A clear mission runs here or it does not run at all.
    """
    loop = ColonyAgentLoop(
        agent_id=agent_id,
        workspace_id=workspace_id,
        mission_id=mission_id,
        capabilities=capabilities,
        source=source,
        executor=executor,
        claimer=claimer,
        lease_seconds=lease_seconds,
        max_attempts=max_attempts,
        base_backoff_seconds=base_backoff_seconds,
        max_backoff_seconds=max_backoff_seconds,
        sleeper=sleeper,
    )
    return await loop.run(max_cycles=max_cycles)
