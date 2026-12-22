"""Autonomous recovery for failed automation jobs.

Runs in the existing application process so it reuses the configured backend
service-role credentials and does not require a separately provisioned worker.
The transactional database RPC remains authoritative for row locking,
eligibility, archival, checkpoint-resume proof, and publication-evidence
protection.

The first drain starts as soon as the scheduler starts (no boot delay) so
historical FAILED rows stop holding the Job service in a degraded state. Later
drains run on the configured interval and follow the same policy.
"""
from __future__ import annotations

import asyncio
import logging
import os

logger = logging.getLogger("kanyoza.failed_job_sweep_scheduler")

DEFAULT_INTERVAL_SECONDS = 300
MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 3600
BATCH_SIZE = 25
MAX_BATCHES_PER_DRAIN = 40
MAX_ROWS_PER_DRAIN = 1000

_scheduler_task: asyncio.Task | None = None
# Forward-only cursor carried between drains so a prefix of protected rows cannot
# starve older archivable rows when one drain hits its row cap. Best effort and
# per process: a restart simply rescans from the oldest FAILED row.
_drain_cursor: dict | None = None
# Independent forward-only cursor for the abandoned pre-side-effect STALE lane.
_abandoned_stale_cursor: dict | None = None


def _interval_seconds() -> int:
    raw = os.getenv("KDO_FAILED_JOB_SWEEP_INTERVAL_SECONDS", str(DEFAULT_INTERVAL_SECONDS))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("invalid_failed_job_sweep_interval; using default=%d", DEFAULT_INTERVAL_SECONDS)
        return DEFAULT_INTERVAL_SECONDS
    return max(MIN_INTERVAL_SECONDS, min(value, MAX_INTERVAL_SECONDS))


def _reset_drain_cursor() -> None:
    global _drain_cursor, _abandoned_stale_cursor
    _drain_cursor = None
    _abandoned_stale_cursor = None


def _service_role_job_service():
    from services.supabase import get_service_client_from_settings
    from services.job_service import JobService

    service_client = get_service_client_from_settings()
    if service_client is None:
        raise RuntimeError("failed_job_sweep_service_role_client_unavailable")
    return JobService(supabase_client=service_client)


async def run_failed_job_sweep_once() -> dict:
    """Run one bounded sweep batch using only the configured service-role client."""
    from services.failed_job_sweep import sweep_failed_automation_jobs

    result = await sweep_failed_automation_jobs(
        job_service=_service_role_job_service(),
        batch_size=BATCH_SIZE,
    )
    logger.info(
        "autonomous_failed_job_sweep_completed",
        extra={
            "event": "autonomous_failed_job_sweep_completed",
            "requeued_count": int(result.get("requeued_count") or 0),
            "archived_count": int(result.get("archived_count") or 0),
            "protected_count": int(result.get("protected_count") or 0),
            "scanned_count": int(result.get("scanned_count") or 0),
            "batch_size": BATCH_SIZE,
        },
    )
    return result


