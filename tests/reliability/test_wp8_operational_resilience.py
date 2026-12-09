"""WP8 — bounded operational-resilience proof.

Local deterministic tests only. No worker process, provider, database or
production data is used.
"""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from tests.reliability.wp7_integration_harness import WP7OutboxSubstrate
from tests.reliability.wp8_resilience_harness import (
    ExecutionCancelled,
    ResilientOutboxRunner,
    UncertainOutcome,
)

ACTION = "wp8_resilient_action"


def _seed(runner: ResilientOutboxRunner, intent_id: str, workspace_id: str = "ws-wp8") -> None:
    runner.seed_intent(
        intent_id=intent_id,
        workspace_id=workspace_id,
        idempotency_key=f"idem-{intent_id}",
    )


@pytest.mark.asyncio
async def test_bounded_retry_succeeds_after_transient_failures():
    outbox = WP7OutboxSubstrate()
    attempts: list[int] = []
    side_effects: list[str] = []

    def handler(row):
        attempts.append(1)
        if len(attempts) < 3:
            raise ConnectionError("transient network failure")
        side_effects.append(row["intent_id"])
        return {"ok": True, "object_id": "obj-wp8"}

    runner = ResilientOutboxRunner(
        outbox=outbox,
        action_type=ACTION,
        handler=handler,
        max_attempts=3,
        timeout_seconds=1.0,
    )
    _seed(runner, "act-wp8-retry")

    outcome = await runner.process("act-wp8-retry")

    assert outcome.status == "succeeded"
    assert outcome.attempts == 3
    assert len(attempts) == 3
    assert side_effects == ["act-wp8-retry"]
    row = outbox.get_outbox("act-wp8-retry")
    assert row["status"] == "succeeded"
    assert row["attempts"] == 3


@pytest.mark.asyncio
async def test_bounded_retry_exhausts_without_success():
    outbox = WP7OutboxSubstrate()
    attempts: list[int] = []
    side_effects: list[str] = []

    def handler(row):
        attempts.append(1)
        raise ConnectionError("provider still unavailable")

    runner = ResilientOutboxRunner(
        outbox=outbox,
        action_type=ACTION,
        handler=handler,
        max_attempts=3,
        timeout_seconds=1.0,
    )
    _seed(runner, "act-wp8-exhaust")

    outcome = await runner.process("act-wp8-exhaust")

    assert outcome.status == "failed"
    assert outcome.attempts == 3
    assert len(attempts) == 3
    assert side_effects == []
    assert outbox.get_outbox("act-wp8-exhaust")["status"] == "failed"


@pytest.mark.asyncio
async def test_timeout_requests_cancellation_and_requires_reconciliation():
    outbox = WP7OutboxSubstrate()
    cancellation = threading.Event()
    side_effects: list[str] = []

    def non_cooperative_handler(row):
        # asyncio cannot kill this thread. The side effect may happen after the
        # timeout is reported, so the outcome must be reconciled, not trusted.
        time.sleep(0.05)
        side_effects.append(row["intent_id"])
        return {"ok": True}

    runner = ResilientOutboxRunner(
        outbox=outbox,
        action_type=ACTION,
        handler=non_cooperative_handler,
        max_attempts=3,
        timeout_seconds=0.01,
        cancellation_event=cancellation,
    )
    _seed(runner, "act-wp8-timeout")

    outcome = await runner.process("act-wp8-timeout")
    assert outcome.status == "timeout"
    assert outcome.error == "execution_timeout"
    assert outcome.cancellation_requested is True
    assert outcome.cancellation_confirmed is False
    assert outcome.reconciliation_required is True

    await asyncio.sleep(0.08)
    # The thread did run. That is exactly why timeout is not a success and the
    # row is parked for reconciliation instead of being marked terminal.
    assert side_effects == ["act-wp8-timeout"]
    assert outbox.get_outbox("act-wp8-timeout")["status"] == "reconciliation_required"


@pytest.mark.asyncio
async def test_cancellation_blocks_before_side_effect():
    outbox = WP7OutboxSubstrate()
    cancellation = threading.Event()
    cancellation.set()
    calls: list[int] = []

    def handler(row):
        calls.append(1)
        return {"ok": True}

    runner = ResilientOutboxRunner(
        outbox=outbox,
        action_type=ACTION,
        handler=handler,
        max_attempts=3,
        timeout_seconds=1.0,
        cancellation_event=cancellation,
    )
    _seed(runner, "act-wp8-cancel")

    outcome = await runner.process("act-wp8-cancel")

    assert outcome.status == "cancelled"
    assert outcome.attempts == 0
    assert calls == []
    assert outbox.get_outbox("act-wp8-cancel")["status"] == "cancelled"


