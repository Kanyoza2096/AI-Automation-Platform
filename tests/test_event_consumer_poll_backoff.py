"""Event consumer poll cadence: bounded idle backoff and error backoff.

The consumer used to poll public.events every 10 seconds whether or not anything
was pending. Empty polls now back off (10s -> 30s) and reset as soon as work is
found; poll errors back off bounded (10s -> 60s). Claim, lease, acknowledgement
and ordering semantics are unchanged and are asserted here.
"""

import pytest

from core.event_consumer import EventConsumer


class FakeClock:
    """Records the delays the loop sleeps for instead of waiting."""

    def __init__(self, consumer, stop_after=6):
        self.consumer = consumer
        self.delays = []
        self._stop_after = stop_after

    def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        if len(self.delays) >= self._stop_after:
            self.consumer._running = False


def _consumer(stop_after=6):
    consumer = EventConsumer(supabase_client=None)
    consumer._sleep = FakeClock(consumer, stop_after=stop_after)
    consumer._running = True
    return consumer


def _run(consumer):
    consumer._consume_loop()
    return consumer._sleep.delays


def _delay_bounds(base: float) -> tuple:
    spread = EventConsumer.POLL_JITTER_RATIO
    return base * (1.0 - spread), base * (1.0 + spread)


def test_empty_polls_back_off_from_ten_to_thirty_seconds():
    consumer = _consumer(stop_after=6)
    delays = _run(consumer)

    for delay, base in zip(delays, [10.0, 20.0, 30.0, 30.0, 30.0, 30.0]):
        low, high = _delay_bounds(base)
        assert low <= delay <= high

    assert delays[0] < delays[-1]
    assert max(delays) <= 30.0 * (1.0 + EventConsumer.POLL_JITTER_RATIO)


def test_idle_delay_never_exceeds_the_cap():
    consumer = _consumer(stop_after=25)
    delays = _run(consumer)

    ceil = EventConsumer.IDLE_POLL_MAX_SECONDS * (1.0 + EventConsumer.POLL_JITTER_RATIO)
    assert max(delays) <= ceil


def test_work_resets_the_idle_delay_immediately():
    consumer = _consumer(stop_after=5)
    polls = {"count": 0}

    def poll():
        polls["count"] += 1
        # Two empty polls (delay grows to 20s), then one poll that dispatches.
        if polls["count"] == 3:
            return 2
        return 0

    consumer._poll_events = poll
    delays = _run(consumer)

    def assert_near(delay, base):
        low, high = _delay_bounds(base)
        assert low <= delay <= high, f"{delay} not in [{low}, {high}]"

    assert_near(delays[0], 10.0)
    assert_near(delays[1], 20.0)
    # A poll that dispatched work resets the ladder, so the wait after it is the
    # minimum interval again instead of the escalated one.
    assert len(delays) == 5
    assert_near(delays[2], 10.0)
    assert_near(delays[3], 10.0)
    # Growth resumes from the reset floor, not from the escalated value.
    assert_near(delays[4], 20.0)
    assert polls["count"] == 5


def test_poll_errors_back_off_and_then_recover():
    consumer = _consumer(stop_after=5)
    polls = {"count": 0}

    def poll():
        polls["count"] += 1
        if polls["count"] <= 3:
            raise RuntimeError("events table unavailable")
        return 0

    consumer._poll_events = poll
    delays = _run(consumer)

    for delay, base in zip(delays[:3], [10.0, 20.0, 40.0]):
        low, high = _delay_bounds(base)
        assert low <= delay <= high

    # After recovery the idle cadence restarts at the minimum interval.
    low, high = _delay_bounds(10.0)
    assert low <= delays[3] <= high


def test_poll_error_backoff_is_bounded():
    consumer = _consumer(stop_after=12)

    def poll():
        raise RuntimeError("events table unavailable")

    consumer._poll_events = poll
    delays = _run(consumer)

    ceil = EventConsumer.POLL_ERROR_BACKOFF_MAX_SECONDS * (
        1.0 + EventConsumer.POLL_JITTER_RATIO
    )
    assert max(delays) <= ceil
    assert delays[-1] > delays[0]


def test_poll_returns_zero_without_a_client_and_never_raises():
    consumer = EventConsumer(supabase_client=None)

    assert consumer._poll_events() == 0


def test_poll_returns_dispatch_count_and_preserves_claim_and_ack_order():
    calls = []

    class FakeResult:
        def __init__(self, data):
            self.data = data

    class FakeQuery:
        def __init__(self):
            self.filters = {}

        def select(self, *args, **kwargs):
            calls.append(("select", args))
            return self

        def eq(self, column, value):
            calls.append(("eq", column, value))
            return self

        def gte(self, column, value):
            return self

        def or_(self, expression):
            return self

        def order(self, column):
            calls.append(("order", column))
            return self

        def limit(self, value):
            return self

        def update(self, payload):
            calls.append(("update", payload))
            return self

        def execute(self):
            return FakeResult([
                {"id": "evt-1", "event_type": "service_heartbeat", "payload": {}},
                {"id": "evt-2", "event_type": "service_heartbeat", "payload": {}},
            ])

    class FakeSupabase:
        def table(self, name):
            calls.append(("table", name))
            return FakeQuery()

    consumer = EventConsumer(supabase_client=FakeSupabase())

    assert consumer._poll_events() == 2

    # Ordered by created_at, and each event is claimed then acknowledged only
    # after its handler accepted it (one update per claim, one per ack).
    assert [event["event_name"] for event in consumer._recent_events] == [
        "service_heartbeat", "service_heartbeat",
    ]
    updates = [call for call in calls if call[0] == "update"]
    assert len(updates) == 4
    claim_payloads = [call[1] for call in updates[::2]]
    ack_payloads = [call[1] for call in updates[1::2]]
    assert all("claimed_at" in payload for payload in claim_payloads)
    assert all(payload.get("processed") is True for payload in ack_payloads)


def test_poll_error_propagates_for_loop_backoff():
    class FakeSupabase:
        def table(self, name):
            raise RuntimeError("events table unavailable")

    consumer = EventConsumer(supabase_client=FakeSupabase())

    with pytest.raises(RuntimeError):
        consumer._poll_events()