async def run_failed_job_sweep_drain() -> dict:
    """Run independent bounded lifecycle-recovery operations in one scheduler cycle."""
    global _drain_cursor, _abandoned_stale_cursor
    from services.failed_job_sweep import (
        drain_abandoned_pre_side_effect_stale_jobs,
        drain_failed_automation_jobs,
        drain_expired_unstarted_scheduled_jobs,
        drain_unrestorable_held_publish_jobs,
        mark_expired_active_automation_jobs_stale,
    )

    job_service = _service_role_job_service()
    operation_errors: dict[str, str] = {}

    # One failing recovery lane must not prevent the other lanes from running.
    stale_result: dict = {}
    try:
        stale_result = await mark_expired_active_automation_jobs_stale(
            job_service=job_service, stale_minutes=15, batch_size=BATCH_SIZE,
        )
    except Exception as exc:
        operation_errors["mark_expired_active"] = type(exc).__name__
        logger.exception(
            "autonomous_active_job_stale_detection_failed",
            extra={"event": "autonomous_active_job_stale_detection_failed", "error_class": type(exc).__name__},
        )

    try:
        result = await drain_failed_automation_jobs(
            job_service=job_service,
            batch_size=BATCH_SIZE,
            max_batches=MAX_BATCHES_PER_DRAIN,
            max_rows=MAX_ROWS_PER_DRAIN,
            after=_drain_cursor,
        )
        _drain_cursor = result.get("cursor")
    except Exception as exc:
        operation_errors["failed_jobs"] = type(exc).__name__
        logger.exception(
            "autonomous_failed_job_sweep_failed",
            extra={"event": "autonomous_failed_job_sweep_failed", "error_class": type(exc).__name__},
        )
        result = {
            "batches": 0, "scanned": 0, "requeued": 0, "archived": 0,
            "protected": 0, "reason_counts": {}, "cursor": _drain_cursor,
            "drained": False,
        }

    unstarted_result: dict = {}
    try:
        unstarted_result = await drain_expired_unstarted_scheduled_jobs(
            job_service=job_service,
            batch_size=BATCH_SIZE,
            min_age_minutes=360,
            max_batches=MAX_BATCHES_PER_DRAIN,
        )
    except Exception as exc:
        operation_errors["unstarted_scheduled"] = type(exc).__name__
        logger.exception(
            "autonomous_unstarted_job_recovery_failed",
            extra={"event": "autonomous_unstarted_job_recovery_failed", "error_class": type(exc).__name__},
        )

    held_publish_result: dict = {}
    try:
        held_publish_result = await drain_unrestorable_held_publish_jobs(
            job_service=job_service,
            batch_size=BATCH_SIZE,
            max_batches=MAX_BATCHES_PER_DRAIN,
        )
    except Exception as exc:
        operation_errors["unrestorable_held_publish"] = type(exc).__name__
        logger.exception(
            "autonomous_held_publish_checkpoint_recovery_failed",
            extra={"event": "autonomous_held_publish_checkpoint_recovery_failed", "error_class": type(exc).__name__},
        )

    abandoned_stale_result: dict = {}
    try:
        abandoned_stale_result = await drain_abandoned_pre_side_effect_stale_jobs(
            job_service=job_service,
            batch_size=BATCH_SIZE,
            max_batches=MAX_BATCHES_PER_DRAIN,
            after=_abandoned_stale_cursor,
        )
        _abandoned_stale_cursor = abandoned_stale_result.get("cursor")
    except Exception as exc:
        operation_errors["abandoned_pre_side_effect_stale"] = type(exc).__name__
        logger.exception(
            "autonomous_abandoned_pre_side_effect_stale_recovery_failed",
            extra={"event": "autonomous_abandoned_pre_side_effect_stale_recovery_failed", "error_class": type(exc).__name__},
        )

    result["active_jobs_marked_stale"] = int(stale_result.get("marked_stale_count") or 0)
    result["unstarted_archived"] = int(unstarted_result.get("archived") or 0)
    result["unstarted_protected"] = int(unstarted_result.get("protected") or 0)
    result["unstarted_drained"] = bool(unstarted_result.get("drained"))
    result["lifecycle_reason_counts"] = unstarted_result.get("reason_counts") or {}
    result["unrestorable_held_publish_archived"] = int(held_publish_result.get("archived") or 0)
    result["unrestorable_held_publish_protected"] = int(held_publish_result.get("protected") or 0)
    result["unrestorable_held_publish_drained"] = bool(held_publish_result.get("drained"))
    result["held_publish_reason_counts"] = held_publish_result.get("reason_counts") or {}
    result["abandoned_pre_side_effect_stale_archived"] = int(abandoned_stale_result.get("archived") or 0)
    result["abandoned_pre_side_effect_stale_protected"] = int(abandoned_stale_result.get("protected") or 0)
    result["abandoned_pre_side_effect_stale_drained"] = bool(abandoned_stale_result.get("drained"))
    result["abandoned_pre_side_effect_stale_reason_counts"] = abandoned_stale_result.get("reason_counts") or {}
    result["operation_errors"] = operation_errors
    logger.info(
        "autonomous_job_lifecycle_recovery_completed",
        extra={
            "event": "autonomous_job_lifecycle_recovery_completed",
            "batches": int(result.get("batches") or 0),
            "scanned_count": int(result.get("scanned") or 0),
            "requeued_count": int(result.get("requeued") or 0),
            "archived_count": int(result.get("archived") or 0),
            "protected_count": int(result.get("protected") or 0),
            "drained": bool(result.get("drained")),
            "reason_counts": result.get("reason_counts") or {},
            "active_jobs_marked_stale": int(result.get("active_jobs_marked_stale") or 0),
            "unstarted_archived": int(result.get("unstarted_archived") or 0),
            "unstarted_protected": int(result.get("unstarted_protected") or 0),
            "unstarted_drained": bool(result.get("unstarted_drained")),
            "lifecycle_reason_counts": result.get("lifecycle_reason_counts") or {},
            "unrestorable_held_publish_archived": int(result.get("unrestorable_held_publish_archived") or 0),
            "unrestorable_held_publish_protected": int(result.get("unrestorable_held_publish_protected") or 0),
            "unrestorable_held_publish_drained": bool(result.get("unrestorable_held_publish_drained")),
            "held_publish_reason_counts": result.get("held_publish_reason_counts") or {},
            "abandoned_pre_side_effect_stale_archived": int(result.get("abandoned_pre_side_effect_stale_archived") or 0),
            "abandoned_pre_side_effect_stale_protected": int(result.get("abandoned_pre_side_effect_stale_protected") or 0),
            "abandoned_pre_side_effect_stale_drained": bool(result.get("abandoned_pre_side_effect_stale_drained")),
            "abandoned_pre_side_effect_stale_reason_counts": result.get("abandoned_pre_side_effect_stale_reason_counts") or {},
            "operation_errors": operation_errors,
        },
    )
    return result


