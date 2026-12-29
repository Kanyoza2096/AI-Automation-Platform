"""Dedicated automation process: governed Action Outbox + due business automations.

The deployment used to run only ``web`` and the engineering ``worker``. The
governed Action Outbox drainer is the single consumer of ``action_outbox`` rows
and ``ActionOutboxWorker`` documents that the web process must never import it,
so in production nothing drained governed actions at all. The same was true of
``business_automation_worker.run``, whose only caller is this process.

This module is deliberately *slim*. It imports neither ``lifecycle`` nor
``workers.runtime``: both call ``boot_infrastructure``, which starts the publish
outbox drainer, the SLO monitor, the sector reconcilers, the plugin registry and
the event consumers. Starting those a second time in a second process would
duplicate infrastructure, not add a worker. The only startup work here is:

1. resolve the service-role Supabase client (fail closed when unconfigured);
2. start the same ``ActionOutboxWorker`` the supported single-loop launcher
   (``python -m workers.action_outbox``) starts;
3. optionally start the due-business-automation loop, which reuses
   ``services.business_automation_worker.run`` unchanged.

Ownership safety is inherited, not re-implemented: ``claim_action_outbox``
leases each row with a fencing token so two processes can never own the same
intent, ``ActionOutboxWorker.run`` refuses a second loop per interpreter, and
``BusinessAutomationEngine.run_due`` reserves each scheduled run through the
durable reservation RPC rather than a process-local flag.

Required environment: whatever ``services.supabase`` settings need, namely
``SUPABASE_URL`` and ``SUPABASE_SERVICE_ROLE_KEY``. Without them the process
exits non-zero instead of running unrecordable side effects.

Optional environment:

- ``KDO_ACTION_OUTBOX_*`` - forwarded to the drainer (see ``workers.action_outbox``).
- ``KDO_BUSINESS_AUTOMATION_INTERVAL_SECONDS`` - poll interval, default 5s.
- ``KDO_AUTOMATION_BUSINESS_LOOP_ENABLED`` - set ``0`` to run the drainer alone.
- ``KDO_AUTOMATION_DRAIN_TIMEOUT_SECONDS`` - graceful shutdown budget, default 20s.
- ``KDO_AUTOMATION_HEARTBEAT_FILE`` - liveness file, default
  ``/tmp/kdo-runtime-heartbeat-automation.json``.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path

from services.worker_heartbeat import clear_heartbeat, write_heartbeat

logger = logging.getLogger("kanyoza.automation_worker")

HEARTBEAT_FILE = Path(
    os.getenv("KDO_AUTOMATION_HEARTBEAT_FILE", "/tmp/kdo-runtime-heartbeat-automation.json")
)

_TRUTHY = {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def business_loop_enabled() -> bool:
    raw = (os.getenv("KDO_AUTOMATION_BUSINESS_LOOP_ENABLED") or "1").strip().lower()
    return raw in _TRUTHY


def _write_heartbeat() -> None:
    write_heartbeat(HEARTBEAT_FILE, "automation")


async def _heartbeat_loop(stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        try:
            _write_heartbeat()
        except OSError:
            logger.exception("Failed to write automation heartbeat")
        try:
            await asyncio.wait_for(stopping.wait(), timeout=15.0)
        except asyncio.TimeoutError:
            pass


def _install_signal_handlers(stopping: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stopping.set)
        except (NotImplementedError, RuntimeError):
            pass


async def build_tasks(
    stopping: asyncio.Event,
    *,
    db,
    outbox_worker=None,
    business_runner=None,
) -> list[asyncio.Task]:
    """Compose the process's loops. Imported lazily so the module stays light."""
    from workers.action_outbox import worker_from_env

    worker = outbox_worker if outbox_worker is not None else worker_from_env(db)
    tasks = [
        asyncio.create_task(_heartbeat_loop(stopping), name="automation-heartbeat"),
        asyncio.create_task(worker.run(stopping), name="action-outbox-drainer"),
    ]
    if business_loop_enabled():
        if business_runner is None:
            from services.business_automation_worker import run as run_business_automation

            business_runner = run_business_automation
        interval = _env_float("KDO_BUSINESS_AUTOMATION_INTERVAL_SECONDS", 5.0)
        tasks.append(
            asyncio.create_task(
                business_runner(stopping, interval_seconds=interval),
                name="business-automation",
            )
        )
    return tasks


async def _drain(tasks: list[asyncio.Task], timeout: float) -> None:
    pending = [task for task in tasks if not task.done()]
    if not pending:
        return
    done, still_pending = await asyncio.wait(pending, timeout=timeout)
    if still_pending:
        logger.warning("automation drain timed out; cancelling %d task(s)", len(still_pending))
        for task in still_pending:
            task.cancel()
        await asyncio.gather(*still_pending, return_exceptions=True)
    for task in done:
        if task.cancelled():
            continue
        exc = task.exception()
        if exc is not None:
            logger.error("automation loop exited: %s", task.get_name(), exc_info=exc)


async def run(*, db=None, install_signal_handlers: bool = True) -> None:
    """Run until SIGTERM/SIGINT. Raises when durable persistence is missing."""
    if db is None:
        from workers.action_outbox import resolve_db

        db = resolve_db()
    if db is None:
        # Fail closed: draining without durable persistence would execute
        # governed actions whose outcome can never be recorded or reconciled.
        raise RuntimeError("durable action outbox database is required")

    stopping = asyncio.Event()
    if install_signal_handlers:
        _install_signal_handlers(stopping)

    tasks = await build_tasks(stopping, db=db)
    logger.info(
        "automation process started loops=%s pid=%d",
        [task.get_name() for task in tasks],
        os.getpid(),
    )
    stop_waiter = asyncio.create_task(stopping.wait(), name="automation-stop-waiter")
    try:
        # Exit if any loop finishes on its own. A dead drainer must take the
        # process down (the supervisor restarts it) rather than leave business
        # automations running with no governed-action consumer.
        done, _ = await asyncio.wait(tasks + [stop_waiter], return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task is stop_waiter or task.cancelled():
                continue
            exc = task.exception()
            logger.error(
                "automation loop %s exited; shutting the process down", task.get_name(), exc_info=exc
            )
    finally:
        stopping.set()
        stop_waiter.cancel()
        await asyncio.gather(stop_waiter, return_exceptions=True)
        await _drain(tasks, _env_float("KDO_AUTOMATION_DRAIN_TIMEOUT_SECONDS", 20.0))
        clear_heartbeat(HEARTBEAT_FILE)
        logger.info("automation process stopped")


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    asyncio.run(run())


if __name__ == "__main__":
    main()
