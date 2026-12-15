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
    build_worker_from_environment,
    main as worker_main,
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


def test_schedule_survives_worker_restart_and_dispatches_again(tmp_path):
    principal = _principal()
    engine = _engine(tmp_path)
    schedule = engine.upsert_schedule(principal, interval_seconds=60, start_at=0)
    worker = KdoSystemTestingWorker(
        engine,
        WorkerConfig(tenant_id="tenant-1", workspace_id="ws-1", concurrency=1),
    )
    try:
        worker.tick()
        _wait_for_idle(worker)
        first_run_id = engine.list_schedules(principal)[0]["last_run_id"]
        assert first_run_id
        engine.store.defer_schedule(
            schedule["schedule_id"],
            tenant_id="tenant-1",
            workspace_id="ws-1",
            next_run_at=1.0,
        )
    finally:
        engine.close()

    restarted = _engine(tmp_path)
    worker2 = KdoSystemTestingWorker(
        restarted,
        WorkerConfig(
            tenant_id="tenant-1",
            workspace_id="ws-1",
            worker_id="worker-restarted",
            concurrency=1,
        ),
    )
    try:
        schedules = restarted.list_schedules(principal)
        assert schedules[0]["schedule_id"] == schedule["schedule_id"]
        worker2.tick()
        _wait_for_idle(worker2)
        assert worker2.status()["stats"]["schedules_dispatched"] == 1
        second_run_id = restarted.list_schedules(principal)[0]["last_run_id"]
        assert second_run_id and second_run_id != first_run_id
        assert restarted.get_run(principal, second_run_id)["status"] == "succeeded"
    finally:
        restarted.close()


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


def test_paused_worker_does_not_dispatch_schedules(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    engine.upsert_schedule(principal, interval_seconds=60, start_at=0)
    engine.pause_worker(principal, reason="maintenance")
    worker = KdoSystemTestingWorker(
        engine,
        WorkerConfig(tenant_id="tenant-1", workspace_id="ws-1", concurrency=1),
    )
    try:
        worker.tick()
        assert worker.status()["stats"]["schedules_dispatched"] == 0
        assert engine.queue.counts(tenant_id="tenant-1", workspace_id="ws-1")["pending"] == 0
        engine.resume_worker(principal)
        worker.tick()
        _wait_for_idle(worker)
        assert worker.status()["stats"]["schedules_dispatched"] == 1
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


def _worker_env(monkeypatch, **values):
    for key in (
        "KDO_SYSTEM_TESTING_WORKER_ENABLED",
        "KDO_SYSTEM_TESTING_WORKER_TENANT_ID",
        "KDO_SYSTEM_TESTING_WORKER_WORKSPACE_ID",
        "KDO_SYSTEM_TESTING_WORKER_ACTOR_ID",
        "KDO_SYSTEM_TESTING_WORKER_ID",
        "KDO_SYSTEM_TESTING_WORKER_CONCURRENCY",
        "KDO_SYSTEM_TESTING_WORKER_LEASE_SECONDS",
        "KDO_SYSTEM_TESTING_WORKER_POLL_SECONDS",
        "KDO_SYSTEM_TESTING_WORKER_RUN_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, str(value))


def test_worker_startup_is_disabled_without_explicit_opt_in(tmp_path, monkeypatch):
    _worker_env(monkeypatch)
    assert build_worker_from_environment(_engine(tmp_path)) is None
    assert worker_main() == 2


def test_worker_startup_requires_tenant_workspace_and_durable_store(tmp_path, monkeypatch):
    _worker_env(monkeypatch, KDO_SYSTEM_TESTING_WORKER_ENABLED="true")
    with pytest.raises(ValueError, match="worker_tenant_id_required"):
        build_worker_from_environment(_engine(tmp_path))

    _worker_env(
        monkeypatch,
        KDO_SYSTEM_TESTING_WORKER_ENABLED="true",
        KDO_SYSTEM_TESTING_WORKER_TENANT_ID="tenant-1",
        KDO_SYSTEM_TESTING_WORKER_WORKSPACE_ID="ws-1",
    )
    ephemeral = KdoSystemTestingEngine(
        db_path=":memory:",
        environment="staging",
        durable_storage=False,
        sandbox_root=str(tmp_path / "ephemeral-sandbox"),
    )
    try:
        with pytest.raises(RuntimeError, match="worker_requires_durable_storage"):
            build_worker_from_environment(ephemeral)
    finally:
        ephemeral.close()


def test_worker_startup_rejects_invalid_limits(tmp_path, monkeypatch):
    _worker_env(
        monkeypatch,
        KDO_SYSTEM_TESTING_WORKER_ENABLED="true",
        KDO_SYSTEM_TESTING_WORKER_TENANT_ID="tenant-1",
        KDO_SYSTEM_TESTING_WORKER_WORKSPACE_ID="ws-1",
        KDO_SYSTEM_TESTING_WORKER_CONCURRENCY="0",
    )
    with pytest.raises(ValueError, match="worker_concurrency_out_of_range"):
        build_worker_from_environment(_engine(tmp_path))


def test_worker_startup_builds_scoped_worker_from_valid_env(tmp_path, monkeypatch):
    _worker_env(
        monkeypatch,
        KDO_SYSTEM_TESTING_WORKER_ENABLED="true",
        KDO_SYSTEM_TESTING_WORKER_TENANT_ID="tenant-1",
        KDO_SYSTEM_TESTING_WORKER_WORKSPACE_ID="ws-1",
        KDO_SYSTEM_TESTING_WORKER_ACTOR_ID="operator-1",
        KDO_SYSTEM_TESTING_WORKER_ID="worker-1",
        KDO_SYSTEM_TESTING_WORKER_CONCURRENCY="1",
        KDO_SYSTEM_TESTING_WORKER_LEASE_SECONDS="30",
        KDO_SYSTEM_TESTING_WORKER_POLL_SECONDS="0.02",
    )
    engine = _engine(tmp_path)
    try:
        worker = build_worker_from_environment(engine)
        assert worker is not None
        assert worker.config.tenant_id == "tenant-1"
        assert worker.config.workspace_id == "ws-1"
        assert worker.config.worker_id == "worker-1"
        assert worker.config.concurrency == 1
    finally:
        engine.close()
