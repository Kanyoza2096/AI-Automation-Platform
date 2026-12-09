"""WP2 — durable Action Outbox drainer ownership and lifecycle.

These tests exercise the real drainer loop and the real claim/renew/finalize
RPC call shapes against a deterministic in-memory implementation of the lease
protocol defined in migrations 045/047/058. Provider execution is replaced by a
deterministic fake because a governed action cannot be executed without external
providers; everything the drainer itself owns is real code.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from services import action_outbox_worker as worker_module
from services.action_outbox_worker import ActionOutboxWorker


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class LeaseOutboxDB:
    """Deterministic model of the SQL claim/lease/finalize protocol."""

    def __init__(self, rows, clock: FakeClock | None = None, lease_seconds: int = 120) -> None:
        self.rows = {row["intent_id"]: dict(row) for row in rows}
        self.clock = clock or FakeClock()
        self.lease_seconds = lease_seconds
        self.claim_calls = 0
        self._tokens = 0

    def _due(self, row: dict) -> bool:
        if row["status"] == "pending":
            return True
        if row["status"] == "processing":
            expires = row.get("lease_expires_at")
            return expires is not None and expires <= self.clock.now
        return False

    def claim(self, worker_id: str, limit: int) -> list[dict]:
        self.claim_calls += 1
        claimed: list[dict] = []
        for row in self.rows.values():
            if len(claimed) >= limit:
                break
            if not self._due(row):
                continue
            self._tokens += 1
            row["status"] = "processing"
            row["lease_owner"] = worker_id
            row["lease_token"] = f"tok-{self._tokens}"
            row["lease_expires_at"] = self.clock.now + self.lease_seconds
            row["attempts"] = row.get("attempts", 0) + 1
            claimed.append(dict(row))
        return claimed

    def renew(self, intent_id: str, token: str, lease_seconds: int) -> bool:
        row = self.rows[intent_id]
        if (
            row["status"] == "processing"
            and row.get("lease_token") == token
            and row.get("lease_expires_at") is not None
            and row["lease_expires_at"] > self.clock.now
        ):
            row["lease_expires_at"] = self.clock.now + lease_seconds
            return True
        return False

    def finalize(self, intent_id: str, token: str, status: str) -> bool:
        row = self.rows[intent_id]
        if row["status"] == "processing" and row.get("lease_token") == token:
            row["status"] = status
            row["lease_owner"] = None
            row["lease_token"] = None
            row["lease_expires_at"] = None
            return True
        return False


class _Result:
    def __init__(self, data) -> None:
        self.data = data

    def execute(self):
        return self


class RpcOutboxDB:
    """Supabase-shaped adapter over LeaseOutboxDB using the real RPC names."""

    def __init__(self, lease_db: LeaseOutboxDB) -> None:
        self.lease_db = lease_db

    def rpc(self, name: str, payload: dict) -> _Result:
        if name == "claim_action_outbox":
            return _Result(self.lease_db.claim(payload["p_worker_id"], payload["p_limit"]))
        if name == "renew_action_outbox_lease":
            return _Result(
                self.lease_db.renew(payload["p_intent_id"], payload["p_lease_token"], payload["p_lease_seconds"])
            )
        if name == "finalize_action_outbox":
            return _Result(
                self.lease_db.finalize(payload["p_intent_id"], payload["p_lease_token"], payload["p_status"])
            )
        return _Result(True)


def _row(intent_id: str = "act-1", *, status: str = "pending") -> dict:
    return {
        "intent_id": intent_id,
        "workspace_id": "ws-1",
        "action_type": "crm.add_contact",
        "status": status,
        "attempts": 0,
        "lease_token": None,
        "lease_expires_at": None,
    }


def test_only_one_drainer_loop_can_own_the_process():
    async def scenario():
        db = RpcOutboxDB(LeaseOutboxDB([]))
        first = ActionOutboxWorker(db=db, poll_interval=5)
        second = ActionOutboxWorker(db=db, poll_interval=5)
        stop_first = asyncio.Event()
        task_first = asyncio.create_task(first.run(stop_first))
        try:
            await asyncio.sleep(0.05)
            assert worker_module.process_owner_id() == first.worker_id
            with pytest.raises(RuntimeError):
                await second.run(asyncio.Event())
            # Re-entrancy from the owning instance is refused as well.
            with pytest.raises(RuntimeError):
                await first.run(asyncio.Event())
        finally:
            stop_first.set()
            await asyncio.wait_for(task_first, timeout=2)
        assert worker_module.process_owner_id() is None

        third = ActionOutboxWorker(db=db, poll_interval=5)
        stop_third = asyncio.Event()
        task_third = asyncio.create_task(third.run(stop_third))
        try:
            await asyncio.sleep(0.02)
            assert worker_module.process_owner_id() == third.worker_id
        finally:
            stop_third.set()
            await asyncio.wait_for(task_third, timeout=2)

    asyncio.run(scenario())


def test_two_workers_never_execute_the_same_claimed_row():
    async def scenario():
        lease = LeaseOutboxDB([_row()])
        db = RpcOutboxDB(lease)
        first = ActionOutboxWorker(db=db)
        second = ActionOutboxWorker(db=db)
        executed: list[str] = []

        async def fake_process(row):
            executed.append(row["lease_token"])
            assert db.rpc(
                "finalize_action_outbox",
                {
                    "p_intent_id": row["intent_id"],
                    "p_workspace_id": row["workspace_id"],
                    "p_lease_token": row["lease_token"],
                    "p_status": "succeeded",
                },
            ).execute().data is True
            return {"status": "succeeded"}

        first.process_row = fake_process
        second.process_row = fake_process

        first_result = await first.run_once()
        second_result = await second.run_once()

        assert first_result["claimed"] == 1
        assert second_result["claimed"] == 0
        assert executed == ["tok-1"]

    asyncio.run(scenario())


def test_expired_lease_is_recovered_by_new_owner_and_stale_token_is_fenced():
    async def scenario():
        clock = FakeClock()
        lease = LeaseOutboxDB([_row()], clock=clock, lease_seconds=30)
        db = RpcOutboxDB(lease)
        stale_owner = ActionOutboxWorker(db=db, lease_seconds=30)
        new_owner = ActionOutboxWorker(db=db, lease_seconds=30)

        claimed_stale = await stale_owner.claim()
        assert len(claimed_stale) == 1
        stale_token = claimed_stale[0]["lease_token"]

        # A live lease is not stealable.
        assert await new_owner.claim() == []

        clock.advance(31)
        claimed_new = await new_owner.claim()
        assert len(claimed_new) == 1
        assert claimed_new[0]["lease_token"] != stale_token

        stale_finalize = db.rpc(
            "finalize_action_outbox",
            {
                "p_intent_id": "act-1",
                "p_workspace_id": "ws-1",
                "p_lease_token": stale_token,
                "p_status": "succeeded",
            },
        ).execute()
        assert stale_finalize.data is False

        new_finalize = db.rpc(
            "finalize_action_outbox",
            {
                "p_intent_id": "act-1",
                "p_workspace_id": "ws-1",
                "p_lease_token": claimed_new[0]["lease_token"],
                "p_status": "succeeded",
            },
        ).execute()
        assert new_finalize.data is True

    asyncio.run(scenario())


def test_graceful_shutdown_finishes_inflight_row_and_stops_claiming():
    async def scenario():
        lease = LeaseOutboxDB([_row()])
        db = RpcOutboxDB(lease)
        worker = ActionOutboxWorker(db=db, poll_interval=5)
        started = asyncio.Event()
        release = asyncio.Event()
        completed: list[str] = []

        async def slow_process(row):
            started.set()
            await release.wait()
            completed.append(row["intent_id"])
            return {"status": "succeeded"}

        worker.process_row = slow_process
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            stop.set()
            await asyncio.sleep(0.02)
            # In-flight work is not abandoned on shutdown.
            assert completed == []
            release.set()
            await asyncio.wait_for(task, timeout=2)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        assert completed == ["act-1"]
        assert lease.claim_calls == 1

    asyncio.run(scenario())


def test_request_stop_ends_the_loop_without_external_stop_event():
    async def scenario():
        db = RpcOutboxDB(LeaseOutboxDB([]))
        worker = ActionOutboxWorker(db=db, poll_interval=5)
        task = asyncio.create_task(worker.run(asyncio.Event()))
        await asyncio.sleep(0.05)
        worker.request_stop()
        await asyncio.wait_for(task, timeout=2)
        assert worker_module.process_owner_id() is None

    asyncio.run(scenario())


def test_claim_failure_is_retried_and_loop_survives():
    async def scenario():
        class FlakyDB:
            def __init__(self) -> None:
                self.claim_attempts = 0
                self.recovered = asyncio.Event()
                self.loop = asyncio.get_running_loop()

            def rpc(self, name, payload):
                if name == "claim_action_outbox":
                    self.claim_attempts += 1
                    if self.claim_attempts < 3:
                        raise RuntimeError("database unavailable")
                    # rpc runs in a worker thread; wake the loop safely.
                    self.loop.call_soon_threadsafe(self.recovered.set)
                    return _Result([])
                return _Result(True)

        db = FlakyDB()
        worker = ActionOutboxWorker(db=db, poll_interval=0.01, error_backoff_seconds=0.01)
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        try:
            await asyncio.wait_for(db.recovered.wait(), timeout=5)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=2)

        assert db.claim_attempts == 3

    asyncio.run(scenario())


def test_bounded_concurrency_never_exceeds_configured_limit():
    async def scenario():
        lease = LeaseOutboxDB([_row(f"act-{i}") for i in range(5)])
        db = RpcOutboxDB(lease)
        worker = ActionOutboxWorker(db=db, batch_size=5, max_concurrency=2)
        active = 0
        peak = 0

        async def fake_process(row):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return {"status": "succeeded"}

        worker.process_row = fake_process
        result = await worker.run_once()

        assert result["claimed"] == 5
        assert result["published"] == 5
        assert peak <= 2

    asyncio.run(scenario())


def test_uncertain_result_is_never_counted_as_published():
    async def scenario():
        lease = LeaseOutboxDB([_row()])
        db = RpcOutboxDB(lease)
        worker = ActionOutboxWorker(db=db)

        async def uncertain_process(row):
            return {"status": "reconciliation_required"}

        worker.process_row = uncertain_process
        result = await worker.run_once()

        assert result["claimed"] == 1
        assert result["published"] == 0
        assert result["failed"] == 1

    asyncio.run(scenario())


def test_non_terminal_outcomes_are_held_not_failed():
    async def scenario():
        lease = LeaseOutboxDB([_row("act-a"), _row("act-b"), _row("act-c")])
        db = RpcOutboxDB(lease)
        worker = ActionOutboxWorker(db=db, batch_size=3)
        statuses = {
            "act-a": "succeeded",
            "act-b": "approval_required",
            "act-c": "in_progress",
        }

        async def fake_process(row):
            return {"status": statuses[row["intent_id"]]}

        worker.process_row = fake_process
        result = await worker.run_once()

        assert result["claimed"] == 3
        assert result["published"] == 1
        assert result["failed"] == 0
        assert result["held"] == 2

    asyncio.run(scenario())


def test_configuration_bounds_are_capped():
    worker = ActionOutboxWorker(db=object(), batch_size=10_000, lease_seconds=10_000, max_concurrency=1_000)
    assert worker.batch_size == 100
    assert worker.lease_seconds == 600
    assert worker.max_concurrency == 16


def test_web_process_does_not_start_the_action_outbox_drainer():
    root = Path(__file__).resolve().parents[2]
    for name in ("lifecycle.py", "main.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert "action_outbox_worker" not in text
        assert "workers.action_outbox" not in text


def test_default_procfile_does_not_enable_the_action_outbox_drainer():
    root = Path(__file__).resolve().parents[2]
    procfile = (root / "Procfile").read_text(encoding="utf-8")
    assert "workers.action_outbox" not in procfile
