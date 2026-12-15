"""Unattended, durable worker for the KDO System Testing Engine.

The worker uses only the existing durable store (PostgreSQL in shared
deployments, SQLite for a single-process local run). It:

* recovers expired leases on start and on every cycle;
* dispatches due recurring schedules with idempotency keys;
* claims runs with ``FOR UPDATE SKIP LOCKED`` (PostgreSQL) or a locked
  transaction (SQLite);
* executes a bounded number of runs concurrently;
* heartbeats leases and cancels runs that exceed their timeout;
* retries transient failures through the queue's bounded backoff;
* records dead-letter terminal states instead of looping forever;
* writes notification records on terminal outcomes;
* honours an audited pause flag and shuts down gracefully.

No provider calls, no production mutation and no user presence are required.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any

from services.kdo_system_testing_engine import (
    KdoSystemTestingEngine,
    TestingPrincipal,
)

logger = logging.getLogger("kdo.system_testing.worker")


def _external_notifications_enabled() -> bool:
    return os.getenv("KDO_SYSTEM_TESTING_NOTIFY_EXTERNAL", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


@dataclass(frozen=True)
class WorkerConfig:
    tenant_id: str
    workspace_id: str
    actor_id: str = "kdo-system-testing-worker"
    worker_id: str = "kdo-system-testing-worker-1"
    concurrency: int = 2
    lease_seconds: int = 60
    poll_interval_seconds: float = 1.0
    run_timeout_seconds: int = 600
    dispatch_schedules: bool = True
    schedule_limit: int = 10
    emit_notifications: bool = True
    shutdown_grace_seconds: float = 30.0

    def __post_init__(self) -> None:
        for field_name in ("tenant_id", "workspace_id", "actor_id", "worker_id"):
            value = str(getattr(self, field_name) or "").strip()
            if not value:
                raise ValueError(f"worker_{field_name}_required")
        if not 1 <= int(self.concurrency) <= 32:
            raise ValueError("worker_concurrency_out_of_range")
        if not 5 <= int(self.lease_seconds) <= 3600:
            raise ValueError("worker_lease_out_of_range")
        if not 0.01 <= float(self.poll_interval_seconds) <= 60:
            raise ValueError("worker_poll_interval_out_of_range")
        if not 1 <= int(self.run_timeout_seconds) <= 24 * 3600:
            raise ValueError("worker_run_timeout_out_of_range")


@dataclass
class WorkerStats:
    cycles: int = 0
    claimed: int = 0
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0
    timed_out: int = 0
    recovered: int = 0
    schedules_dispatched: int = 0
    schedule_errors: int = 0
    execution_errors: int = 0
    last_error: str | None = None
    started_at: float = field(default_factory=time.time)
    stopped_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycles": self.cycles,
            "claimed": self.claimed,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "cancelled": self.cancelled,
            "timed_out": self.timed_out,
            "recovered": self.recovered,
            "schedules_dispatched": self.schedules_dispatched,
            "schedule_errors": self.schedule_errors,
            "execution_errors": self.execution_errors,
            "last_error": self.last_error,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
        }


class KdoSystemTestingWorker:
    """Durable worker loop. Construct with an already-configured engine."""

    def __init__(
        self,
        engine: KdoSystemTestingEngine,
        config: WorkerConfig,
        *,
        clock=time.time,
        sleep=time.sleep,
    ) -> None:
        if engine is None:
            raise ValueError("engine_required")
        self.engine = engine
        self.config = config
        self.principal = TestingPrincipal(
            tenant_id=config.tenant_id,
            workspace_id=config.workspace_id,
            actor_id=config.actor_id,
            role="operator",
        )
        self._clock = clock
        self._sleep = sleep
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._active: dict[str, Future] = {}
        self.stats = WorkerStats()
        self._executor: ThreadPoolExecutor | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def stop(self) -> None:
        self._stop.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def run(self, *, max_cycles: int | None = None) -> dict[str, Any]:
        """Run until stopped or ``max_cycles`` cycles have completed."""
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self.config.concurrency,
                thread_name_prefix="kdo-system-testing",
            )
        try:
            while not self._stop.is_set():
                self.tick()
                self.stats.cycles += 1
                if max_cycles is not None and self.stats.cycles >= max_cycles:
                    break
                if self._active:
                    wait(tuple(self._active.values()), timeout=self.config.poll_interval_seconds)
                    self._collect_finished()
                else:
                    self._stop.wait(self.config.poll_interval_seconds)
        finally:
            self._drain()
            if self._executor is not None:
                self._executor.shutdown(wait=True, cancel_futures=False)
                self._executor = None
            self.stats.stopped_at = self._clock()
        return self.status()

    def tick(self) -> dict[str, Any]:
        """One bounded cycle: recover, dispatch schedules, drain queue."""
        self._collect_finished()
        self._recover()
        if self._paused():
            return self.status()
        if self.config.dispatch_schedules:
            self._dispatch_due_schedules()
        self._claim_and_submit()
        return self.status()

    def status(self) -> dict[str, Any]:
        self._collect_finished()
        with self._lock:
            active = sorted(self._active)
        return {
            "worker_id": self.config.worker_id,
            "tenant_id": self.config.tenant_id,
            "workspace_id": self.config.workspace_id,
            "running": not self._stop.is_set(),
            "paused": self._paused(),
            "active_runs": active,
            "concurrency": self.config.concurrency,
            "stats": self.stats.to_dict(),
            "persistence": self.engine.persistence_posture(),
            "queue": self.engine.queue.counts(
                tenant_id=self.config.tenant_id,
                workspace_id=self.config.workspace_id,
            ),
        }

    # ------------------------------------------------------------------
    # Scheduling
    # ------------------------------------------------------------------

    def _dispatch_due_schedules(self) -> None:
        try:
            due = self.engine.claim_due_schedules(
                self.principal, limit=self.config.schedule_limit
            )
        except Exception as exc:
            self.stats.schedule_errors += 1
            self.stats.last_error = f"schedule_claim:{type(exc).__name__}"
            return
        for schedule in due:
            schedule_id = str(schedule["schedule_id"])
            claimed_for = schedule.get("claimed_for")
            try:
                result = self.engine.enqueue_run(
                    self.principal,
                    test_ids=schedule["test_ids"],
                    mode=schedule["mode"],
                    suite=schedule["suite"],
                    idempotency_key=f"{schedule_id}:{int(float(claimed_for or 0))}",
                )
                run_id = result["run"]["run_id"]
                self.engine.store.mark_schedule_dispatched(
                    schedule_id,
                    tenant_id=self.config.tenant_id,
                    workspace_id=self.config.workspace_id,
                    run_id=run_id,
                )
                self.engine.evidence.append(
                    tenant_id=self.config.tenant_id,
                    workspace_id=self.config.workspace_id,
                    run_id=run_id,
                    event_type="schedule_dispatched",
                    payload={
                        "schedule_id": schedule_id,
                        "suite": schedule["suite"],
                        "mode": schedule["mode"],
                        "worker_id": self.config.worker_id,
                    },
                )
                self.stats.schedules_dispatched += 1
            except Exception as exc:
                self.stats.schedule_errors += 1
                self.stats.last_error = f"schedule_dispatch:{type(exc).__name__}"
                if claimed_for is not None:
                    try:
                        self.engine.store.defer_schedule(
                            schedule_id,
                            tenant_id=self.config.tenant_id,
                            workspace_id=self.config.workspace_id,
                            next_run_at=float(claimed_for),
                        )
                    except Exception:
                        logger.warning("schedule_defer_failed schedule=%s", schedule_id)

    # ------------------------------------------------------------------
    # Queue execution
    # ------------------------------------------------------------------

    def _claim_and_submit(self) -> None:
        with self._lock:
            slots = self.config.concurrency - len(self._active)
        for _ in range(max(0, slots)):
            if self._stop.is_set():
                return
            try:
                run = self.engine.queue.claim(
                    tenant_id=self.config.tenant_id,
                    workspace_id=self.config.workspace_id,
                    worker_id=self.config.worker_id,
                    lease_seconds=self.config.lease_seconds,
                )
            except Exception as exc:
                self.stats.execution_errors += 1
                self.stats.last_error = f"claim:{type(exc).__name__}"
                return
            if run is None:
                return
            run_id = str(run["run_id"])
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self.config.concurrency,
                    thread_name_prefix="kdo-system-testing",
                )
            future = self._executor.submit(self._execute, run_id)
            with self._lock:
                self._active[run_id] = future
            self.stats.claimed += 1

    def _execute(self, run_id: str) -> None:
        watchdog: threading.Timer | None = None
        timed_out = threading.Event()

        def _timeout() -> None:
            timed_out.set()
            try:
                self.engine.cancel_run(self.principal, run_id)
            except Exception:
                pass

        watchdog = threading.Timer(self.config.run_timeout_seconds, _timeout)
        watchdog.daemon = True
        watchdog.start()
        try:
            result = self.engine.execute_run(
                self.principal,
                run_id,
                worker_id=self.config.worker_id,
                lease_seconds=self.config.lease_seconds,
                preclaimed=True,
            )
            status = str(result.get("run_status") or "")
            if status == "succeeded":
                self.stats.succeeded += 1
                self._notify(run_id, "run_succeeded", "info", "KDO test run succeeded")
            elif status == "cancelled":
                self.stats.cancelled += 1
                if timed_out.is_set():
                    self.stats.timed_out += 1
                self._notify(run_id, "run_cancelled", "warning", "KDO test run cancelled")
            else:
                self.stats.failed += 1
                self._notify(
                    run_id,
                    "run_failed",
                    "error",
                    f"KDO test run ended with status {status or 'unknown'}",
                )
        except Exception as exc:
            self.stats.execution_errors += 1
            self.stats.last_error = f"execute:{type(exc).__name__}"
            self._notify(
                run_id,
                "run_execution_error",
                "error",
                f"KDO test run raised {type(exc).__name__}",
            )
        finally:
            if watchdog is not None:
                watchdog.cancel()

    def _notify(self, run_id: str, event_type: str, severity: str, message: str) -> None:
        if not self.config.emit_notifications:
            return
        try:
            self.engine.emit_notification(
                self.principal,
                run_id=run_id,
                event_type=event_type,
                severity=severity,
                message=message,
                payload={"worker_id": self.config.worker_id, "environment": self.engine.environment},
            )
        except Exception:
            logger.warning("notification_failed run=%s event=%s", run_id, event_type)
        if severity in {"error", "critical"} and _external_notifications_enabled():
            try:
                from services.notifier import NotifierService

                NotifierService().alert(
                    f"[KDO system testing] {message} run={run_id}", level=severity
                )
            except Exception:
                logger.warning("external_notification_failed run=%s", run_id)

    def _collect_finished(self) -> None:
        with self._lock:
            finished = [run_id for run_id, future in self._active.items() if future.done()]
            for run_id in finished:
                self._active.pop(run_id, None)

    def _drain(self) -> None:
        with self._lock:
            futures = tuple(self._active.values())
        if futures:
            wait(futures, timeout=self.config.shutdown_grace_seconds)
        self._collect_finished()

    def _recover(self) -> None:
        try:
            result = self.engine.recover(self.principal)
            self.stats.recovered += int(result.get("count", 0))
        except Exception as exc:
            self.stats.last_error = f"recover:{type(exc).__name__}"

    def _paused(self) -> bool:
        try:
            state = self.engine.store.worker_state(
                tenant_id=self.config.tenant_id,
                workspace_id=self.config.workspace_id,
            )
        except Exception:
            return False
        return bool(state.get("paused"))


def build_worker_from_environment(
    engine: KdoSystemTestingEngine | None = None,
    *,
    enabled_override: bool | None = None,
) -> KdoSystemTestingWorker | None:
    """Create a worker from environment configuration.

    The standalone process honours ``KDO_SYSTEM_TESTING_WORKER_ENABLED``.
    KDO's in-process scheduler may pass ``enabled_override=True`` after
    independently checking ``KDO_SYSTEM_TESTING_SCHEDULER_ENABLED``.
    Workspace scope is mandatory. Tenant defaults to workspace, matching the
    authenticated route's ``_tenant_for`` fallback; there is no global scope.
    """
    import os

    if enabled_override is None:
        enabled = os.getenv("KDO_SYSTEM_TESTING_WORKER_ENABLED", "").strip().lower() in {
            "1", "true", "yes", "on",
        }
    else:
        enabled = bool(enabled_override)
    if not enabled:
        return None
    if engine is None:
        from services.kdo_system_testing_engine import create_engine_from_environment

        engine = create_engine_from_environment()
    if engine is None:
        return None
    posture = engine.persistence_posture()
    if not posture.get("deployment_ready"):
        raise RuntimeError(
            "worker_requires_durable_storage:"
            f"{posture.get('reason') or 'unknown'}"
        )
    workspace_id = (
        os.getenv("KDO_SYSTEM_TESTING_WORKER_WORKSPACE_ID", "").strip()
        or os.getenv("DEFAULT_WORKSPACE_ID", "").strip()
    )
    tenant_id = os.getenv("KDO_SYSTEM_TESTING_WORKER_TENANT_ID", "").strip() or workspace_id
    instance_id = os.getenv("RENDER_INSTANCE_ID", "").strip() or str(os.getpid())
    worker_id = (
        os.getenv("KDO_SYSTEM_TESTING_WORKER_ID", "").strip()
        or f"kdo-system-testing-worker-{instance_id}"
    )
    config = WorkerConfig(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        actor_id=os.getenv("KDO_SYSTEM_TESTING_WORKER_ACTOR_ID", "kdo-system-testing-worker").strip(),
        worker_id=worker_id,
        concurrency=int(os.getenv("KDO_SYSTEM_TESTING_WORKER_CONCURRENCY", "2")),
        lease_seconds=int(os.getenv("KDO_SYSTEM_TESTING_WORKER_LEASE_SECONDS", "60")),
        poll_interval_seconds=float(os.getenv("KDO_SYSTEM_TESTING_WORKER_POLL_SECONDS", "1")),
        run_timeout_seconds=int(os.getenv("KDO_SYSTEM_TESTING_WORKER_RUN_TIMEOUT_SECONDS", "600")),
        dispatch_schedules=os.getenv("KDO_SYSTEM_TESTING_WORKER_SCHEDULES", "true").strip().lower()
        in {"1", "true", "yes", "on"},
    )
    return KdoSystemTestingWorker(engine, config)


def main() -> int:  # pragma: no cover - process entrypoint
    import signal

    logging.basicConfig(level=logging.INFO)
    try:
        worker = build_worker_from_environment()
    except (RuntimeError, ValueError) as exc:
        logger.error("KDO System Testing worker configuration failed: %s", str(exc)[:240])
        return 2
    if worker is None:
        logger.error("KDO_SYSTEM_TESTING_WORKER_ENABLED is not true; worker not started")
        return 2
    signal.signal(signal.SIGTERM, lambda *_: worker.stop())
    signal.signal(signal.SIGINT, lambda *_: worker.stop())
    worker.run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
