"""WP8 deterministic operational-resilience harness.

This is a local composition proof, not a production worker. It wraps the WP7
durable-shape outbox with bounded retry classification, an execution timeout,
cooperative cancellation, terminal-state replay protection and explicit
reconciliation after post-side-effect uncertainty.

The retry classifier and configuration are the real
``services.retry_policy`` primitives. The outbox is the WP7 in-process
Supabase-shaped fake. No worker process, provider, database or migration is
used.
"""
from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from services.retry_policy import RetryConfig, RetryPolicy

from tests.reliability.wp7_integration_harness import WP7OutboxSubstrate


TERMINAL_STATUSES = frozenset(
    {"succeeded", "failed", "timeout", "cancelled", "reconciliation_required"}
)


class UncertainOutcome(Exception):
    """The side effect may have happened, but the outcome is unknown."""


class ExecutionCancelled(Exception):
    """Cooperative cancellation observed before the side effect."""


@dataclass(frozen=True)
class ResilienceOutcome:
    status: str
    attempts: int
    value: Any = None
    error: Optional[str] = None
    replayed: bool = False
    side_effect_count: int = 0
    cancellation_requested: bool = False
    cancellation_confirmed: bool = False
    reconciliation_required: bool = False

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


@dataclass
class BatchOutcome:
    outcomes: list[ResilienceOutcome] = field(default_factory=list)

    @property
    def succeeded(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == "succeeded")

    @property
    def failed(self) -> int:
        return sum(
            1
            for outcome in self.outcomes
            if outcome.status in {"failed", "timeout", "cancelled"}
        )

    @property
    def reconciliation_required(self) -> int:
        return sum(
            1 for outcome in self.outcomes if outcome.status == "reconciliation_required"
        )

    @property
    def status(self) -> str:
        if self.failed == 0 and self.reconciliation_required == 0:
            return "succeeded"
        if self.succeeded == 0 and self.reconciliation_required == 0:
            return "failed"
        if self.succeeded == 0 and self.failed == 0:
            return "reconciliation_required"
        return "partial"


