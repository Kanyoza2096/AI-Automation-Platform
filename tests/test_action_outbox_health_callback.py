"""The Action Outbox is healthy only after a successful durable poll cycle."""
import asyncio

import pytest

from services.action_outbox_worker import ActionOutboxWorker


@pytest.mark.asyncio
async def test_action_outbox_worker_reports_successful_poll_cycle():
    worker = ActionOutboxWorker(db=object(), poll_interval=0.01)
    stopping = asyncio.Event()
    observed = []

    async def drain_once():
        stopping.set()
        return {"claimed": 0, "published": 0, "failed": 0, "results": []}

    worker.drain_once = drain_once
    worker.on_cycle = lambda result, error: observed.append((result, error))

    await worker.run(stopping)

    assert len(observed) == 1
    assert observed[0][0]["claimed"] == 0
    assert observed[0][1] is None


@pytest.mark.asyncio
async def test_action_outbox_worker_reports_failed_poll_cycle():
    worker = ActionOutboxWorker(db=object(), poll_interval=0.01)
    stopping = asyncio.Event()
    observed = []

    async def drain_once():
        raise RuntimeError("claim RPC unavailable")

    def report(result, error):
        observed.append((result, error))
        stopping.set()

    worker.drain_once = drain_once
    worker.on_cycle = report

    await worker.run(stopping)

    assert len(observed) == 1
    assert observed[0][0] is None
    assert isinstance(observed[0][1], RuntimeError)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_status", "expected_error"),
    [
        (None, "healthy", None),
        (RuntimeError("rpc unavailable"), "degraded", "action_outbox_poll_failed:RuntimeError"),
    ],
)
async def test_automation_worker_projects_poll_result_to_health_evidence(
    error, expected_status, expected_error
):
    import workers.automation_worker as automation

    class ReportingWorker:
        async def run(self, stopping):
            self.on_cycle({"claimed": 0}, error)
            stopping.set()

    stopping = asyncio.Event()
    state = automation._State()
    await automation._outbox_loop(
        db=object(),
        stopping=stopping,
        state=state,
        outbox_worker=ReportingWorker(),
    )

    assert state.status == expected_status
    assert state.error == expected_error

@pytest.mark.asyncio
async def test_successful_poll_refreshes_health_evidence_even_without_status_change():
    import workers.automation_worker as automation

    stopping = asyncio.Event()
    state = automation._State()

    class TwoPollWorker:
        async def run(self, stop_event):
            self.on_cycle({"claimed": 0}, None)
            state.dirty = False  # simulate the evidence writer persisting the first poll
            self.on_cycle({"claimed": 0}, None)
            stop_event.set()

    await automation._outbox_loop(
        db=object(),
        stopping=stopping,
        state=state,
        outbox_worker=TwoPollWorker(),
    )
    assert state.status == "healthy"
    assert state.dirty is True
