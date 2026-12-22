"""Bounded recovery sweep for failed automation jobs.

Policy enforced by the transactional RPC (see
``migrations/20261215130000_checkpoint_safe_failed_job_sweep.sql``):

* a FAILED row is never restarted from step 1 and never re-published;
* a row is handed back to a worker only when a durable workflow checkpoint
  proves it can continue at the exact failed step;
* ambiguous external outcomes stay in place for reconciliation;
* every other FAILED row is snapshotted into the recovery archive and removed.

The Python layer only paginates and bounds the work. Eligibility is decided in
one transaction per call so two sweepers cannot double-process a row.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

MAX_BATCH_SIZE = 100
DEFAULT_BATCH_SIZE = 25
DEFAULT_MAX_BATCHES = 40
DEFAULT_MAX_ROWS = 1000


def _bounded_batch_size(batch_size: Any) -> int:
    try:
        value = int(batch_size)
    except (TypeError, ValueError):
        value = DEFAULT_BATCH_SIZE
    return max(1, min(value, MAX_BATCH_SIZE))


def _cursor_params(after: Optional[dict]) -> dict[str, Any]:
    if not isinstance(after, dict):
        return {}
    updated_at = after.get("updated_at")
    row_id = after.get("id")
    if not updated_at or not row_id:
        return {}
    return {"p_after_updated_at": updated_at, "p_after_id": str(row_id)}


async def sweep_failed_automation_jobs(
    *,
    job_service: Any,
    batch_size: int = DEFAULT_BATCH_SIZE,
    after: Optional[dict] = None,
) -> dict[str, Any]:
    """Run one bounded sweep batch and return the RPC result.

    ``after`` is the ``next_cursor`` of a previous call. Supplying it makes the
    scan strictly forward-only so a prefix of protected rows cannot starve
    older archivable rows.
    """
    client = job_service._require_client()
    params: dict[str, Any] = {"p_batch_size": _bounded_batch_size(batch_size)}
    params.update(_cursor_params(after))

    response = await asyncio.to_thread(
        lambda: client.rpc("sweep_failed_automation_jobs", params).execute()
    )
    data = getattr(response, "data", None)
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict) or data.get("status") != "completed":
        raise RuntimeError("failed_job_sweep_rpc_returned_unexpected_result")
    logger.warning(
        "automation_job_sweep_batch_completed requeued=%d archived=%d protected=%d scanned=%d has_more=%s",
        int(data.get("requeued_count") or 0),
        int(data.get("archived_count") or 0),
        int(data.get("protected_count") or 0),
        int(data.get("scanned_count") or 0),
        bool(data.get("has_more")),
    )
    return data


async def drain_failed_automation_jobs(
    *,
    job_service: Any,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_batches: int = DEFAULT_MAX_BATCHES,
    max_rows: int = DEFAULT_MAX_ROWS,
    after: Optional[dict] = None,
) -> dict[str, Any]:
    """Drain the FAILED backlog through repeated bounded RPC calls.

    Every call is its own transaction with its own bounded row lock, so no single
    transaction grows with the backlog. The loop stops when:

    * the RPC reports no further FAILED rows (``has_more`` false), or
    * a batch scans nothing (lock contention, or nothing left past the cursor),
      which is the no-progress guard that prevents a busy loop, or
    * the batch/row caps are reached, so one startup drain stays bounded.

    Protected rows are skipped forward, never re-examined in the same drain.
    """
    totals = {
        "batches": 0,
        "scanned": 0,
        "requeued": 0,
        "archived": 0,
        "protected": 0,
    }
    reason_counts: dict[str, int] = {}
    cursor = after if isinstance(after, dict) and after.get("updated_at") else None
    max_batches = max(1, int(max_batches))
    max_rows = max(1, int(max_rows))
    has_more = True

    while has_more and totals["batches"] < max_batches and totals["scanned"] < max_rows:
        result = await sweep_failed_automation_jobs(
            job_service=job_service,
            batch_size=batch_size,
            after=cursor,
        )
        totals["batches"] += 1
        scanned = int(result.get("scanned_count") or 0)
        totals["scanned"] += scanned
        totals["requeued"] += int(result.get("requeued_count") or 0)
        totals["archived"] += int(result.get("archived_count") or 0)
        totals["protected"] += int(result.get("protected_count") or 0)

        batch_reasons = result.get("reason_counts")
        if isinstance(batch_reasons, dict):
            for reason, count in batch_reasons.items():
                try:
                    reason_counts[str(reason)] = reason_counts.get(str(reason), 0) + int(count)
                except (TypeError, ValueError):
                    continue

        has_more = bool(result.get("has_more"))
        next_cursor = result.get("next_cursor")
        if scanned <= 0:
            break
        if not isinstance(next_cursor, dict) or not next_cursor.get("updated_at"):
            break
        if cursor is not None and next_cursor == cursor:
            break
        cursor = next_cursor

    drained = not has_more
    logger.warning(
        "automation_job_sweep_drain_completed batches=%d scanned=%d requeued=%d archived=%d protected=%d drained=%s reasons=%s",
        totals["batches"],
        totals["scanned"],
        totals["requeued"],
        totals["archived"],
        totals["protected"],
        drained,
        reason_counts,
    )
    return {
        **totals,
        "reason_counts": reason_counts,
        "cursor": None if drained else cursor,
        "drained": drained,
    }


async def _run_recovery_rpc(*, job_service: Any, rpc_name: str, params: dict[str, Any]) -> dict[str, Any]:
    """Execute one service-role recovery RPC and validate its envelope."""
    client = job_service._require_client()
    response = await asyncio.to_thread(
        lambda: client.rpc(rpc_name, params).execute()
    )
    data = getattr(response, "data", None)
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict) or data.get("status") != "completed":
        raise RuntimeError(f"{rpc_name}_returned_unexpected_result")
    return data


async def mark_expired_active_automation_jobs_stale(
    *, job_service: Any, stale_minutes: int = 15, batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """Move only heartbeat-expired active workers to STALE; never delete/retry."""
    return await _run_recovery_rpc(
        job_service=job_service,
        rpc_name="mark_expired_active_automation_jobs_stale",
        params={
            "p_stale_minutes": max(15, min(int(stale_minutes), 1440)),
            "p_batch_size": _bounded_batch_size(batch_size),
        },
    )


async def drain_expired_unstarted_scheduled_jobs(
    *, job_service: Any, batch_size: int = DEFAULT_BATCH_SIZE,
    min_age_minutes: int = 360, max_batches: int = DEFAULT_MAX_BATCHES,
) -> dict[str, Any]:
    """Archive expired scheduled jobs only when durable evidence proves they never started."""
    totals = {"batches": 0, "scanned": 0, "archived": 0, "protected": 0}
    reasons: dict[str, int] = {}
    has_more = True
    while has_more and totals["batches"] < max(1, int(max_batches)):
        result = await _run_recovery_rpc(
            job_service=job_service,
            rpc_name="sweep_expired_unstarted_scheduled_jobs",
            params={
                "p_batch_size": _bounded_batch_size(batch_size),
                "p_min_age_minutes": max(60, min(int(min_age_minutes), 10080)),
            },
        )
        totals["batches"] += 1
        totals["scanned"] += int(result.get("scanned_count") or 0)
        totals["archived"] += int(result.get("archived_count") or 0)
        totals["protected"] += int(result.get("protected_count") or 0)
        batch_reasons = result.get("reason_counts")
        if isinstance(batch_reasons, dict):
            for reason, count in batch_reasons.items():
                try:
                    reasons[str(reason)] = reasons.get(str(reason), 0) + int(count)
                except (TypeError, ValueError):
                    continue
        has_more = bool(result.get("has_more"))
        if int(result.get("scanned_count") or 0) <= 0:
            break
    return {**totals, "reason_counts": reasons, "drained": not has_more}


async def drain_unrestorable_held_publish_jobs(
    *, job_service: Any, batch_size: int = DEFAULT_BATCH_SIZE, max_batches: int = DEFAULT_MAX_BATCHES,
) -> dict[str, Any]:
    """Archive stale publish checkpoints only when durable evidence proves no dispatch occurred."""
    totals = {"batches": 0, "scanned": 0, "archived": 0, "protected": 0}
    reasons: dict[str, int] = {}
    has_more = True
    while has_more and totals["batches"] < max(1, int(max_batches)):
        result = await _run_recovery_rpc(
            job_service=job_service,
            rpc_name="sweep_unrestorable_held_publish_jobs",
            params={"p_batch_size": _bounded_batch_size(batch_size)},
        )
        totals["batches"] += 1
        totals["scanned"] += int(result.get("scanned_count") or 0)
        totals["archived"] += int(result.get("archived_count") or 0)
        totals["protected"] += int(result.get("protected_count") or 0)
        batch_reasons = result.get("reason_counts")
        if isinstance(batch_reasons, dict):
            for reason, count in batch_reasons.items():
                try:
                    reasons[str(reason)] = reasons.get(str(reason), 0) + int(count)
                except (TypeError, ValueError):
                    continue
        has_more = bool(result.get("has_more"))
        if int(result.get("scanned_count") or 0) <= 0:
            break
    return {**totals, "reason_counts": reasons, "drained": not has_more}


async def drain_abandoned_pre_side_effect_stale_jobs(
    *, job_service: Any, batch_size: int = DEFAULT_BATCH_SIZE, max_batches: int = DEFAULT_MAX_BATCHES,
    after: Optional[dict] = None,
) -> dict[str, Any]:
    """Archive STALE scheduled jobs that died before any external action.

    The transactional RPC is the only authority: it requires an in-progress,
    running checkpoint at a non-publish step, an empty external-action map, a
    restorable completed prefix, and queryable-empty publish/action/ledger
    surfaces. This drain never requeues or executes work; it only records the
    terminal archive disposition and invalidates the checkpoint.

    ``after`` is the ``next_cursor`` of a previous call. Supplying it makes the
    scan strictly forward-only so a prefix of protected rows cannot starve
    older archivable rows.
    """
    totals = {"batches": 0, "scanned": 0, "archived": 0, "protected": 0}
    reasons: dict[str, int] = {}
    cursor = after if isinstance(after, dict) and after.get("updated_at") else None
    has_more = True
    while has_more and totals["batches"] < max(1, int(max_batches)):
        params: dict[str, Any] = {"p_batch_size": _bounded_batch_size(batch_size)}
        params.update(_cursor_params(cursor))
        result = await _run_recovery_rpc(
            job_service=job_service,
            rpc_name="sweep_abandoned_pre_side_effect_stale_jobs",
            params=params,
        )
        totals["batches"] += 1
        scanned = int(result.get("scanned_count") or 0)
        totals["scanned"] += scanned
        totals["archived"] += int(result.get("archived_count") or 0)
        totals["protected"] += int(result.get("protected_count") or 0)
        batch_reasons = result.get("reason_counts")
        if isinstance(batch_reasons, dict):
            for reason, count in batch_reasons.items():
                try:
                    reasons[str(reason)] = reasons.get(str(reason), 0) + int(count)
                except (TypeError, ValueError):
                    continue
        has_more = bool(result.get("has_more"))
        next_cursor = result.get("next_cursor")
        if scanned <= 0:
            break
        if not isinstance(next_cursor, dict) or not next_cursor.get("updated_at"):
            break
        if cursor is not None and next_cursor == cursor:
            break
        cursor = next_cursor
    drained = not has_more
    return {
        **totals,
        "reason_counts": reasons,
        "cursor": None if drained else cursor,
        "drained": drained,
    }