class ResilientOutboxRunner:
    """Bounded local runner over the WP7 durable-shape action outbox."""

    def __init__(
        self,
        *,
        outbox: WP7OutboxSubstrate,
        action_type: str,
        handler: Callable[[dict[str, Any]], Any],
        max_attempts: int = 3,
        timeout_seconds: float = 0.25,
        cancellation_event: Optional[threading.Event] = None,
    ) -> None:
        self.outbox = outbox
        self.action_type = action_type
        self.handler = handler
        self.max_attempts = max_attempts
        self.timeout_seconds = timeout_seconds
        self.cancellation_event = cancellation_event or threading.Event()
        self._locks: dict[str, asyncio.Lock] = {}

    def seed_intent(
        self,
        *,
        intent_id: str,
        workspace_id: str,
        idempotency_key: str,
        mission_id: str = "mission-wp8",
        task_id: str = "task-wp8",
    ) -> dict[str, Any]:
        row = {
            "intent_id": intent_id,
            "workspace_id": workspace_id,
            "action_type": self.action_type,
            "parameters": {
                "workspace_id": workspace_id,
                "mission_id": mission_id,
                "task_id": task_id,
            },
            "risk_level": "low",
            "decision_id": f"dec-{intent_id}",
            "correlation_id": f"corr-{intent_id}",
            "idempotency_key": idempotency_key,
            "source": "wp8-resilience-harness",
            "status": "pending",
            "approved": False,
            "attempts": 0,
        }
        self.outbox.table("action_outbox").insert(row).execute()
        return row

    def _row(self, intent_id: str) -> dict[str, Any]:
        return self.outbox.get_outbox(intent_id)

    def _finalize(
        self,
        intent_id: str,
        *,
        status: str,
        value: Any = None,
        error: Optional[str] = None,
        attempts: int = 0,
    ) -> None:
        self.outbox.table("action_outbox").update(
            {
                "status": status,
                "output": value if isinstance(value, dict) else {"value": value},
                "error": error,
                "attempts": attempts,
            }
        ).eq("intent_id", intent_id).execute()

    def _outcome_from_row(self, row: dict[str, Any], *, replayed: bool) -> ResilienceOutcome:
        return ResilienceOutcome(
            status=str(row.get("status") or "unknown"),
            attempts=int(row.get("attempts") or 0),
            value=row.get("output"),
            error=row.get("error"),
            replayed=replayed,
        )

    def _operation(self, row: dict[str, Any]) -> dict[str, Any]:
        if self.cancellation_event.is_set():
            raise ExecutionCancelled("cancelled_before_side_effect")
        return self.handler(row)

    async def process(self, intent_id: str) -> ResilienceOutcome:
        lock = self._locks.setdefault(intent_id, asyncio.Lock())
        async with lock:
            row = self._row(intent_id)
            if row.get("status") in TERMINAL_STATUSES:
                return self._outcome_from_row(row, replayed=True)

            if self.cancellation_event.is_set():
                self._finalize(
                    intent_id,
                    status="cancelled",
                    error="cancelled_before_side_effect",
                )
                return ResilienceOutcome(
                    status="cancelled",
                    attempts=0,
                    error="cancelled_before_side_effect",
                )

            policy = RetryPolicy(
                RetryConfig(
                    max_attempts=self.max_attempts,
                    base_delay_seconds=0.0,
                    max_delay_seconds=0.0,
                    backoff_multiplier=1.0,
                    jitter=False,
                )
            )
            operation = lambda: self._operation(row)
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        policy.execute,
                        operation,
                        operation_name="wp8_resilient_action",
                    ),
                    timeout=self.timeout_seconds,
                )
            except asyncio.TimeoutError:
                # asyncio cancellation cannot kill a Python thread. This is a
                # cancellation request, not proof that the side effect stopped.
                # The row is parked for reconciliation instead of being marked
                # as a terminal success or a confirmed cancellation.
                self.cancellation_event.set()
                self._finalize(
                    intent_id,
                    status="reconciliation_required",
                    error="execution_timeout_cancellation_unconfirmed",
                    attempts=1,
                )
                return ResilienceOutcome(
                    status="timeout",
                    attempts=1,
                    error="execution_timeout",
                    cancellation_requested=True,
                    cancellation_confirmed=False,
                    reconciliation_required=True,
                )

            if result.success:
                value = result.value if isinstance(result.value, dict) else {"value": result.value}
                self._finalize(
                    intent_id,
                    status="succeeded",
                    value=value,
                    attempts=result.attempts,
                )
                return ResilienceOutcome(
                    status="succeeded",
                    attempts=result.attempts,
                    value=value,
                )

            error = result.error
            if isinstance(error, UncertainOutcome):
                self._finalize(
                    intent_id,
                    status="reconciliation_required",
                    error=str(error),
                    attempts=result.attempts,
                )
                return ResilienceOutcome(
                    status="reconciliation_required",
                    attempts=result.attempts,
                    error=str(error),
                )
            if isinstance(error, ExecutionCancelled):
                self._finalize(
                    intent_id,
                    status="cancelled",
                    error=str(error),
                    attempts=result.attempts,
                )
                return ResilienceOutcome(
                    status="cancelled",
                    attempts=result.attempts,
                    error=str(error),
                    cancellation_requested=True,
                    cancellation_confirmed=True,
                )
            self._finalize(
                intent_id,
                status="failed",
                error=str(error) if error else "unknown_error",
                attempts=result.attempts,
            )
            return ResilienceOutcome(
                status="failed",
                attempts=result.attempts,
                error=str(error) if error else "unknown_error",
            )

    async def process_batch(self, intent_ids: Iterable[str]) -> BatchOutcome:
        return BatchOutcome(
            outcomes=[await self.process(intent_id) for intent_id in intent_ids]
        )

    async def reconcile(
        self,
        intent_id: str,
        resolver: Callable[[dict[str, Any]], bool],
    ) -> ResilienceOutcome:
        """Resolve an uncertain outcome without re-running the handler."""
        lock = self._locks.setdefault(intent_id, asyncio.Lock())
        async with lock:
            row = self._row(intent_id)
            if row.get("status") != "reconciliation_required":
                return self._outcome_from_row(row, replayed=True)
            confirmed = bool(resolver(row))
            status = "succeeded" if confirmed else "failed"
            self._finalize(
                intent_id,
                status=status,
                value={"reconciled": True, "confirmed": confirmed},
                error=None if confirmed else "reconciliation_confirmed_failure",
                attempts=int(row.get("attempts") or 0),
            )
            return self._outcome_from_row(self._row(intent_id), replayed=True)


__all__ = [
    "BatchOutcome",
    "ExecutionCancelled",
    "ResilienceOutcome",
    "ResilientOutboxRunner",
    "UncertainOutcome",
]
