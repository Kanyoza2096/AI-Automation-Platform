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


# ── Wake ordering: a wake must describe durable, claimable work ──────────
#
# In production the drainer claims through the claim RPC, which can only see
# rows that are already durable. Raising the wake before the upsert therefore
# let the drainer claim an id it could not see, find nothing, and go back to
# sleep - while the successful upsert raised no second wake, so a fresh intent
# waited out the whole 15s ceiling. These tests pin the wake to the moment the
# row is durable and claimable.

import threading
import time
from types import SimpleNamespace


class _ClaimStore:
    """Durable store whose upsert blocks until the test releases it."""

    def __init__(self):
        self.rows = {}
        self.claim_calls = 0
        self.upsert_started = threading.Event()
        self.upsert_release = threading.Event()
        self.upsert_failure = None

    def table(self, name):
        assert name == "publish_outbox", name
        return _UpsertCall(self)

    def rpc(self, name, params):
        assert name == "claim_publish_outbox", name
        return _ClaimCall(self)


class _UpsertCall:
    def __init__(self, store):
        self._store = store

    def upsert(self, row):
        self._row = row
        return self

    def execute(self):
        store = self._store
        store.upsert_started.set()
        if not store.upsert_release.wait(timeout=10):  # pragma: no cover - guard
            raise AssertionError("upsert was never released")
        if store.upsert_failure is not None:
            raise store.upsert_failure
        store.rows[self._row["id"]] = dict(self._row)
        return SimpleNamespace(data=[self._row])


class _ClaimCall:
    def __init__(self, store):
        self._store = store

    def execute(self):
        store = self._store
        store.claim_calls += 1
        claimed = []
        for row in store.rows.values():
            if row.get("status") != "pending":
                continue
            row["status"] = "processing"
            claimed.append(dict(row))
        return SimpleNamespace(data=claimed)


def _durable_outbox(store):
    outbox = PublishOutbox(supabase_client=store)
    outbox._drain_jitter_ratio = 0.0
    claimed_ids = []

    async def process_item(item):
        claimed_ids.append(item.id)
        return True

    outbox.process_item = process_item
    return outbox, claimed_ids


async def _settle_drainer(outbox, claim_store, expected_claims=1):
    """Wait until the drainer has claimed once and is sitting in its long wait."""
    for _ in range(200):
        if claim_store.claim_calls >= expected_claims:
            break
        await asyncio.sleep(0.01)
    assert claim_store.claim_calls == expected_claims


@pytest.mark.asyncio
async def test_wake_is_raised_only_after_the_durable_upsert_completes(monkeypatch):
    monkeypatch.setattr(PublishOutbox, "_is_production", staticmethod(lambda: True))
    store = _ClaimStore()
    outbox, claimed_ids = _durable_outbox(store)

    # A 30s idle delay makes a lost wake unmissable: the assertion below gives
    # the drainer two seconds to claim the freshly persisted row.
    await outbox.start_drainer(interval_seconds=30.0)
    try:
        await _settle_drainer(outbox, store)

        errors = []
        enqueued = []

        def enqueue_in_thread():
            try:
                enqueued.append(outbox.enqueue(
                    workspace_id="ws-durable",
                    decision_id="decision-durable",
                    correlation_id="corr-durable",
                ))
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        thread = threading.Thread(target=enqueue_in_thread)
        thread.start()
        assert store.upsert_started.wait(timeout=5)

        # The upsert is still blocked, so nothing is durable and nothing is
        # claimable. The drainer must not be woken for this write.
        await asyncio.sleep(0.2)
        assert store.claim_calls == 1, "drainer claimed before the row was durable"

        released_at = time.monotonic()
        store.upsert_release.set()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert not errors

        for _ in range(200):
            if claimed_ids:
                break
            await asyncio.sleep(0.01)
        elapsed = time.monotonic() - released_at

        assert claimed_ids == [enqueued[0].id], "the persisted row was not claimed"
        assert elapsed < 2.0, f"durable enqueue waited {elapsed:.2f}s for a claim"
    finally:
        store.upsert_release.set()
        await outbox.stop_drainer()


@pytest.mark.asyncio
async def test_production_persistence_failure_never_wakes_the_drainer(monkeypatch):
    monkeypatch.setattr(PublishOutbox, "_is_production", staticmethod(lambda: True))
    store = _ClaimStore()
    store.upsert_failure = RuntimeError("postgrest unavailable")
    outbox, claimed_ids = _durable_outbox(store)

    await outbox.start_drainer(interval_seconds=30.0)
    try:
        await _settle_drainer(outbox, store)

        errors = []

        def enqueue_in_thread():
            try:
                outbox.enqueue(
                    workspace_id="ws-fail",
                    decision_id="decision-fail",
                    correlation_id="corr-fail",
                )
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=enqueue_in_thread)
        thread.start()
        store.upsert_release.set()
        thread.join(timeout=5)
        assert not thread.is_alive()

        # The caller was told persistence failed...
        assert isinstance(errors[0], RuntimeError)
        assert "Durable publish outbox persistence failed" in str(errors[0])
        # ...and no wake was raised for a row that does not exist.
        await asyncio.sleep(0.2)
        assert store.claim_calls == 1
        assert claimed_ids == []
    finally:
        store.upsert_release.set()
        await outbox.stop_drainer()


def test_only_pending_writes_wake_the_drainer(monkeypatch):
    outbox = PublishOutbox()
    signals = []
    monkeypatch.setattr(outbox, "_signal_drainer", lambda: signals.append(1))

    item = outbox.enqueue(
        workspace_id="ws-a",
        decision_id="decision-state",
        correlation_id="corr-state",
    )
    assert item.status == "pending"
    assert len(signals) == 1, "a pending write must wake the drainer"

    for status in ("processing", "published", "uncertain", "failed", "dead"):
        item.status = status
        outbox._save(item)
        assert len(signals) == 1, f"{status} must not wake the drainer"

    # Retry-exhausted pending work is not claimable either.
    item.status = "pending"
    item.attempts = item.max_attempts
    outbox._save(item)
    assert len(signals) == 1, "exhausted pending work must not wake the drainer"

    item.attempts = 0
    outbox._save(item)
    assert len(signals) == 2, "claimable pending work must wake the drainer"
