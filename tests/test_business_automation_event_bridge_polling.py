import asyncio

import pytest

from services.business_automation_event_bridge import BusinessAutomationEventBridge


def test_backoff_doubles_and_caps():
    bridge = BusinessAutomationEventBridge()

    assert bridge._next_backoff(2.0, 15.0) == 4.0
    assert bridge._next_backoff(4.0, 15.0) == 8.0
    assert bridge._next_backoff(8.0, 15.0) == 15.0
    assert bridge._next_backoff(15.0, 15.0) == 15.0
    assert bridge._next_backoff(16.0, 30.0) == 30.0


@pytest.mark.asyncio
async def test_idle_poll_backoff_resets_after_a_durable_delivery(monkeypatch):
    bridge = BusinessAutomationEventBridge()
    bridge._wired = True
    calls = 0
    delays = []
    processed = []

    async def claim():
        nonlocal calls
        calls += 1
        if calls == 3:
            return [{"event_id": "evt-1"}]
        if calls == 5:
            raise asyncio.CancelledError
        return []

    async def process(row):
        processed.append(row["event_id"])

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(bridge, "_claim_durable_events", claim)
    monkeypatch.setattr(bridge, "_process_durable_row", process)
    monkeypatch.setattr(bridge, "_jittered_delay", lambda delay: delay)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    await bridge._durable_loop()

    # Empty polls back off 2s -> 4s; a delivery resets the next idle poll to 2s.
    assert delays == [2.0, 4.0, 2.0]
    assert processed == ["evt-1"]
    assert bridge._durable_claimed == 1
    assert bridge._durable_processed == 1
