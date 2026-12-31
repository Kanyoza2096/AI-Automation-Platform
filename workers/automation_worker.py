"""Automation process: governed Action Outbox drainer + due business automations.

Deployment topology: **one** Render service, **two** OS processes. The image CMD
runs ``honcho start --procfile /opt/kdo-supervisor/Procfile``, so honcho launches
``web`` and this module inside the same container, sharing one memory/CPU limit.

Why a separate process rather than the web app: ``services.action_outbox_worker``
documents that the web process must not import the drainer or start one inside a
Gunicorn worker, so governed execution never runs in the request path.

Why this process must never exit: honcho terminates *every* child when any child
exits (``honcho.manager.Manager.loop``). A crash here would take the web
application down with it. Each loop is therefore supervised in-process and
restarted with bounded backoff, and a missing database degrades this process
only. Failure is reported through worker health evidence instead of by exiting.

This module is deliberately slim: it imports neither ``lifecycle`` nor
``workers.runtime`` (both call ``boot_infrastructure``, which would duplicate the
publish outbox drainer, SLO monitor, sector reconcilers, plugin registry and
event consumers). The drainer, the business runner and the Action Kernel are all
imported lazily, so the idle process stays small and the failure-path recovery
modules are never loaded on the success path.

Governance: this process only consumes work that upstream authority already
authorized. It calls ``ActionOutboxWorker`` (governed claim + Action Kernel
execution) and ``business_automation_engine.run_due``. It admits no missions,
holds no Director role, and publishes nothing on its own authority.

Environment:

- ``SUPABASE_URL`` / ``SUPABASE_SERVICE_ROLE_KEY`` - needed to drain for real.
  Missing values leave the process idle and degraded; it does not exit.
- ``KDO_ACTION_OUTBOX_HEARTBEAT_FILE`` - liveness file, default
  ``/tmp/kdo-runtime-heartbeat-action-outbox.json``. This is the path the
  operational readiness projection already reads for ``action-outbox``.
- ``KDO_AUTOMATION_HEALTH_EVIDENCE_FILE`` - health evidence, default
  ``/tmp/kdo-runtime-automation-health.json``.
- ``KDO_AUTOMATION_BUSINESS_LOOP_ENABLED`` - ``0`` to run the drainer alone.
- ``KDO_BUSINESS_AUTOMATION_INTERVAL_SECONDS`` - poll interval, default 30.
- ``KDO_ACTION_OUTBOX_*`` - forwarded to the drainer (see ``workers.action_outbox``).
- ``KDO_AUTOMATION_DRAIN_TIMEOUT_SECONDS`` - graceful shutdown budget, default 20.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from pathlib import Path

from services.worker_health_evidence import write_health_evidence
from services.worker_heartbeat import clear_heartbeat, write_heartbeat

logger = logging.getLogger("kanyoza.automation_worker")

MODE = "automation"
WORKER_ID = "action-outbox"

HEARTBEAT_FILE = Path(
    os.getenv("KDO_ACTION_OUTBOX_HEARTBEAT_FILE", "/tmp/kdo-runtime-heartbeat-action-outbox.json")
)
HEALTH_FILE = Path(
    os.getenv("KDO_AUTOMATION_HEALTH_EVIDENCE_FILE", "/tmp/kdo-runtime-automation-health.json")
)

HEARTBEAT_INTERVAL_SECONDS = 15.0
EVIDENCE_TICK_SECONDS = 1.0
RESTART_BACKOFF_SECONDS = 1.0
MAX_RESTART_BACKOFF_SECONDS = 60.0
DB_RETRY_SECONDS = 30.0

_TRUTHY = {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def business_loop_enabled() -> bool:
    raw = (os.getenv("KDO_AUTOMATION_BUSINESS_LOOP_ENABLED") or "1").strip().lower()
    return raw in _TRUTHY


class _State:
    """Mutable process state shared by the loops and the evidence writers."""

    def __init__(self) -> None:
        self.status = "starting"
        self.error: str | None = None
        self.restarts: dict[str, int] = {}
        self.dirty = True

    def set(self, status: str, error: str | None = None) -> None:
        if (status, error) != (self.status, self.error):
            self.dirty = True
        self.status = status
        self.error = error


def _write_health(state: _State) -> None:
    try:
        write_health_evidence(
            HEALTH_FILE,
            worker_id=WORKER_ID,
            mode=MODE,
            status=state.status,
            last_error_code=state.error,
            detail={"loops": sorted(state.restarts), "restarts": sum(state.restarts.values())},
        )
    except Exception:  # evidence must never break the loops
        logger.warning("automation health evidence write failed", exc_info=True)


def _write_heartbeat() -> None:
    write_heartbeat(HEARTBEAT_FILE, MODE)


async def _evidence_loop(stopping: asyncio.Event, state: _State) -> None:
    """Publish liveness on an interval, and state changes almost immediately."""
    last_heartbeat = 0.0
    while not stopping.is_set():
        now = time.monotonic()
        try:
            if state.dirty:
                _write_health(state)
                state.dirty = False
            if now - last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                _write_heartbeat()
                last_heartbeat = now
        except OSError:
            logger.warning("automation heartbeat write failed", exc_info=True)
        try:
            await asyncio.wait_for(stopping.wait(), timeout=EVIDENCE_TICK_SECONDS)
        except asyncio.TimeoutError:
            pass


async def _supervise(name: str, factory, stopping: asyncio.Event, state: _State) -> None:
    """Run ``factory()`` forever, restarting it with bounded backoff.

    Never returns while the process is meant to keep running: honcho would stop
    the web process if this task ended the interpreter.
    """
    backoff = RESTART_BACKOFF_SECONDS
    while not stopping.is_set():
        try:
            await factory()
            if stopping.is_set():
                return
            state.set("degraded", f"{name}_exited")
            logger.error("automation loop %s exited on its own; restarting", name)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state.set("degraded", f"{name}_crashed:{type(exc).__name__}")
            logger.exception("automation loop %s crashed; restarting in %.1fs", name, backoff)
        state.restarts[name] = state.restarts.get(name, 0) + 1
        try:
            await asyncio.wait_for(stopping.wait(), timeout=backoff)
        except asyncio.TimeoutError:
            pass
        backoff = min(backoff * 2, MAX_RESTART_BACKOFF_SECONDS)


async def _outbox_loop(db, stopping: asyncio.Event, state: _State, *, outbox_worker=None) -> None:
    """Resolve the database if needed, then drain until stopped."""
    from workers.action_outbox import resolve_db, worker_from_env

    while db is None and not stopping.is_set():
        state.set("degraded", "database_unconfigured")
        logger.error(
            "automation process idle: durable action outbox database is unconfigured "
            "(SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY); retrying in %.0fs",
            DB_RETRY_SECONDS,
        )
        try:
            await asyncio.wait_for(stopping.wait(), timeout=DB_RETRY_SECONDS)
            return
        except asyncio.TimeoutError:
            db = resolve_db()

    if stopping.is_set():
        return

    worker = outbox_worker if outbox_worker is not None else worker_from_env(db)

    def _report_cycle(result=None, error=None) -> None:
        if error is None:
            # A successful claim RPC (including an empty queue) proves the
            # durable worker loop is operational. A heartbeat alone does not.
            state.set("healthy")
        else:
            state.set("degraded", f"action_outbox_poll_failed:{type(error).__name__}")
        # Refresh the evidence timestamp on every poll, not only on status
        # transitions, so an actively polling worker cannot become stale.
        state.dirty = True

    # ActionOutboxWorker invokes this only after a completed poll cycle. Until
    # the first success, readiness correctly remains degraded/running.
    worker.on_cycle = _report_cycle
    state.set("running")
    logger.info("action outbox drainer started pid=%d", os.getpid())
    await worker.run(stopping)


async def build_tasks(
    stopping: asyncio.Event,
    *,
    db,
    outbox_worker=None,
    business_runner=None,
    state: _State | None = None,
) -> list[asyncio.Task]:
    """Compose the supervised loops. Heavy imports stay lazy."""
    current = state or _State()
    tasks = [
        asyncio.create_task(_evidence_loop(stopping, current), name="automation-heartbeat"),
        asyncio.create_task(
            _supervise(
                "action-outbox-drainer",
                lambda: _outbox_loop(db, stopping, current, outbox_worker=outbox_worker),
                stopping,
                current,
            ),
            name="action-outbox-drainer",
        ),
    ]
    if business_loop_enabled():
        # This file reports Action Outbox health only. Keep business-loop
        # restarts from overwriting the drainer's successful-poll evidence.
        business_state = _State()
        if business_runner is None:
            from services.business_automation_worker import run as run_business_automation

            business_runner = run_business_automation
        interval = _env_float("KDO_BUSINESS_AUTOMATION_INTERVAL_SECONDS", 30.0)
        tasks.append(
            asyncio.create_task(
                _supervise(
                    "business-automation",
                    lambda: business_runner(stopping, interval_seconds=interval),
                    stopping,
                    business_state,
                ),
                name="business-automation",
            )
        )
    return tasks


async def _drain(tasks: list[asyncio.Task], timeout: float) -> None:
    pending = [task for task in tasks if not task.done()]
    if not pending:
        return
    _, still_pending = await asyncio.wait(pending, timeout=timeout)
    if still_pending:
        logger.warning("automation drain timed out; cancelling %d task(s)", len(still_pending))
        for task in still_pending:
            task.cancel()
        await asyncio.gather(*still_pending, return_exceptions=True)


def _install_signal_handlers(stopping: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stopping.set)
        except (NotImplementedError, RuntimeError):
            pass


async def run(*, db=None, install_signal_handlers: bool = True) -> None:
    """Run until SIGTERM/SIGINT. Never exits because a loop failed."""
    stopping = asyncio.Event()
    state = _State()
    if install_signal_handlers:
        _install_signal_handlers(stopping)

    if db is None:
        from workers.action_outbox import resolve_db

        db = resolve_db()

    tasks = await build_tasks(stopping, db=db, state=state)
    logger.info(
        "automation process started loops=%s pid=%d", [t.get_name() for t in tasks], os.getpid()
    )
    try:
        await stopping.wait()
    finally:
        state.set("stopping")
        await _drain(tasks, _env_float("KDO_AUTOMATION_DRAIN_TIMEOUT_SECONDS", 20.0))
        state.set("stopped")
        _write_health(state)
        clear_heartbeat(HEARTBEAT_FILE)
        logger.info("automation process stopped")


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    asyncio.run(run())


if __name__ == "__main__":
    main()
