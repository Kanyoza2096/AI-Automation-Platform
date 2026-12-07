"""Dedicated Action Outbox drainer process entrypoint.

This process runs exactly one drainer loop and nothing else. It is the only
supported launcher for durable Action Outbox draining; the web process must not
import this module or start a drainer inside a Gunicorn worker.

Ownership is defended in two layers:
  - ``claim_action_outbox`` leases each row with a fencing token, so multiple
    worker processes can run safely without ever owning the same intent twice.
  - ``ActionOutboxWorker.run`` refuses a second loop in the same interpreter.

The process is inert until an operator launches it. It is deliberately absent
from the default Procfile so enabling autonomous governed execution stays an
explicit, owner-approved deployment decision.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from pathlib import Path

from services.action_outbox_worker import ActionOutboxWorker

logger = logging.getLogger("kanyoza.action_outbox")

HEARTBEAT_FILE = Path(os.getenv("KDO_HEARTBEAT_FILE", "/tmp/kdo-runtime-heartbeat.json"))


def _write_heartbeat() -> None:
    payload = {"pid": os.getpid(), "mode": "action-outbox", "timestamp": time.time()}
    tmp = HEARTBEAT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(HEARTBEAT_FILE)


def _clear_heartbeat() -> None:
    try:
        HEARTBEAT_FILE.unlink(missing_ok=True)
    except OSError:
        logger.warning("Unable to remove action-outbox heartbeat file %s", HEARTBEAT_FILE)


async def _heartbeat_loop(stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        try:
            _write_heartbeat()
        except OSError:
            logger.exception("Failed to write action-outbox heartbeat")
        try:
            await asyncio.wait_for(stopping.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pass


def _resolve_db():
    """Return the service-role client, or None when persistence is unconfigured."""
    from services.supabase import get_service_client_from_settings, supabase_service

    client = supabase_service.service_client
    if client is not None:
        return client
    return get_service_client_from_settings()


def _worker_from_env(db) -> ActionOutboxWorker:
    def _int(name: str, default: int) -> int:
        try:
            return int(os.getenv(name, str(default)))
        except ValueError:
            return default

    def _float(name: str, default: float) -> float:
        try:
            return float(os.getenv(name, str(default)))
        except ValueError:
            return default

    return ActionOutboxWorker(
        db=db,
        batch_size=_int("KDO_ACTION_OUTBOX_BATCH_SIZE", 20),
        lease_seconds=_int("KDO_ACTION_OUTBOX_LEASE_SECONDS", 120),
        max_concurrency=_int("KDO_ACTION_OUTBOX_MAX_CONCURRENCY", 1),
        poll_interval=_float("KDO_ACTION_OUTBOX_POLL_SECONDS", 2.0),
        error_backoff_seconds=_float("KDO_ACTION_OUTBOX_ERROR_BACKOFF_SECONDS", 5.0),
    )


async def run_action_outbox_drainer() -> None:
    db = _resolve_db()
    if db is None:
        # Fail closed: draining without durable persistence would execute
        # governed actions whose outcome cannot be recorded or reconciled.
        raise RuntimeError("durable action outbox database is required")

    worker = _worker_from_env(db)
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stopping.set)
        except (NotImplementedError, RuntimeError):
            pass

    heartbeat_task = asyncio.create_task(_heartbeat_loop(stopping), name="action-outbox-heartbeat")
    try:
        await worker.run(stopping)
    finally:
        stopping.set()
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass
        _clear_heartbeat()


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    asyncio.run(run_action_outbox_drainer())


if __name__ == "__main__":
    main()
