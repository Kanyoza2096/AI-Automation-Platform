"""WP6 — worker heartbeat path isolation and atomicity."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os

import pytest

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


def test_durable_engineering_heartbeat_store_projects_to_readiness():
    from datetime import datetime, timezone

    from services.kdo_engineering_worker_heartbeat import (
        PostgresEngineeringWorkerHeartbeatStore,
        heartbeat_evidence_from_row,
    )
    from services.operational_readiness import (
        WorkerSpec,
        WorkerState,
        build_operational_readiness,
    )

    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    row = {
        "tenant_id": "tenant-a",
        "workspace_id": "ws-a",
        "worker_id": "engineering-worker",
        "worker_status": "running",
        "runtime_provider": "docker",
        "runtime_status": "ready",
        "execution_mode": "docker",
        "runtime_checked_at": now.isoformat(),
        "last_heartbeat_at": now.isoformat(),
    }

    class Cursor:
        description = [(key,) for key in row]
        def execute(self, *_a, **_k):
            return None
        def fetchone(self):
            return tuple(row.values())
        def close(self):
            return None

    class Connection:
        def cursor(self):
            return Cursor()
        def commit(self):
            return None
        def rollback(self):
            return None
        def close(self):
            return None

    store = PostgresEngineeringWorkerHeartbeatStore(lambda: Connection())
    latest = store.latest_for_workspace(tenant_id="tenant-a", workspace_id="ws-a")
    evidence = heartbeat_evidence_from_row(
        latest,
        expected_tenant_id="tenant-a",
        expected_workspace_id="ws-a",
        expected_worker_id="engineering-worker",
        max_age_seconds=30.0,
        now=now,
    )
    assert evidence.status is HeartbeatStatus.OK
    health = {
        "schema_version": "kdo.worker_health.v1",
        "worker_id": "engineering-worker",
        "mode": "engineering-worker",
        "status": "ready",
        "pid": os.getpid(),
        "timestamp": now.timestamp(),
    }
    spec = WorkerSpec(
        worker_id="engineering-worker",
        display_name="KDO Engineering Worker",
        heartbeat_path="/tmp/unused-engineering.json",
        expected_modes=("engineering-worker",),
        freshness_threshold_seconds=30.0,
        enable_flag="KDO_ENGINEERING_WORKER_ENABLED",
        default_enabled=True,
    )
    projection = build_operational_readiness(
        health_reports={},
        worker_specs=(spec,),
        heartbeat_reader=lambda _spec: evidence,
        worker_health_evidence={"engineering-worker": health},
        now=now,
    )
    worker = projection["workers"][0]
    assert worker["state"] == WorkerState.HEALTHY.value
    assert worker["evidence_source"] == "heartbeat"


def test_configured_worker_id_and_durable_health_degradation():
    from datetime import datetime, timezone

    from services.kdo_engineering_worker_heartbeat import (
        health_evidence_from_row,
        heartbeat_evidence_from_row,
    )
    from services.operational_readiness import (
        WorkerSpec,
        WorkerState,
        build_operational_readiness,
        default_worker_specs,
    )

    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    specs = default_worker_specs({"KDO_ENGINEERING_WORKER_ID": "worker-custom"})
    assert specs[0].worker_id == "worker-custom"
    row = {
        "tenant_id": "tenant-a",
        "workspace_id": "ws-a",
        "worker_id": "worker-custom",
        "worker_status": "running",
        "runtime_status": "unavailable",
        "last_heartbeat_at": now.isoformat(),
        "runtime_checked_at": now.isoformat(),
        "runtime_metadata": {},
    }
    heartbeat = heartbeat_evidence_from_row(
        row, expected_tenant_id="tenant-a", expected_workspace_id="ws-a",
        expected_worker_id="worker-custom", max_age_seconds=30.0, now=now,
    )
    health = health_evidence_from_row(
        row, expected_tenant_id="tenant-a", expected_workspace_id="ws-a",
        expected_worker_id="worker-custom", now=now,
    )
    spec = WorkerSpec(
        worker_id="worker-custom", display_name="Worker", heartbeat_path="/tmp/unused.json",
        expected_modes=("engineering-worker",), freshness_threshold_seconds=30.0,
        enable_flag="KDO_ENGINEERING_WORKER_ENABLED", default_enabled=True,
    )
    projection = build_operational_readiness(
        health_reports={}, worker_specs=(spec,), now=now,
        heartbeat_reader=lambda _spec: heartbeat,
        worker_health_evidence={"worker-custom": health},
    )
    assert projection["workers"][0]["state"] == WorkerState.DEGRADED.value

    stale = heartbeat_evidence_from_row(
        {**row, "last_heartbeat_at": "2026-12-07T11:00:00+00:00"},
        expected_tenant_id="tenant-a", expected_workspace_id="ws-a",
        expected_worker_id="worker-custom", max_age_seconds=30.0, now=now,
    )
    assert stale.status is HeartbeatStatus.STALE

    mismatched = heartbeat_evidence_from_row(
        row, expected_tenant_id="tenant-a", expected_workspace_id="ws-b",
        expected_worker_id="worker-custom", max_age_seconds=30.0, now=now,
    )
    assert mismatched.status is HeartbeatStatus.MODE_MISMATCH


def test_durable_source_requires_full_scope_and_projects_scoped_evidence(monkeypatch):
    from datetime import datetime, timezone

    from services import kdo_engineering_worker_heartbeat as heartbeat_module
    from services.kdo_engineering_worker_heartbeat import (
        PostgresEngineeringWorkerHeartbeatStore,
        durable_engineering_heartbeat_source,
    )
    from services.operational_readiness import default_worker_specs

    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    env = {
        "KDO_ENGINEERING_DATABASE_URL": "postgresql://example/db",
        "KDO_ENGINEERING_TENANT_ID": "tenant-a",
        "KDO_ENGINEERING_WORKSPACE_ID": "ws-a",
        "KDO_ENGINEERING_WORKER_ID": "engineering-worker",
    }
    assert durable_engineering_heartbeat_source({}) is None
    partial = {key: value for key, value in env.items() if key != "KDO_ENGINEERING_WORKER_ID"}
    assert durable_engineering_heartbeat_source(partial) is None

    monkeypatch.setattr(
        PostgresEngineeringWorkerHeartbeatStore,
        "latest_for_workspace",
        lambda self, **_kwargs: {
            "worker_id": "engineering-worker",
            "worker_status": "running",
            "runtime_status": "ready",
            "last_heartbeat_at": now.isoformat(),
            "runtime_checked_at": now.isoformat(),
            "runtime_metadata": {"pid": 42},
        },
    )
    source = durable_engineering_heartbeat_source(env, now=now)
    assert source is not None
    spec = default_worker_specs(env)[0]
    heartbeat = source["heartbeat_reader"](spec)
    assert heartbeat.status.value == "ok"
    health = source["worker_health_reader"](spec)
    assert health["status"] == "ready"
    assert health["pid"] == 42
    assert heartbeat_module.engineering_readiness_kwargs(env, now=now)


@pytest.mark.asyncio
async def test_system_readiness_uses_durable_worker_reader(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    import api.routers.system as system_routes
    from services import kdo_engineering_worker_heartbeat as heartbeat_module
    from services.worker_heartbeat import HeartbeatEvidence, HeartbeatStatus

    now = datetime.now(timezone.utc)
    monkeypatch.setenv("KDO_ENGINEERING_WORKER_ENABLED", "true")
    monkeypatch.setenv("KDO_ENGINEERING_WORKER_ID", "engineering-worker")
    monkeypatch.setattr(
        heartbeat_module,
        "engineering_readiness_kwargs",
        lambda: {
            "heartbeat_reader": lambda spec: HeartbeatEvidence(
                status=HeartbeatStatus.OK,
                path="postgres:kdo_engineering_worker_heartbeats",
                mode="engineering-worker",
                timestamp=now.timestamp(),
                observed_at=now,
                age_seconds=0.0,
                max_age_seconds=spec.freshness_threshold_seconds,
                reason="durable_heartbeat_fresh_runtime_ready",
            ),
            "worker_health_reader": lambda spec: {
                "schema_version": "kdo.worker_health.v1",
                "worker_id": spec.worker_id,
                "mode": "engineering-worker",
                "status": "ready",
                "pid": 0,
                "timestamp": now.timestamp(),
                "observed_at": now.isoformat(),
            },
        },
    )
    monkeypatch.setattr(system_routes, "_health_monitor", lambda _request: None)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(boot_completed=True))
    )
    projection = system_routes._operational_readiness(request)
    worker = next(
        item for item in projection["workers"]
        if item["worker_id"] == "engineering-worker"
    )
    assert worker["state"] == "healthy"
    assert worker["heartbeat"]["path"] == "postgres:kdo_engineering_worker_heartbeats"


def test_fresh_heartbeat_does_not_mask_stale_engineering_runtime_probe():
    from datetime import datetime, timedelta, timezone

    from services.kdo_engineering_worker_heartbeat import (
        health_evidence_from_row,
        heartbeat_evidence_from_row,
    )
    from services.operational_readiness import WorkerSpec, WorkerState, evaluate_worker

    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    runtime_checked_at = now - timedelta(minutes=2)
    row = {
        "tenant_id": "tenant-a",
        "workspace_id": "ws-a",
        "worker_id": "engineering-worker",
        "worker_status": "running",
        "runtime_provider": "docker",
        "runtime_status": "ready",
        "execution_mode": "docker",
        "last_heartbeat_at": now.isoformat(),
        "runtime_checked_at": runtime_checked_at.isoformat(),
        "runtime_metadata": {},
    }

    heartbeat = heartbeat_evidence_from_row(
        row,
        expected_tenant_id="tenant-a",
        expected_workspace_id="ws-a",
        expected_worker_id="engineering-worker",
        max_age_seconds=30.0,
        runtime_max_age_seconds=90.0,
        now=now,
    )
    health = health_evidence_from_row(
        row,
        expected_tenant_id="tenant-a",
        expected_workspace_id="ws-a",
        expected_worker_id="engineering-worker",
        now=now,
    )

    assert heartbeat.status is HeartbeatStatus.STALE
    assert heartbeat.reason == "durable_runtime_probe_stale"
    assert health is not None
    assert health["timestamp"] == runtime_checked_at.timestamp()

    spec = WorkerSpec(
        worker_id="engineering-worker",
        display_name="Engineering Worker",
        heartbeat_path="/tmp/unused-engineering.json",
        expected_modes=("engineering-worker",),
        freshness_threshold_seconds=30.0,
        runtime_probe_freshness_threshold_seconds=90.0,
        enable_flag="KDO_ENGINEERING_WORKER_ENABLED",
        default_enabled=True,
    )
    result = evaluate_worker(
        spec,
        environ={"KDO_ENGINEERING_WORKER_ENABLED": "true"},
        now=now,
        heartbeat=heartbeat,
        health_evidence=health,
    )
    assert result.state is WorkerState.STALE
    assert result.healthy is None


def test_engineering_worker_probe_interval_has_its_own_freshness_window():
    from datetime import datetime, timedelta, timezone

    from services.kdo_engineering_worker_heartbeat import (
        health_evidence_from_row,
        heartbeat_evidence_from_row,
    )
    from services.operational_readiness import WorkerSpec, WorkerState, evaluate_worker

    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    runtime_checked_at = now - timedelta(seconds=60)
    row = {
        "tenant_id": "tenant-a",
        "workspace_id": "ws-a",
        "worker_id": "engineering-worker",
        "worker_status": "running",
        "runtime_status": "ready",
        "last_heartbeat_at": now.isoformat(),
        "runtime_checked_at": runtime_checked_at.isoformat(),
        "runtime_metadata": {},
    }
    heartbeat = heartbeat_evidence_from_row(
        row,
        expected_tenant_id="tenant-a",
        expected_workspace_id="ws-a",
        expected_worker_id="engineering-worker",
        max_age_seconds=30.0,
        runtime_max_age_seconds=90.0,
        now=now,
    )
    health = health_evidence_from_row(
        row,
        expected_tenant_id="tenant-a",
        expected_workspace_id="ws-a",
        expected_worker_id="engineering-worker",
        now=now,
    )
    spec = WorkerSpec(
        worker_id="engineering-worker",
        display_name="Engineering Worker",
        heartbeat_path="/tmp/unused-engineering.json",
        expected_modes=("engineering-worker",),
        freshness_threshold_seconds=30.0,
        runtime_probe_freshness_threshold_seconds=90.0,
        enable_flag="KDO_ENGINEERING_WORKER_ENABLED",
        default_enabled=True,
    )

    assert heartbeat.status is HeartbeatStatus.OK
    assert health is not None
    assert health["timestamp"] == runtime_checked_at.timestamp()
    result = evaluate_worker(
        spec,
        environ={"KDO_ENGINEERING_WORKER_ENABLED": "true"},
        now=now,
        heartbeat=heartbeat,
        health_evidence=health,
    )
    assert result.state is WorkerState.HEALTHY
    assert result.healthy is True
