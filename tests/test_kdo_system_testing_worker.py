from __future__ import annotations

import threading
import time

import pytest

from services.kdo_system_testing_engine import (
    KdoSystemTestingEngine,
    SystemTestingAuthorizationError,
    SystemTestingUnavailableError,
    TestingPrincipal,
)
from services.kdo_system_testing_worker import (
    KdoSystemTestingWorker,
    WorkerConfig,
)


def _principal(role: str = "operator", workspace: str = "ws-1") -> TestingPrincipal:
    return TestingPrincipal(
        tenant_id="tenant-1",
        workspace_id=workspace,
        actor_id=f"actor-{role}",
        role=role,
    )


def _engine(tmp_path, *, durable: bool = True) -> KdoSystemTestingEngine:
    return KdoSystemTestingEngine(
        db_path=str(tmp_path / "engine.db"),
        environment="staging",
        allow_mutation=False,
        sandbox_root=str(tmp_path / "sandbox"),
        durable_storage=durable,
    )


def _wait_for_idle(worker: KdoSystemTestingWorker, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not worker.status()["active_runs"]:
            return
        time.sleep(0.02)
    raise AssertionError("worker_runs_did_not_finish")


def test_schedule_dispatches_durable_run_and_notification(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    schedule = engine.upsert_schedule(
        principal,
        suite="local_contract",
        interval_seconds=60,
        start_at=0,
    )
    worker = KdoSystemTestingWorker(
        engine,
        WorkerConfig(
            tenant_id="tenant-1",
            workspace_id="ws-1",
            concurrency=2,
            poll_interval_seconds=0.02,
        ),
    )
    try:
        worker.tick()
        _wait_for_idle(worker)
        stats = worker.status()["stats"]
        assert stats["schedules_dispatched"] == 1
        assert stats["succeeded"] == 1
        assert stats["failed"] == 0
        schedules = engine.list_schedules(principal)
        assert schedules[0]["schedule_id"] == schedule["schedule_id"]
        assert schedules[0]["last_run_id"]
        assert schedules[0]["next_run_at"] > 0
        notifications = engine.list_notifications(principal)
        assert any(item["event_type"] == "run_succeeded" for item in notifications)
        chain = engine.evidence.verify_chain(
            tenant_id="tenant-1", workspace_id="ws-1"
        )
        assert chain["valid"] is True
    finally:
        engine.close()


def test_paused_worker_does_not_claim_and_resume_does(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    engine.pause_worker(principal, reason="maintenance")
    engine.enqueue_run(principal, test_ids=["catalog.uniqueness"])
    worker = KdoSystemTestingWorker(
        engine,
        WorkerConfig(tenant_id="tenant-1", workspace_id="ws-1", concurrency=1),
    )
    try:
        worker.tick()
        assert worker.status()["stats"]["claimed"] == 0
        assert engine.queue.counts(tenant_id="tenant-1", workspace_id="ws-1")["pending"] == 1
        engine.resume_worker(principal)
        worker.tick()
        _wait_for_idle(worker)
        assert worker.status()["stats"]["succeeded"] == 1
    finally:
        engine.close()


def test_restart_recovers_expired_lease_and_completes(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    run = engine.enqueue_run(principal, test_ids=["catalog.uniqueness"])["run"]
    claimed = engine.queue.claim(
        tenant_id="tenant-1",
        workspace_id="ws-1",
        worker_id="crashed-worker",
        lease_seconds=1,
        run_id=run["run_id"],
    )
    assert claimed is not None
    engine.close()
    time.sleep(1.1)

    restarted = _engine(tmp_path)
    worker = KdoSystemTestingWorker(
        restarted,
        WorkerConfig(
            tenant_id="tenant-1",
            workspace_id="ws-1",
            concurrency=1,
            poll_interval_seconds=0.02,
        ),
    )
    try:
        worker.tick()
        _wait_for_idle(worker)
        status = restarted.get_run(principal, run["run_id"])
        assert status["status"] == "succeeded"
        assert status["attempts"] == 2
        assert worker.status()["stats"]["recovered"] >= 1
    finally:
        restarted.close()


def test_graceful_shutdown_stops_claiming(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    engine.enqueue_run(principal, test_ids=["catalog.uniqueness"])
    worker = KdoSystemTestingWorker(
        engine,
        WorkerConfig(
            tenant_id="tenant-1",
            workspace_id="ws-1",
            concurrency=1,
            poll_interval_seconds=0.02,
        ),
    )
    try:
        worker.stop()
        result = worker.run(max_cycles=1)
        assert result["stats"]["claimed"] == 0
        assert engine.queue.counts(tenant_id="tenant-1", workspace_id="ws-1")["pending"] == 1
    finally:
        engine.close()


def test_cancellation_interrupts_execution_and_persists_cancelled_state(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    run = engine.enqueue_run(principal, test_ids=["catalog.uniqueness"])["run"]
    engine.queue.claim(
        tenant_id="tenant-1",
        workspace_id="ws-1",
        worker_id="worker-1",
        lease_seconds=60,
        run_id=run["run_id"],
    )
    original = engine._runners["catalog.uniqueness"]

    def slow_runner(context):
        time.sleep(0.2)
        return original(context)

    engine._runners["catalog.uniqueness"] = slow_runner
    result: dict = {}

    def execute() -> None:
        result.update(
            engine.execute_run(
                principal,
                run["run_id"],
                worker_id="worker-1",
                preclaimed=True,
            )
        )

    thread = threading.Thread(target=execute)
    thread.start()
    time.sleep(0.05)
    engine.cancel_run(principal, run["run_id"])
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert result["run_status"] == "cancelled"
    assert result["passed"] is False
    assert engine.get_run(principal, run["run_id"])["status"] == "cancelled"
    events = [
        item["event_type"]
        for item in engine.list_evidence(principal, run_id=run["run_id"], limit=100)
    ]
    assert "run_cancelled" in events


def test_schedule_scope_and_authorization(tmp_path):
    engine = _engine(tmp_path)
    operator = _principal()
    other = _principal(workspace="ws-2")
    engine.upsert_schedule(operator, interval_seconds=60, start_at=0)
    assert engine.list_schedules(other) == []
    with pytest.raises(SystemTestingAuthorizationError):
        engine.upsert_schedule(_principal(role="viewer"), interval_seconds=60)
    engine.close()


def test_schedule_requires_durable_storage(tmp_path):
    engine = KdoSystemTestingEngine(
        db_path=":memory:",
        environment="staging",
        durable_storage=False,
        sandbox_root=str(tmp_path / "sandbox"),
    )
    try:
        with pytest.raises(SystemTestingUnavailableError):
            engine.upsert_schedule(_principal(), interval_seconds=60)
    finally:
        engine.close()
