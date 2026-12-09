"""WP6 truthful operational readiness contracts.

These tests use local fakes and disposable files only. They never open a
database, call a provider, start a worker or activate the Action Outbox.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import time

import pytest

from services.operational_readiness import (
    WorkerSpec,
    WorkerState,
    bounded_dependency_probe,
    build_operational_readiness,
    evaluate_worker,
)
from services.worker_heartbeat import (
    HeartbeatStatus,
    read_heartbeat,
    write_heartbeat,
)


NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
DEPS = {"api": (), "dep": ()}
DEPENDENCY_DEPS = {"api": ("dep",), "dep": ()}
OWNERSHIP = {"api": ("api", True), "dep": ("dep", False)}


class Report:
    def __init__(self, service_name: str, status: str, checked_at: datetime | None = NOW):
        self.service_name = service_name
        self.status = status
        self.checked_at = checked_at
        self.correlation_id = "corr-wp6"
        self.metadata = {}


def _readiness(
    reports,
    *,
    worker_specs=(),
    environ=None,
    now=NOW,
    dependencies=DEPS,
    **kwargs,
):
    return build_operational_readiness(
        health_reports=reports,
        now=now,
        dependencies=dependencies,
        service_ownership=OWNERSHIP,
        worker_specs=worker_specs,
        environ=environ or {},
        **kwargs,
    )


def _worker_spec(
    worker_id: str = "worker-1",
    *,
    required: bool = False,
    enable_flag: str | None = "W_ENABLED",
    default_enabled: bool | None = False,
) -> WorkerSpec:
    return WorkerSpec(
        worker_id=worker_id,
        display_name=worker_id,
        heartbeat_path="/tmp/wp6-test-heartbeat.json",
        expected_modes=("worker-1",),
        enable_flag=enable_flag,
        default_enabled=default_enabled,
        required=required,
    )


# ── Service readiness ──────────────────────────────────────────────────────


def test_fresh_healthy_service_evidence_is_ready():
    result = _readiness({"api": Report("api", "healthy")})
    assert result["api_state"] == "ready"
    assert result["api_ready"] is True
    assert result["platform_state"] == "ready"
    assert result["platform_ready"] is True
    assert result["services"][0]["readiness"] == "healthy"


def test_degraded_service_is_not_ready():
    result = _readiness({"api": Report("api", "degraded")})
    assert result["api_state"] == "degraded"
    assert result["api_ready"] is False
    assert result["platform_state"] == "not_ready"


def test_unavailable_service_is_not_ready():
    result = _readiness({"api": Report("api", "unhealthy")})
    assert result["api_state"] == "not_ready"
    assert result["api_ready"] is False
    assert any("service:api:unavailable" in reason for reason in result["reasons"])


def test_stale_service_evidence_is_not_healthy():
    result = _readiness(
        {"api": Report("api", "healthy", NOW - timedelta(minutes=10))},
        stale_after=timedelta(minutes=5),
    )
    assert result["api_state"] == "not_ready"
    assert result["services"][0]["readiness"] == "stale"
    assert result["platform_ready"] is False


def test_missing_service_evidence_is_unknown_not_healthy():
    result = _readiness({})
    services = {item["service_id"]: item for item in result["services"]}
    assert services["api"]["readiness"] == "unknown"
    assert result["api_state"] == "not_ready"
    assert result["api_ready"] is False


def test_unknown_dependency_propagates_to_dependent_service():
    result = _readiness(
        {"api": Report("api", "healthy")},
        dependencies=DEPENDENCY_DEPS,
    )
    services = {item["service_id"]: item for item in result["services"]}
    assert services["dep"]["readiness"] == "unknown"
    assert services["api"]["readiness"] != "healthy"
    assert result["api_ready"] is False


def test_empty_asserted_graph_is_unknown():
    result = build_operational_readiness(
        health_reports={},
        now=NOW,
        dependencies={},
        worker_specs=(),
        environ={},
    )
    assert result["api_state"] == "unknown"
    assert result["api_ready"] is False
    assert result["platform_state"] == "unknown"


# ── Bounded dependency probes ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dependency_probe_timeout_is_unknown_not_healthy():
    async def slow_probe():
        await asyncio.sleep(0.2)
        return True

    result = await bounded_dependency_probe("redis", slow_probe, timeout_seconds=0.01)
    assert result["state"] == "unknown"
    assert result["reason"] == "probe_timeout"


@pytest.mark.asyncio
async def test_dependency_probe_exception_is_unknown_not_healthy():
    async def failing_probe():
        raise RuntimeError("provider exploded")

    result = await bounded_dependency_probe("gemini", failing_probe, timeout_seconds=1.0)
    assert result["state"] == "unknown"
    assert result["reason"] == "probe_error:RuntimeError"


# ── Worker evidence ────────────────────────────────────────────────────────


def test_fresh_heartbeat_is_running_not_healthy():
    spec = _worker_spec()
    evidence = read_heartbeat(
        "/tmp/wp6-does-not-exist.json",
        expected_modes=("worker-1",),
        now=NOW,
    )
    # Use an injected fresh evidence object rather than a real file.
    from services.worker_heartbeat import HeartbeatEvidence

    fresh = HeartbeatEvidence(
        status=HeartbeatStatus.OK,
        path="/tmp/wp6-test-heartbeat.json",
        mode="worker-1",
        pid=123,
        timestamp=NOW.timestamp(),
        observed_at=NOW,
        age_seconds=0.0,
        reason="heartbeat_fresh",
    )
    result = evaluate_worker(
        spec,
        environ={"W_ENABLED": "true"},
        now=NOW,
        heartbeat=fresh,
    )
    assert evidence.status is HeartbeatStatus.MISSING
    assert result.state is WorkerState.RUNNING
    assert result.running is True
    assert result.healthy is None
    assert result.reason == "heartbeat_fresh_health_unverified"


def test_fresh_heartbeat_with_health_evidence_is_healthy():
    from services.worker_heartbeat import HeartbeatEvidence

    spec = _worker_spec()
    fresh = HeartbeatEvidence(
        status=HeartbeatStatus.OK,
        path="/tmp/wp6-test-heartbeat.json",
        mode="worker-1",
        pid=123,
        timestamp=NOW.timestamp(),
        observed_at=NOW,
        age_seconds=0.0,
    )
    result = evaluate_worker(
        spec,
        environ={"W_ENABLED": "true"},
        now=NOW,
        heartbeat=fresh,
        health_evidence={
            "schema_version": "kdo.worker_health.v1",
            "worker_id": "worker-1",
            "mode": "worker-1",
            "pid": 123,
            "timestamp": NOW.timestamp(),
            "status": "healthy",
        },
    )
    assert result.state is WorkerState.HEALTHY
    assert result.healthy is True


def test_enabled_worker_without_heartbeat_is_not_running():
    spec = _worker_spec()
    result = evaluate_worker(spec, environ={"W_ENABLED": "true"}, now=NOW)
    assert result.state is WorkerState.NOT_RUNNING
    assert result.running is False
    assert result.reason == "enabled_but_no_heartbeat_evidence"


def test_configured_worker_without_enable_flag_or_heartbeat_is_not_running():
    spec = _worker_spec(enable_flag=None, default_enabled=None)
    result = evaluate_worker(spec, environ={}, now=NOW)
    assert result.state is WorkerState.NOT_RUNNING
    assert result.enabled is None
    assert result.reason == "configured_but_no_heartbeat_or_enable_evidence"


def test_disabled_worker_is_disabled_not_healthy():
    spec = _worker_spec()
    result = evaluate_worker(spec, environ={"W_ENABLED": "false"}, now=NOW)
    assert result.state is WorkerState.DISABLED
    assert result.running is False
    assert result.healthy is False


def test_disabled_worker_with_fresh_heartbeat_is_unknown_conflict():
    from services.worker_heartbeat import HeartbeatEvidence

    spec = _worker_spec()
    fresh = HeartbeatEvidence(
        status=HeartbeatStatus.OK,
        path="/tmp/wp6-test-heartbeat.json",
        mode="worker-1",
        pid=123,
        timestamp=NOW.timestamp(),
        observed_at=NOW,
        age_seconds=0.0,
    )
    result = evaluate_worker(
        spec,
        environ={"W_ENABLED": "false"},
        now=NOW,
        heartbeat=fresh,
    )
    assert result.state is WorkerState.UNKNOWN
    assert result.reason == "configuration_disabled_but_heartbeat_present"


def test_stale_heartbeat_is_stale_and_recovers_when_fresh(tmp_path):
    path = tmp_path / "heartbeat.json"
    write_heartbeat(path, "worker-1", pid=123, timestamp=(NOW - timedelta(minutes=5)).timestamp())
    stale = read_heartbeat(path, expected_modes=("worker-1",), max_age_seconds=30, now=NOW)
    assert stale.status is HeartbeatStatus.STALE

    write_heartbeat(path, "worker-1", pid=123, timestamp=NOW.timestamp())
    fresh = read_heartbeat(path, expected_modes=("worker-1",), max_age_seconds=30, now=NOW)
    assert fresh.status is HeartbeatStatus.OK


def test_heartbeat_mode_mismatch_is_unknown(tmp_path):
    path = tmp_path / "heartbeat.json"
    write_heartbeat(path, "action-outbox", pid=123, timestamp=NOW.timestamp())
    evidence = read_heartbeat(path, expected_modes=("engineering-worker",), now=NOW)
    assert evidence.status is HeartbeatStatus.MODE_MISMATCH

    spec = WorkerSpec(
        worker_id="engineering-worker",
        display_name="Engineering",
        heartbeat_path=str(path),
        expected_modes=("engineering-worker",),
        enable_flag="W_ENABLED",
        default_enabled=False,
    )
    result = evaluate_worker(spec, environ={"W_ENABLED": "true"}, now=NOW)
    assert result.state is WorkerState.UNKNOWN
    assert result.reason == "heartbeat_mode_mismatch"


def test_heartbeat_invalid_payload_is_unknown(tmp_path):
    path = tmp_path / "heartbeat.json"
    path.write_text("{not-json", encoding="utf-8")
    evidence = read_heartbeat(path, expected_modes=("worker-1",), now=NOW)
    assert evidence.status is HeartbeatStatus.INVALID

    spec = _worker_spec()
    result = evaluate_worker(
        spec,
        environ={"W_ENABLED": "true"},
        now=NOW,
        heartbeat=evidence,
    )
    assert result.state is WorkerState.UNKNOWN
    assert result.reason.startswith("heartbeat_invalid:")


def test_heartbeat_dead_pid_is_unavailable(tmp_path):
    path = tmp_path / "heartbeat.json"
    write_heartbeat(path, "worker-1", pid=999999, timestamp=NOW.timestamp())
    evidence = read_heartbeat(
        path,
        expected_modes=("worker-1",),
        now=NOW,
        pid_probe=lambda _pid: False,
    )
    assert evidence.status is HeartbeatStatus.PID_DEAD

    spec = _worker_spec()
    result = evaluate_worker(
        spec,
        environ={"W_ENABLED": "true"},
        now=NOW,
        heartbeat=evidence,
    )
    assert result.state is WorkerState.UNAVAILABLE
    assert result.running is False


# ── Platform readiness vs API liveness ─────────────────────────────────────


def test_api_live_worker_dead_is_not_platform_ready():
    spec = _worker_spec(required=True)
    result = _readiness(
        {"api": Report("api", "healthy")},
        worker_specs=(spec,),
        environ={"W_ENABLED": "true"},
        liveness={"api_process": "alive", "boot_completed": True},
    )
    assert result["liveness"]["api_process"] == "alive"
    assert result["api_ready"] is True
    assert result["platform_ready"] is False
    assert result["platform_state"] == "not_ready"
    workers = {item["worker_id"]: item for item in result["workers"]}
    assert workers["worker-1"]["state"] == "not_running"


def test_optional_unverified_worker_makes_platform_degraded():
    spec = _worker_spec(required=False, enable_flag=None, default_enabled=None)
    result = _readiness(
        {"api": Report("api", "healthy")},
        worker_specs=(spec,),
        environ={},
    )
    assert result["api_ready"] is True
    assert result["platform_ready"] is False
    assert result["platform_state"] == "degraded"
    assert "worker-1" in result["evidence"]["workers_unverified_optional"]


def test_required_worker_running_without_health_evidence_is_degraded():
    from services.worker_heartbeat import HeartbeatEvidence

    spec = _worker_spec(required=True)
    fresh = HeartbeatEvidence(
        status=HeartbeatStatus.OK,
        path="/tmp/wp6-test-heartbeat.json",
        mode="worker-1",
        pid=123,
        timestamp=NOW.timestamp(),
        observed_at=NOW,
        age_seconds=0.0,
    )
    result = _readiness(
        {"api": Report("api", "healthy")},
        worker_specs=(spec,),
        environ={"W_ENABLED": "true"},
        heartbeat_reader=lambda _spec: fresh,
    )
    assert result["api_ready"] is True
    assert result["platform_ready"] is False
    assert result["platform_state"] == "degraded"


def test_required_worker_with_health_evidence_allows_platform_ready():
    from services.worker_heartbeat import HeartbeatEvidence

    spec = _worker_spec(required=True)
    fresh = HeartbeatEvidence(
        status=HeartbeatStatus.OK,
        path="/tmp/wp6-test-heartbeat.json",
        mode="worker-1",
        pid=123,
        timestamp=NOW.timestamp(),
        observed_at=NOW,
        age_seconds=0.0,
    )
    result = _readiness(
        {"api": Report("api", "healthy")},
        worker_specs=(spec,),
        environ={"W_ENABLED": "true"},
        heartbeat_reader=lambda _spec: fresh,
        worker_health_evidence={"worker-1": {
            "schema_version": "kdo.worker_health.v1",
            "worker_id": "worker-1",
            "mode": "worker-1",
            "pid": 123,
            "timestamp": NOW.timestamp(),
            "status": "healthy",
        }},
    )
    assert result["api_ready"] is True
    assert result["platform_ready"] is True
    assert result["platform_state"] == "ready"


def test_public_projection_strips_heartbeat_path_and_pid(tmp_path):
    from services.worker_heartbeat import HeartbeatEvidence

    spec = _worker_spec()
    fresh = HeartbeatEvidence(
        status=HeartbeatStatus.OK,
        path="/tmp/private-heartbeat.json",
        mode="worker-1",
        pid=4242,
        timestamp=NOW.timestamp(),
        observed_at=NOW,
        age_seconds=0.0,
    )
    result = _readiness(
        {"api": Report("api", "healthy")},
        worker_specs=(spec,),
        environ={"W_ENABLED": "true"},
        heartbeat_reader=lambda _spec: fresh,
    )
    assert result["workers"][0]["heartbeat"]["pid"] == 4242
    public = result["public_workers"][0]
    assert "heartbeat" not in public
    assert public["state"] == "running"
    assert "/" not in public["evidence_source"]
    assert "4242" not in json.dumps(public)


# ── Worker probe and engineering worker heartbeat wiring ───────────────────


def test_worker_health_probe_rejects_mode_mismatch(tmp_path, monkeypatch):
    heartbeat = tmp_path / "heartbeat.json"
    heartbeat.write_text(
        json.dumps({"pid": os.getpid(), "mode": "action-outbox", "timestamp": time.time()}),
        encoding="utf-8",
    )
    monkeypatch.setenv("KDO_HEARTBEAT_FILE", str(heartbeat))
    monkeypatch.setenv("KDO_HEARTBEAT_EXPECTED_MODE", "engineering-worker")
    from scripts.worker_health import main

    assert main() == 1


def test_worker_health_probe_accepts_matching_mode(tmp_path, monkeypatch):
    heartbeat = tmp_path / "heartbeat.json"
    heartbeat.write_text(
        json.dumps({"pid": os.getpid(), "mode": "engineering-worker", "timestamp": time.time()}),
        encoding="utf-8",
    )
    monkeypatch.setenv("KDO_HEARTBEAT_FILE", str(heartbeat))
    monkeypatch.setenv("KDO_HEARTBEAT_EXPECTED_MODE", "engineering-worker")
    from scripts.worker_health import main

    assert main() == 0


def test_worker_health_probe_rejects_dead_pid(tmp_path, monkeypatch):
    heartbeat = tmp_path / "heartbeat.json"
    heartbeat.write_text(
        json.dumps({"pid": 999999999, "mode": "engineering-worker", "timestamp": time.time()}),
        encoding="utf-8",
    )
    monkeypatch.setenv("KDO_HEARTBEAT_FILE", str(heartbeat))
    monkeypatch.setenv("KDO_HEARTBEAT_EXPECTED_MODE", "engineering-worker")
    from scripts.worker_health import main

    assert main() == 1


def test_engineering_worker_disabled_does_not_write_heartbeat(tmp_path):
    from services.kdo_engineering_worker_process import run_worker

    heartbeat = tmp_path / "engineering-heartbeat.json"
    result = run_worker({
        "KDO_ENGINEERING_WORKER_ENABLED": "false",
        "KDO_ENGINEERING_HEARTBEAT_FILE": str(heartbeat),
    })
    assert result == 0
    assert heartbeat.exists() is False


def test_engineering_heartbeat_path_uses_existing_env_contract():
    from services.kdo_engineering_worker_process import engineering_heartbeat_path

    assert engineering_heartbeat_path({}) == "/tmp/kdo-runtime-heartbeat-engineering.json"
    assert engineering_heartbeat_path({
        "KDO_ENGINEERING_HEARTBEAT_FILE": "/tmp/custom-engineering.json",
    }) == "/tmp/custom-engineering.json"


# ── Configuration is not runtime health ────────────────────────────────────


@pytest.mark.asyncio
async def test_health_deep_reports_configured_not_ok(monkeypatch):
    from types import SimpleNamespace
    import api.routers.system as system

    class FakeState:
        container = None
        boot_completed = True

    class FakeApp:
        state = FakeState()

    class FakeRequest:
        app = FakeApp()

    monkeypatch.setattr(
        system,
        "_operational_readiness",
        lambda _request: {
            "api_state": "not_ready",
            "platform_state": "not_ready",
            "api_ready": False,
            "platform_ready": False,
            "public_workers": [],
        },
    )

    class FakeSettings:
        page_access_token = "configured-facebook-token"
        gemini_key = "configured-key"
        supabase_enabled = True

    monkeypatch.setattr("config.settings.settings", FakeSettings())
    monkeypatch.setattr(
        "repositories.social_account_repository.SocialAccountRepository.find_by_platform",
        lambda self, _platform: (_ for _ in ()).throw(RuntimeError("no durable store")),
    )

    response = await system.health_deep(FakeRequest())
    payload = json.loads(response.body)
    assert payload["status"] == "configured"
    assert payload["live_evidence"] is False
    assert payload["services"]["gemini"]["status"] == "configured"
    assert payload["services"]["gemini"]["live_evidence"] is False
    assert payload["readiness_state"] == "not_ready"


@pytest.mark.asyncio
async def test_unified_health_ok_requires_readiness_not_configured_signals(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from lifecycle import health_registry
    from services import unified_health

    monkeypatch.setenv("KDO_HEARTBEAT_FILE", str(tmp_path / "no-action-outbox.json"))
    monkeypatch.setenv(
        "KDO_ENGINEERING_HEARTBEAT_FILE", str(tmp_path / "no-engineering.json")
    )
    monkeypatch.setenv("SERVICE_MODE", "web")
    monkeypatch.setattr(health_registry, "read_snapshot", lambda: {})

    class FakeDfmo:
        def get_status(self):
            return {
                "infrastructure_score": 100,
                "event_schema_score": 100,
                "workflow_score": 100,
            }

    class FakeMeta:
        async def check_health_async(self):
            return {"status": "healthy", "overall": "nominal"}

    monkeypatch.setattr("core.circulation_monitor.dfmo", FakeDfmo())
    monkeypatch.setattr("services.meta_engine.meta_engine", FakeMeta())
    monkeypatch.setattr(
        "services.director.director", SimpleNamespace(running=True)
    )
    monkeypatch.setattr(
        "services.supabase.get_service_client_from_settings", lambda: None
    )

    result = await unified_health.collect_unified_health(container=None)
    assert result["ok"] is False
    assert result["overall_is_advisory"] is True
    assert result["readiness"]["api_state"] == "unknown"
    assert "healthy" not in result["message"].lower()


def test_health_monitor_unknown_services_are_not_healthy():
    from services.health_monitor_service import HealthMonitorService

    monitor = HealthMonitorService(container=None)
    monitor._checks_completed = 1
    monitor._last_health_check_time = 0
    monitor._last_health_snapshot = {"A": "unknown"}

    result = monitor.health_check()
    assert result["status"] == "unknown"
    assert result["reason"] == "unverified service observations"


def test_health_monitor_mixed_unknown_is_degraded():
    from services.health_monitor_service import HealthMonitorService

    monitor = HealthMonitorService(container=None)
    monitor._checks_completed = 1
    monitor._last_health_check_time = 0
    monitor._last_health_snapshot = {"A": "ok", "B": "unknown"}

    result = monitor.health_check()
    assert result["status"] == "degraded"
    assert result["unknown_services"] == 1


def test_system_router_readiness_separates_liveness_from_platform(tmp_path, monkeypatch):
    from lifecycle import health_registry
    import api.routers.system as system

    monkeypatch.setenv("KDO_HEARTBEAT_FILE", str(tmp_path / "no-action-outbox.json"))
    monkeypatch.setenv(
        "KDO_ENGINEERING_HEARTBEAT_FILE", str(tmp_path / "no-engineering.json")
    )
    monkeypatch.setenv("SERVICE_MODE", "web")
    monkeypatch.setattr(
        health_registry,
        "read_snapshot",
        lambda: {
            "event_bus": Report(
                "event_bus", "healthy", datetime.now(timezone.utc)
            )
        },
    )

    class FakeState:
        container = None
        boot_completed = True

    class FakeApp:
        state = FakeState()

    class FakeRequest:
        app = FakeApp()

    readiness = system._operational_readiness(FakeRequest())
    assert readiness["liveness"]["api_process"] == "alive"
    assert readiness["api_state"] == "ready"
    assert readiness["api_ready"] is True
    assert readiness["platform_ready"] is False
    assert readiness["platform_state"] == "degraded"

    public = system._public_readiness(readiness)
    assert public["workers"]
    assert all("heartbeat" not in worker for worker in public["workers"])


@pytest.mark.asyncio
async def test_read_model_observability_uses_readiness_not_runtime_install(tmp_path, monkeypatch):
    from lifecycle import health_registry
    from services.vnext_platform_control_plane_read_model import (
        build_platform_control_plane_read_model,
    )

    monkeypatch.setenv("KDO_HEARTBEAT_FILE", str(tmp_path / "no-action-outbox.json"))
    monkeypatch.setenv(
        "KDO_ENGINEERING_HEARTBEAT_FILE", str(tmp_path / "no-engineering.json")
    )
    monkeypatch.setenv("SERVICE_MODE", "web")
    monkeypatch.setattr(
        health_registry,
        "read_snapshot",
        lambda: {
            "event_bus": Report(
                "event_bus", "healthy", datetime.now(timezone.utc)
            )
        },
    )

    result = build_platform_control_plane_read_model("ws-test", db=None, runtime=None)
    observability = result["sections"]["observability"]
    assert observability["state"] == "DEGRADED"
    assert observability["data"]["readiness"]["api_state"] == "ready"
    assert observability["data"]["readiness"]["platform_ready"] is False
    assert observability["data"]["readiness"]["workers"]


# ── WP6 remediation: bounded private health evidence ───────────────────────


def _fresh_heartbeat(mode: str = "worker-1"):
    from services.worker_heartbeat import HeartbeatEvidence

    return HeartbeatEvidence(
        status=HeartbeatStatus.OK,
        path="/tmp/wp6-test-heartbeat.json",
        mode=mode,
        pid=os.getpid(),
        timestamp=NOW.timestamp(),
        observed_at=NOW,
        age_seconds=0.0,
    )


def test_health_evidence_roundtrip_is_atomic_and_private(tmp_path):
    from services.worker_health_evidence import (
        HealthEvidenceStatus,
        read_health_evidence,
        write_health_evidence,
    )

    path = tmp_path / "health.json"
    write_health_evidence(
        path,
        worker_id="worker-1",
        mode="worker-1",
        status="healthy",
        pid=os.getpid(),
        timestamp=NOW.timestamp(),
    )

    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600

    evidence = read_health_evidence(
        path,
        expected_worker_id="worker-1",
        expected_modes=("worker-1",),
        now=NOW,
    )
    assert evidence.status is HealthEvidenceStatus.OK
    assert evidence.reported_status == "healthy"
    assert evidence.age_seconds == 0.0


def test_health_evidence_missing_stale_invalid_and_mismatched_are_not_healthy(tmp_path):
    from services.worker_health_evidence import (
        HealthEvidenceStatus,
        read_health_evidence,
        write_health_evidence,
    )

    path = tmp_path / "health.json"
    missing = read_health_evidence(
        path, expected_worker_id="worker-1", expected_modes=("worker-1",), now=NOW
    )
    assert missing.status is HealthEvidenceStatus.MISSING

    write_health_evidence(
        path, worker_id="worker-1", mode="worker-1", status="healthy",
        pid=os.getpid(), timestamp=(NOW - timedelta(seconds=120)).timestamp(),
    )
    stale = read_health_evidence(
        path, expected_worker_id="worker-1", expected_modes=("worker-1",),
        max_age_seconds=30, now=NOW,
    )
    assert stale.status is HealthEvidenceStatus.STALE

    write_health_evidence(
        path, worker_id="worker-2", mode="worker-1", status="healthy",
        pid=os.getpid(), timestamp=NOW.timestamp(),
    )
    mismatch = read_health_evidence(
        path, expected_worker_id="worker-1", expected_modes=("worker-1",), now=NOW
    )
    assert mismatch.status is HealthEvidenceStatus.WORKER_MISMATCH

    write_health_evidence(
        path, worker_id="worker-1", mode="action-outbox", status="healthy",
        pid=os.getpid(), timestamp=NOW.timestamp(),
    )
    mode_mismatch = read_health_evidence(
        path, expected_worker_id="worker-1", expected_modes=("worker-1",), now=NOW
    )
    assert mode_mismatch.status is HealthEvidenceStatus.MODE_MISMATCH

    path.write_text(json.dumps({"schema_version": "wrong"}), encoding="utf-8")
    os.chmod(path, 0o600)
    invalid = read_health_evidence(
        path, expected_worker_id="worker-1", expected_modes=("worker-1",), now=NOW
    )
    assert invalid.status is HealthEvidenceStatus.INVALID


def test_readiness_consumes_producer_health_evidence_end_to_end(tmp_path):
    from services.worker_health_evidence import publish_engineering_health

    health_path = tmp_path / "engineering-health.json"
    spec = WorkerSpec(
        worker_id="engineering-worker",
        display_name="Engineering",
        heartbeat_path=str(tmp_path / "heartbeat.json"),
        expected_modes=("engineering-worker",),
        health_evidence_path=str(health_path),
        enable_flag="KDO_ENGINEERING_WORKER_ENABLED",
        default_enabled=True,
        required=True,
    )
    publish_engineering_health(
        {
            "status": "healthy",
            "worker_id": "engineering-worker",
            "started_at": NOW.isoformat(),
            "last_job_id": None,
            "last_error_code": None,
        },
        path=health_path,
        timestamp=NOW.timestamp(),
    )

    result = _readiness(
        {"api": Report("api", "healthy")},
        worker_specs=(spec,),
        environ={"KDO_ENGINEERING_WORKER_ENABLED": "true"},
        heartbeat_reader=lambda _spec: _fresh_heartbeat("engineering-worker"),
    )

    worker = result["workers"][0]
    assert worker["state"] == "healthy"
    assert worker["healthy"] is True
    assert worker["health_evidence_status"] == "ok"
    assert result["platform_ready"] is True


def test_running_self_report_is_degraded_not_healthy(tmp_path):
    from services.worker_health_evidence import publish_engineering_health

    health_path = tmp_path / "engineering-health.json"
    spec = WorkerSpec(
        worker_id="engineering-worker",
        display_name="Engineering",
        heartbeat_path=str(tmp_path / "heartbeat.json"),
        expected_modes=("engineering-worker",),
        health_evidence_path=str(health_path),
        enable_flag="KDO_ENGINEERING_WORKER_ENABLED",
        default_enabled=True,
        required=True,
    )
    publish_engineering_health(
        {"status": "running", "worker_id": "engineering-worker"},
        path=health_path,
        timestamp=NOW.timestamp(),
    )

    result = _readiness(
        {"api": Report("api", "healthy")},
        worker_specs=(spec,),
        environ={"KDO_ENGINEERING_WORKER_ENABLED": "true"},
        heartbeat_reader=lambda _spec: _fresh_heartbeat("engineering-worker"),
    )

    assert result["workers"][0]["state"] == "degraded"
    assert result["workers"][0]["healthy"] is False
    assert result["platform_ready"] is False


def test_missing_or_stale_health_evidence_degrades_readiness(tmp_path):
    spec = WorkerSpec(
        worker_id="engineering-worker",
        display_name="Engineering",
        heartbeat_path=str(tmp_path / "heartbeat.json"),
        expected_modes=("engineering-worker",),
        health_evidence_path=str(tmp_path / "absent.json"),
        enable_flag="KDO_ENGINEERING_WORKER_ENABLED",
        default_enabled=True,
        required=True,
    )
    result = _readiness(
        {"api": Report("api", "healthy")},
        worker_specs=(spec,),
        environ={"KDO_ENGINEERING_WORKER_ENABLED": "true"},
        heartbeat_reader=lambda _spec: _fresh_heartbeat("engineering-worker"),
    )
    assert result["workers"][0]["state"] == "degraded"
    assert result["workers"][0]["health_evidence_status"] == "missing"
    assert result["platform_ready"] is False


def test_heartbeat_paths_do_not_collide_between_outbox_and_service_workers():
    from services.operational_readiness import default_worker_specs

    specs = {spec.worker_id: spec for spec in default_worker_specs({})}
    assert specs["action-outbox"].heartbeat_path != specs["service-workers"].heartbeat_path
    assert specs["engineering-worker"].heartbeat_path not in {
        specs["action-outbox"].heartbeat_path,
        specs["service-workers"].heartbeat_path,
    }


def test_snapshot_age_works_without_a_running_event_loop():
    from services.health_monitor_service import HealthMonitorService

    monitor = HealthMonitorService(container=None)
    monitor._last_health_check_time = time.monotonic() - 5.0

    age = monitor._snapshot_age_seconds()

    assert age is not None
    assert 4.0 <= age <= 10.0
    assert monitor.get_stats()["snapshot_age_seconds"] is not None