async def _sleep(seconds: int) -> None:
    """Indirection so the periodic loop's delay is testable without patching asyncio."""
    await asyncio.sleep(seconds)


async def _periodic_failed_job_sweep() -> None:
    interval = _interval_seconds()
    logger.info(
        "autonomous_failed_job_sweep_loop_started",
        extra={"event": "autonomous_failed_job_sweep_loop_started", "interval_seconds": interval},
    )
    while True:
        try:
            await run_failed_job_sweep_drain()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(
                "autonomous_failed_job_sweep_failed",
                extra={"event": "autonomous_failed_job_sweep_failed", "error_class": type(exc).__name__},
            )
        await _sleep(interval)


async def start_failed_job_sweep_scheduler() -> None:
    """Start one recurring sweep loop; safe to call repeatedly.

    The loop performs its first drain immediately, so stale FAILED rows are
    cleared as soon as the service has booted instead of after a delay.
    """
    global _scheduler_task
    enabled = os.getenv("KDO_FAILED_JOB_SWEEP_ENABLED", "true").strip().lower()
    if enabled in {"0", "false", "no", "off"}:
        logger.info("autonomous_failed_job_sweep_disabled_by_configuration")
        return
    if _scheduler_task is None or _scheduler_task.done():
        _reset_drain_cursor()
        _scheduler_task = asyncio.create_task(
            _periodic_failed_job_sweep(),
            name="autonomous-failed-job-sweep",
        )
        logger.info(
            "autonomous_failed_job_sweep_scheduler_started",
            extra={"event": "autonomous_failed_job_sweep_scheduler_started", "interval_seconds": _interval_seconds()},
        )


async def stop_failed_job_sweep_scheduler() -> None:
    """Stop and await the recurring loop during application shutdown."""
    global _scheduler_task
    task = _scheduler_task
    _scheduler_task = None
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("autonomous_failed_job_sweep_scheduler_shutdown_failed")
