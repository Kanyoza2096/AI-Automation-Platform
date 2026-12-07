"""WP6 — worker heartbeat path isolation and atomicity."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os

from services.worker_heartbeat import (
    HeartbeatStatus,
    clear_heartbeat,
    read_heartbeat,
    write_heartbeat,
)
from workers import action_outbox, runtime


def test_default_heartbeat_paths_are_independent():
    assert action_outbox.HEARTBEAT_FILE != runtime.HEARTBEAT_FILE
    assert action_outbox.HEARTBEAT_FILE.name != runtime.HEARTBEAT_FILE.name


def test_legacy_runtime_env_cannot_collide_with_action_outbox(monkeypatch):
    monkeypatch.delenv("KDO_SERVICE_WORKERS_HEARTBEAT_FILE", raising=False)
    monkeypatch.setenv("KDO_HEARTBEAT_FILE", str(action_outbox.HEARTBEAT_FILE))
    assert runtime._service_workers_heartbeat_path() != action_outbox.HEARTBEAT_FILE

    monkeypatch.setenv("KDO_SERVICE_WORKERS_HEARTBEAT_FILE", "/tmp/kdo-service-workers-test.json")
    assert str(runtime._service_workers_heartbeat_path()) == "/tmp/kdo-service-workers-test.json"


def test_concurrent_writes_keep_modes_distinct(tmp_path):
    outbox = tmp_path / "action-outbox.json"
    service = tmp_path / "service-workers.json"

    def write_pair(i: int) -> None:
        write_heartbeat(outbox, "action-outbox", timestamp=1000.0 + i)
        write_heartbeat(service, "SERVICE_MODE", timestamp=1000.0 + i)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write_pair, range(50)))

    outbox_evidence = read_heartbeat(
        outbox, expected_modes=("action-outbox",), max_age_seconds=10**9, now=2000.0
    )
    service_evidence = read_heartbeat(
        service, expected_modes=("SERVICE_MODE",), max_age_seconds=10**9, now=2000.0
    )
    assert outbox_evidence.status is HeartbeatStatus.OK
    assert outbox_evidence.mode == "action-outbox"
    assert service_evidence.status is HeartbeatStatus.OK
    assert service_evidence.mode == "SERVICE_MODE"

    mismatch = read_heartbeat(
        outbox, expected_modes=("SERVICE_MODE",), max_age_seconds=10**9, now=2000.0
    )
    assert mismatch.status is HeartbeatStatus.MODE_MISMATCH


def test_clear_only_removes_own_heartbeat(tmp_path):
    outbox = tmp_path / "action-outbox.json"
    service = tmp_path / "service-workers.json"
    write_heartbeat(outbox, "action-outbox", timestamp=1000.0)
    write_heartbeat(service, "SERVICE_MODE", timestamp=1000.0)

    clear_heartbeat(outbox)

    assert read_heartbeat(outbox).status is HeartbeatStatus.MISSING
    assert read_heartbeat(
        service, expected_modes=("SERVICE_MODE",), max_age_seconds=10**9, now=1001.0
    ).status is HeartbeatStatus.OK


def _spec():
    from services.operational_readiness import WorkerSpec
    return WorkerSpec(
        worker_id="worker-1",
        display_name="Worker 1",
        heartbeat_path="/tmp/test-worker-heartbeat.json",
        expected_modes=("worker-1",),
        freshness_threshold_seconds=30.0,
        enable_flag="W_ENABLED",
        default_enabled=False,
    )


def _heartbeat():
    from services.worker_heartbeat import HeartbeatEvidence
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    return HeartbeatEvidence(
        status=HeartbeatStatus.OK,
        path="/tmp/test-worker-heartbeat.json",
        mode="worker-1",
        pid=123,
        timestamp=now.timestamp(),
        observed_at=now,
        age_seconds=0.0,
    )


def test_heartbeat_alone_is_running_but_not_healthy():
    from services.operational_readiness import WorkerState, evaluate_worker
    result = evaluate_worker(
        _spec(), environ={"W_ENABLED": "true"}, heartbeat=_heartbeat()
    )
    assert result.state is WorkerState.RUNNING
    assert result.running is True
    assert result.healthy is None


def test_untyped_health_mapping_is_not_trusted():
    from services.operational_readiness import WorkerState, evaluate_worker
    result = evaluate_worker(
        _spec(),
        environ={"W_ENABLED": "true"},
        heartbeat=_heartbeat(),
        health_evidence={"status": "healthy"},
    )
    assert result.state is WorkerState.DEGRADED
    assert result.healthy is False
    assert "health_evidence_unusable" in result.reason


def test_stale_or_mismatched_health_evidence_is_degraded():
    from services.operational_readiness import WorkerState, evaluate_worker
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    base = {
        "schema_version": "kdo.worker_health.v1",
        "worker_id": "worker-1",
        "mode": "worker-1",
        "pid": 123,
        "timestamp": now.timestamp(),
        "status": "healthy",
    }
    stale = {**base, "timestamp": (now - timedelta(seconds=120)).timestamp()}
    wrong_worker = {**base, "worker_id": "worker-2"}
    wrong_mode = {**base, "mode": "SERVICE_MODE"}
    for evidence in (stale, wrong_worker, wrong_mode):
        result = evaluate_worker(
            _spec(),
            environ={"W_ENABLED": "true"},
            heartbeat=_heartbeat(),
            health_evidence=evidence,
            now=now,
        )
        assert result.state is WorkerState.DEGRADED
        assert result.healthy is False


def test_fresh_typed_health_evidence_is_healthy():
    from services.operational_readiness import WorkerState, evaluate_worker
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    result = evaluate_worker(
        _spec(),
        environ={"W_ENABLED": "true"},
        heartbeat=_heartbeat(),
        health_evidence={
            "schema_version": "kdo.worker_health.v1",
            "worker_id": "worker-1",
            "mode": "worker-1",
            "pid": 123,
            "timestamp": now.timestamp(),
            "status": "healthy",
        },
        now=now,
    )
    assert result.state is WorkerState.HEALTHY
    assert result.healthy is True