@pytest.mark.asyncio
async def test_restart_rehydrates_terminal_receipt_without_duplicate_side_effect():
    outbox = WP7OutboxSubstrate()
    first_calls: list[str] = []

    def first_handler(row):
        first_calls.append(row["intent_id"])
        return {"ok": True, "object_id": "obj-wp8-restart"}

    first = ResilientOutboxRunner(
        outbox=outbox,
        action_type=ACTION,
        handler=first_handler,
    )
    _seed(first, "act-wp8-restart")
    first_outcome = await first.process("act-wp8-restart")
    assert first_outcome.status == "succeeded"
    assert first_calls == ["act-wp8-restart"]

    second_calls: list[str] = []

    def second_handler(row):
        second_calls.append(row["intent_id"])
        return {"ok": True}

    second = ResilientOutboxRunner(
        outbox=outbox,
        action_type=ACTION,
        handler=second_handler,
    )
    replay_outcome = await second.process("act-wp8-restart")

    assert replay_outcome.status == "succeeded"
    assert replay_outcome.replayed is True
    assert second_calls == []
    assert first_calls == ["act-wp8-restart"]


@pytest.mark.asyncio
async def test_post_side_effect_uncertainty_requires_reconciliation_without_retry():
    outbox = WP7OutboxSubstrate()
    side_effects: list[str] = []

    def handler(row):
        side_effects.append(row["intent_id"])
        raise UncertainOutcome("provider accepted but the response was lost")

    runner = ResilientOutboxRunner(
        outbox=outbox,
        action_type=ACTION,
        handler=handler,
        max_attempts=3,
        timeout_seconds=1.0,
    )
    _seed(runner, "act-wp8-uncertain")

    outcome = await runner.process("act-wp8-uncertain")

    assert outcome.status == "reconciliation_required"
    assert outcome.attempts == 1
    assert side_effects == ["act-wp8-uncertain"]
    assert outbox.get_outbox("act-wp8-uncertain")["status"] == "reconciliation_required"

    reconciled = await runner.reconcile(
        "act-wp8-uncertain", lambda row: row["intent_id"] == "act-wp8-uncertain"
    )

    assert reconciled.status == "succeeded"
    assert reconciled.replayed is True
    assert side_effects == ["act-wp8-uncertain"]
    row = outbox.get_outbox("act-wp8-uncertain")
    assert row["status"] == "succeeded"
    assert row["output"] == {"reconciled": True, "confirmed": True}


@pytest.mark.asyncio
async def test_partial_batch_reports_success_and_failure_truthfully():
    outbox = WP7OutboxSubstrate()
    side_effects: list[str] = []

    def handler(row):
        if row["intent_id"] == "act-wp8-bad":
            raise ValueError("non_retryable_validation_failure")
        side_effects.append(row["intent_id"])
        return {"ok": True}

    runner = ResilientOutboxRunner(
        outbox=outbox,
        action_type=ACTION,
        handler=handler,
        max_attempts=3,
        timeout_seconds=1.0,
    )
    _seed(runner, "act-wp8-ok")
    _seed(runner, "act-wp8-bad")

    batch = await runner.process_batch(["act-wp8-ok", "act-wp8-bad"])

    assert batch.status == "partial"
    assert batch.succeeded == 1
    assert batch.failed == 1
    assert side_effects == ["act-wp8-ok"]
    assert outbox.get_outbox("act-wp8-ok")["status"] == "succeeded"
    assert outbox.get_outbox("act-wp8-bad")["status"] == "failed"


@pytest.mark.asyncio
async def test_duplicate_concurrent_processing_is_serialized():
    outbox = WP7OutboxSubstrate()
    calls: list[int] = []
    side_effects: list[str] = []

    def handler(row):
        calls.append(1)
        time.sleep(0.02)
        side_effects.append(row["intent_id"])
        return {"ok": True}

    runner = ResilientOutboxRunner(
        outbox=outbox,
        action_type=ACTION,
        handler=handler,
        max_attempts=3,
        timeout_seconds=1.0,
    )
    _seed(runner, "act-wp8-duplicate")

    outcomes = await asyncio.gather(
        runner.process("act-wp8-duplicate"),
        runner.process("act-wp8-duplicate"),
    )

    assert len(calls) == 1
    assert side_effects == ["act-wp8-duplicate"]
    assert all(outcome.status == "succeeded" for outcome in outcomes)
    assert sum(1 for outcome in outcomes if outcome.replayed) == 1
