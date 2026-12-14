"""In-process scheduler for the durable KDO System Testing Engine.

Runs the existing durable queue worker as a managed background task inside the
KDO API process. PostgreSQL leases and idempotency keys coordinate multiple
KDO instances; no separate Render worker or cron service is required.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from services.kdo_system_testing_worker import (
    KdoSystemTestingWorker,
    build_worker_from_environment,
)

logger = logging.getLogger("kdo.system_testing.scheduler")

_scheduler_task: asyncio.Task | None = None
_worker: KdoSystemTestingWorker | None = None


def _enabled() -> bool:
    return os.getenv("KDO_SYSTEM_TESTING_SCHEDULER_ENABLED", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


async def start_system_testing_scheduler() -> None:
    """Start the durable testing worker inside the existing KDO process."""
    global _scheduler_task, _worker

    if not _enabled():
        logger.info("system_testing_scheduler_disabled")
        return
    if _scheduler_task is not None and not _scheduler_task.done():
        logger.info("system_testing_scheduler_already_running")
        return

    try:
        worker = build_worker_from_environment(enabled_override=True)
    except Exception as exc:
        # Scheduler configuration must never prevent the API from booting.
        logger.error(
            "system_testing_scheduler_not_started error_class=%s reason=%s",
            type(exc).__name__,
            str(exc)[:180],
        )
        return

    if worker is None:
        logger.warning("system_testing_scheduler_not_started worker_unavailable")
        return

    _worker = worker
    _scheduler_task = asyncio.create_task(
        asyncio.to_thread(worker.run),
        name="kdo-system-testing-in-process-worker",
    )
    logger.info(
        "system_testing_scheduler_started worker_id=%s workspace_id=%s",
        worker.config.worker_id,
        worker.config.workspace_id,
    )


async def stop_system_testing_scheduler() -> None:
    """Stop the in-process worker and allow its active runs to drain."""
    global _scheduler_task, _worker

    worker, task = _worker, _scheduler_task
    _worker = None
    _scheduler_task = None
    if worker is None or task is None:
        return

    worker.stop()
    timeout = max(5.0, float(worker.config.shutdown_grace_seconds) + 5.0)
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        logger.info("system_testing_scheduler_stopped")
    except asyncio.TimeoutError:
        logger.error(
            "system_testing_scheduler_shutdown_timeout worker_id=%s",
            worker.config.worker_id,
        )
    except Exception as exc:
        logger.error(
            "system_testing_scheduler_worker_failed error_class=%s reason=%s",
            type(exc).__name__,
            str(exc)[:180],
        )


def system_testing_scheduler_status() -> dict[str, Any]:
    """Return a non-sensitive in-process scheduler status snapshot."""
    task = _scheduler_task
    worker = _worker
    if worker is None or task is None:
        return {"enabled": _enabled(), "running": False, "state": "stopped"}
    return {
        "enabled": True,
        "running": not task.done(),
        "state": "running" if not task.done() else "stopped",
        "worker_id": worker.config.worker_id,
        "workspace_id": worker.config.workspace_id,
        "stats": worker.status(),
    }
