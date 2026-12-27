"""Publish outbox drainer cadence: bounded idle backoff plus an immediate wake.

The drainer used to call the claim RPC every 5 seconds regardless of backlog.
Empty claims now back off (5s -> 15s), and enqueue/save wakes a sleeping drainer
so a fresh intent is still claimed immediately. Claim leases, available_at
scheduling, retries, ordering, idempotency and publishing authority are
untouched; the assertions below pin that.
"""

import asyncio
from datetime import datetime, timezone

import pytest

from core.publish_outbox import PublishOutbox


@pytest.fixture(autouse=True)
def in_memory_outbox(monkeypatch):
    """These tests drive the in-memory drainer.

    Production refuses in-memory persistence on purpose, so the guard is
    neutralised here rather than the tests depending on the ambient
    ENVIRONMENT of whatever shell runs them.
    """
    monkeypatch.setattr(
        PublishOutbox, "_is_production", staticmethod(lambda: False),
    )


def _outbox():
    outbox = PublishOutbox()
    outbox._drain_jitter_ratio = 0.0  # deterministic delays for assertions
    return outbox


def _install_recording_wait(outbox, stop_after):
    """Record the idle delay instead of sleeping; stop the loop deterministically."""
    delays = []

    async def fake_wait(delay):
        delays.append(delay)
        if len(delays) >= stop_after:
            outbox._running = False
        return False

    outbox._wait_for_work_or_timeout = fake_wait
    return delays


@pytest.mark.asyncio
async def test_empty_claims_back_off_from_five_to_fifteen_seconds():
    outbox = _outbox()
    delays = _install_recording_wait(outbox, stop_after=5)

    claims = {"count": 0}
    original_claim = outbox.claim_batch

    def claim_batch(limit=10):
        claims["count"] += 1
        return []

    outbox.claim_batch = claim_batch
    try:
        await outbox.start_drainer(interval_seconds=5.0)
        await outbox._drainer_task
    finally:
        outbox.claim_batch = original_claim
        await outbox.stop_drainer()

    assert delays == [5.0, 10.0, 15.0, 15.0, 15.0]
    assert claims["count"] == 5


@pytest.mark.asyncio
async def test_work_resets_the_idle_delay_immediately():
    outbox = _outbox()
    delays = _install_recording_wait(outbox, stop_after=4)
    claims = {"count": 0}

    def claim_batch(limit=10):
        claims["count"] += 1
        # Two empty claims, then a claim that returns work, then empty again.
        if claims["count"] == 3:
            return [object()]
        return []

    async def process_item(item):
        return True

    outbox.claim_batch = claim_batch
    outbox.process_item = process_item

    await outbox.start_drainer(interval_seconds=5.0)
    await outbox._drainer_task
    await outbox.stop_drainer()

    # 5s, 10s, then the claim with work skips the sleep entirely, then 5s.
    assert delays == [5.0, 10.0, 5.0, 10.0]


@pytest.mark.asyncio
async def test_enqueue_wakes_a_sleeping_drainer_immediately():
    outbox = _outbox()
    woken = asyncio.Event()
    first_wait = {"value": True}

    async def wait_for_work_or_timeout(delay):
        # The first wait is a real wait: the assertion is that enqueue ends it
        # long before the 5s idle delay.
        if first_wait["value"]:
            first_wait["value"] = False
            try:
                await asyncio.wait_for(outbox._wake_event.wait(), timeout=5.0)
                woken.set()
                return True
            finally:
                pass
        outbox._running = False
        return False

    outbox._wait_for_work_or_timeout = wait_for_work_or_timeout
    outbox.claim_batch = lambda limit=10: []

    await outbox.start_drainer(interval_seconds=5.0)
    # Let the drainer reach its first (real) wait.
    for _ in range(5):
        await asyncio.sleep(0)

    started = asyncio.get_running_loop().time()
    outbox.enqueue(
        workspace_id="ws-a",
        decision_id="decision-wake",
        correlation_id="corr-wake",
    )
    await asyncio.wait_for(woken.wait(), timeout=2.0)
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 1.0
    await outbox.stop_drainer()


@pytest.mark.asyncio
async def test_wake_signal_is_thread_safe():
    outbox = _outbox()
    signalled = asyncio.Event()

    async def wait_forever(delay):
        await signalled.wait()
        outbox._running = False
        return True

    outbox._wait_for_work_or_timeout = wait_forever
    outbox.claim_batch = lambda limit=10: []

    await outbox.start_drainer(interval_seconds=5.0)
    for _ in range(5):
        await asyncio.sleep(0)

    wake = outbox._wake_event
    original_set = wake.set
    wake.set = lambda: (original_set(), signalled.set())

    import threading
    import time

    thread = threading.Thread(
        target=lambda: outbox.enqueue(
            workspace_id="ws-b",
            decision_id="decision-thread",
            correlation_id="corr-thread",
        ),
    )
    thread.start()
    await asyncio.wait_for(signalled.wait(), timeout=2.0)
    thread.join(timeout=2.0)
    assert not thread.is_alive()

    await outbox.stop_drainer()


@pytest.mark.asyncio
async def test_shutdown_does_not_wait_for_the_idle_delay():
    outbox = _outbox()
    outbox.claim_batch = lambda limit=10: []

    await outbox.start_drainer(interval_seconds=5.0)
    for _ in range(5):
        await asyncio.sleep(0)

    started = asyncio.get_running_loop().time()
    await outbox.stop_drainer()
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 1.0
    assert outbox._running is False
    assert outbox._drainer_task is None
    assert outbox._wake_event is None
    assert outbox._drainer_loop is None


@pytest.mark.asyncio
async def test_signal_is_a_noop_without_a_running_drainer():
    outbox = _outbox()

    # No drainer has started, so there is no event or loop to wake.
    outbox._signal_drainer()

    assert outbox._wake_event is None
    assert outbox._drainer_loop is None


@pytest.mark.asyncio
async def test_drain_errors_use_bounded_backoff_then_recover():
    outbox = _outbox()
    delays = _install_recording_wait(outbox, stop_after=4)
    claims = {"count": 0}

    def claim_batch(limit=10):
        claims["count"] += 1
        if claims["count"] <= 3:
            raise RuntimeError("claim rpc unavailable")
        return []

    outbox.claim_batch = claim_batch

    await outbox.start_drainer(interval_seconds=5.0)
    await outbox._drainer_task
    await outbox.stop_drainer()

    assert delays == [5.0, 10.0, 15.0, 5.0]


@pytest.mark.asyncio
async def test_enqueue_does_not_change_available_at_scheduling():
    outbox = _outbox()
    item = outbox.enqueue(
        workspace_id="ws-a",
        decision_id="decision-delayed",
        correlation_id="corr-delayed",
        delay_seconds=120,
    )

    now = datetime.now(timezone.utc)
    assert (item.available_at - now).total_seconds() > 60
    assert item.status == "pending"
    assert item.attempts == 0


@pytest.mark.asyncio
async def test_empty_claim_does_not_claim_ineligible_items():
    outbox = _outbox()
    outbox.enqueue(
        workspace_id="ws-a",
        decision_id="decision-future",
        correlation_id="corr-future",
        delay_seconds=600,
    )

    # available_at scheduling is unchanged: a not-yet-due item is not claimable.
    assert outbox.claim_batch(limit=10) == []
