"""Honcho process entrypoint for the isolated KDO engineering worker.

The web process never imports this module. The worker is inert by default.
When enabled, it writes durable scoped heartbeats and verifies the isolated
runtime's live API before it is allowed to claim governed jobs.
"""
from __future__ import annotations

import importlib
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Callable

from services.kdo_engineering_worker_bootstrap import ProductionWorkerConfig
from services.kdo_engineering_phase16_12_container_worker import docker_cli_environment
from services.kdo_engineering_trusted_worker_host import build_trusted_gateway_worker_host
from services.kdo_engineering_worker_heartbeat import PostgresEngineeringWorkerHeartbeatStore
from services.worker_health_evidence import (
    clear_health_evidence,
    engineering_health_evidence_path,
    publish_engineering_health,
)

logger = logging.getLogger("kdo.engineering.worker.process")

HEARTBEAT_INTERVAL_SECONDS = 15
RUNTIME_PROBE_INTERVAL_SECONDS = 60
RUNTIME_RETRY_INTERVAL_SECONDS = 20
ENGINEERING_HEARTBEAT_DEFAULT = "/tmp/kdo-runtime-heartbeat-engineering.json"


def engineering_heartbeat_path(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    return env.get("KDO_ENGINEERING_HEARTBEAT_FILE", ENGINEERING_HEARTBEAT_DEFAULT)


def validate_docker_runtime(
    docker_binary: str = "docker",
    *,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., Any] = subprocess.run,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Fail closed unless both the Docker CLI and its daemon are reachable."""
    if not isinstance(docker_binary, str) or not docker_binary.strip():
        raise RuntimeError("docker_binary_configuration_invalid")
    if which(docker_binary) is None:
        raise RuntimeError("docker_cli_unavailable")
    try:
        result = runner(
            [docker_binary, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
            env=docker_cli_environment(os.environ if environ is None else environ),
        )
    except Exception as exc:
        raise RuntimeError("docker_daemon_unavailable") from exc
    if getattr(result, "returncode", 1) != 0 or not str(getattr(result, "stdout", "")).strip():
        raise RuntimeError("docker_daemon_unavailable")


def _load_factory(spec: str) -> Callable[..., Mapping[str, Any]]:
    module_name, separator, attribute = spec.partition(":")
    if not separator or not module_name.strip() or not attribute.strip():
        raise RuntimeError("trusted_worker_host_factory_path_invalid")
    module = importlib.import_module(module_name)
    factory = getattr(module, attribute, None)
    if not callable(factory):
        raise RuntimeError("trusted_worker_host_factory_not_callable")
    return factory


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def run_worker(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    config = ProductionWorkerConfig.from_env(env)
    if not config.enabled:
        logger.info("Engineering worker is disabled; process exits without polling.")
        return 0

    factory_spec = env.get("KDO_ENGINEERING_WORKER_HOST_FACTORY", "").strip()
    if not factory_spec:
        raise RuntimeError("trusted_worker_host_factory_required_when_worker_enabled")
    host_factory = _load_factory(factory_spec)

    if config.test_execution_mode == "remote":
        if config.remote_tests_enabled is not True:
            raise RuntimeError("worker_test_execution_mode_not_authorized")
    elif config.test_execution_mode == "docker":
        validate_docker_runtime(env.get("KDO_ENGINEERING_DOCKER_BINARY", "docker"), environ=env)
    else:
        raise RuntimeError("worker_test_execution_mode_not_authorized")

    import psycopg

    def connection_factory():
        return psycopg.connect(config.database_url, connect_timeout=5)

    heartbeat_store = PostgresEngineeringWorkerHeartbeatStore(connection_factory)
    started_at = datetime.now(timezone.utc)
    runtime_provider = "daytona" if config.test_execution_mode == "remote" else "docker"
    runtime_image = (
        env.get("KDO_ENGINEERING_DAYTONA_WORKER_IMAGE", "").strip()
        if runtime_provider == "daytona"
        else env.get("KDO_ENGINEERING_WORKER_IMAGE", "").strip()
    )
    runtime_sdk_version = (
        env.get("KDO_ENGINEERING_DAYTONA_SDK_VERSION", "").strip()
        if runtime_provider == "daytona"
        else ""
    )
    runtime_metadata = {
        "image_ref": runtime_image,
        "sdk_version": runtime_sdk_version,
    }

    state_lock = threading.Lock()
    state: dict[str, Any] = {
        "status": "starting",
        "worker_id": config.worker_id,
        "started_at": started_at.isoformat(),
        "last_job_result_at": None,
        "last_job_id": None,
        "last_error_code": None,
        "stopped_at": None,
    }
    runtime_state: dict[str, Any] = {
        "status": "unavailable",
        "checked_at": None,
        "last_probe_monotonic": 0.0,
        "error_code": "runtime_probe_not_completed",
    }
    stopping = threading.Event()
    heartbeat_stop = threading.Event()

    def stop(_signum: int, _frame: Any) -> None:
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    def persist_heartbeat() -> None:
        with state_lock:
            snapshot = dict(state)
            runtime = dict(runtime_state)
        heartbeat_store.record(
            tenant_id=config.tenant_id,
            workspace_id=config.workspace_id,
            worker_id=config.worker_id,
            worker_status=(
                snapshot.get("status")
                if snapshot.get("status") in {"starting", "running", "stopped", "failed"}
                else "running"
            ),
            runtime_provider=runtime_provider,
            runtime_status=runtime["status"],
            execution_mode=config.test_execution_mode,
            runtime_checked_at=_parse_timestamp(runtime.get("checked_at")),
            started_at=_parse_timestamp(snapshot.get("started_at")),
            stopped_at=_parse_timestamp(snapshot.get("stopped_at")),
            last_job_id=snapshot.get("last_job_id"),
            last_job_result_at=_parse_timestamp(snapshot.get("last_job_result_at")),
            last_error_code=snapshot.get("last_error_code"),
            runtime_metadata=runtime_metadata,
        )

    def probe_runtime(remote_provider: Any) -> bool:
        checked_at = datetime.now(timezone.utc)
        try:
            if runtime_provider == "daytona":
                probe = getattr(remote_provider, "probe_connection", None)
                if not callable(probe):
                    raise RuntimeError("daytona_readiness_probe_unavailable")
                result = probe()
                if not isinstance(result, Mapping) or result.get("status") != "ready":
                    raise RuntimeError("daytona_readiness_probe_unverified")
            else:
                validate_docker_runtime(
                    env.get("KDO_ENGINEERING_DOCKER_BINARY", "docker"),
                    environ=env,
                )
            with state_lock:
                runtime_state.update({
                    "status": "ready",
                    "checked_at": checked_at.isoformat(),
                    "last_probe_monotonic": time.monotonic(),
                    "error_code": None,
                })
            logger.info(
                "Engineering isolated runtime readiness verified: provider=%s mode=%s",
                runtime_provider,
                config.test_execution_mode,
            )
            return True
        except Exception as exc:
            with state_lock:
                runtime_state.update({
                    "status": "unavailable",
                    "checked_at": checked_at.isoformat(),
                    "last_probe_monotonic": time.monotonic(),
                    "error_code": type(exc).__name__,
                })
            with state_lock:
                state["last_error_code"] = type(exc).__name__
            logger.warning(
                "Engineering isolated runtime readiness probe failed: provider=%s error=%s",
                runtime_provider,
                type(exc).__name__,
            )
            # A previously ready worker must stop claiming/executing jobs if
            # the isolated runtime later fails its live readiness check.
            if state.get("status") == "running":
                stopping.set()
            return False

    def publish_health(snapshot: Mapping[str, Any]) -> None:
        with state_lock:
            state.update(dict(snapshot))
            runtime_ready = runtime_state.get("status") == "ready"
        logger.info("Engineering worker health: %s", dict(snapshot))
        persist_heartbeat()
        reported = str(snapshot.get("status") or "unknown").strip().lower()
        if runtime_ready and reported in {"running", "starting", "ready"}:
            reported = "ready"
        try:
            publish_engineering_health(
                {**dict(snapshot), "worker_id": config.worker_id, "status": reported},
                environ=env,
            )
        except OSError:
            logger.warning("Engineering worker health evidence write failed")

    def heartbeat_loop(remote_provider: Any) -> None:
        while not stopping.is_set() and not heartbeat_stop.wait(HEARTBEAT_INTERVAL_SECONDS):
            with state_lock:
                last_probe = float(runtime_state.get("last_probe_monotonic") or 0.0)
            if time.monotonic() - last_probe >= RUNTIME_PROBE_INTERVAL_SECONDS:
                probe_runtime(remote_provider)
            try:
                persist_heartbeat()
                with state_lock:
                    snapshot = dict(state)
                    runtime_ready = runtime_state.get("status") == "ready"
                reported_status = (
                    "ready"
                    if runtime_ready and snapshot.get("status") == "running"
                    else str(snapshot.get("status") or "unknown")
                )
                publish_engineering_health(
                    {
                        "worker_id": config.worker_id,
                        "status": reported_status,
                        "last_job_id": snapshot.get("last_job_id"),
                        "last_error_code": snapshot.get("last_error_code"),
                    },
                    environ=env,
                )
            except Exception:
                # Without durable liveness the Console must not report readiness,
                # and the worker must not continue claiming jobs.
                logger.exception("Engineering worker heartbeat persistence failed")
                stopping.set()

    try:
        # Startup liveness is persisted before optional host composition. Runtime
        # readiness remains unavailable until the provider has answered a live
        # read-only API probe.
        persist_heartbeat()
        publish_engineering_health(
            {"worker_id": config.worker_id, "status": "starting"},
            environ=env,
        )
        host_arguments = host_factory(config=config, connection_factory=connection_factory)
        if not isinstance(host_arguments, Mapping):
            raise RuntimeError("trusted_worker_host_factory_must_return_mapping")

        remote_provider = host_arguments.get("remote_test_provider")
        host = build_trusted_gateway_worker_host(
            config=config,
            connection_factory=connection_factory,
            **dict(host_arguments),
        )
        with state_lock:
            state["status"] = "running"

        probe_runtime(remote_provider)
        persist_heartbeat()
        heartbeat_thread = threading.Thread(
            target=heartbeat_loop,
            args=(remote_provider,),
            name="kdo-engineering-heartbeat",
            daemon=True,
        )
        heartbeat_thread.start()

        # Do not claim any durable queue job until the selected isolated runtime
        # has passed a fresh live readiness probe. While unavailable, this
        # process reports its degraded state and retries without polling.
        while not stopping.is_set():
            with state_lock:
                runtime_ready = runtime_state["status"] == "ready"
            if runtime_ready:
                break
            stopping.wait(RUNTIME_RETRY_INTERVAL_SECONDS)
            if not stopping.is_set():
                probe_runtime(remote_provider)

        if stopping.is_set():
            result: Mapping[str, Any] = {"status": "stopped_before_runtime_ready"}
        else:
            result = host["run"](
                stopping=stopping,
                health_sink=publish_health,
            )
        with state_lock:
            state["status"] = "stopped"
            state["stopped_at"] = datetime.now(timezone.utc).isoformat()
        persist_heartbeat()
        logger.info("Engineering worker stopped: status=%s", result.get("status", "unknown"))
        return 0
    except Exception as exc:
        with state_lock:
            state["status"] = "failed"
            state["last_error_code"] = type(exc).__name__
            state["stopped_at"] = datetime.now(timezone.utc).isoformat()
        try:
            persist_heartbeat()
        except Exception:
            logger.exception("Unable to persist failed Engineering Worker heartbeat")
        raise
    finally:
        heartbeat_stop.set()
        thread = locals().get("heartbeat_thread")
        if thread is not None:
            thread.join(timeout=5)
        clear_health_evidence(engineering_health_evidence_path(env))


def run_disabled_startup_auth_diagnostic(
    environ: Mapping[str, str] | None = None,
    diagnostic_runner: Callable[[], int] | None = None,
) -> int | None:
    """Run the explicit one-shot auth check without enabling worker execution."""
    env = os.environ if environ is None else environ
    if env.get("KDO_ENGINEERING_WORKLOAD_AUTH_DIAGNOSTIC", "").strip().lower() != "true":
        return None
    if diagnostic_runner is None:
        from scripts.engineering_workload_auth_diagnostic import run as diagnostic_runner
    return int(diagnostic_runner())


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config = ProductionWorkerConfig.from_env()
    if not config.enabled:
        # Optional one-shot workload-auth diagnostic runs before the inert wait.
        # It exercises only nonce/token/DPoP/resource authorization; it never
        # composes a host, opens the job queue, or executes work. The worker
        # remains disabled regardless of the diagnostic result.
        diagnostic_exit_code = run_disabled_startup_auth_diagnostic()
        if diagnostic_exit_code is not None:
            logger.info(
                "Engineering workload authentication diagnostic completed: exit_code=%s",
                diagnostic_exit_code,
            )

        # Keep the Honcho-managed worker slot alive but completely inert. This
        # prevents a clean early exit from being interpreted as a failed
        # Procfile process while guaranteeing no DB poll or Docker launch.
        stopping = threading.Event()

        def stop(_signum: int, _frame: Any) -> None:
            stopping.set()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        logger.info("Engineering worker is disabled; waiting without polling.")
        stopping.wait()
        return
    raise SystemExit(run_worker())


if __name__ == "__main__":
    main()
