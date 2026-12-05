#!/usr/bin/env python3
"""Collect read-only Phase 0 Director reconciliation evidence.

Required environment:
  SUPABASE_URL
  SUPABASE_SERVICE_ROLE_KEY

Optional environment:
  KDO_PHASE0_WORKSPACE_ID  Assess collaboration runs for exactly this workspace.
  KDO_PHASE0_RUN_LIMIT     Recent collaboration runs to read (1-100, default 25).
  KDO_PHASE0_WAVE_LIMIT    Stale worker waves to report (1-500, default 100).

The probe only reads. It never finalizes a collaboration run, reconciles a
worker wave, dispatches a provider, or prints the supplied credential.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.director.legacy_collaboration_reconciliation import (
    load_legacy_collaboration_run_assessment,
)

STALE_WAVE_STATUSES = ("admitted", "running", "needs_reconciliation")


def _bounded(value: int, *, low: int, high: int) -> int:
    return max(low, min(int(value), high))


def _count_by_status(rows: list[dict[str, Any]]) -> dict[str, int]:
    return dict(Counter(str(row.get("status") or "unknown") for row in rows))


def _read_rows(query: Any) -> list[dict[str, Any]]:
    result = query.execute()
    return [dict(row) for row in (getattr(result, "data", None) or [])]


async def _read_rows_async(query: Any) -> list[dict[str, Any]]:
    return await asyncio.to_thread(_read_rows, query)


async def _read_rows_checked(query: Any) -> tuple[list[dict[str, Any]] | None, str | None]:
    try:
        return await _read_rows_async(query), None
    except Exception as exc:
        return None, type(exc).__name__


async def _db_call(operation: Callable[[], Any]) -> Any:
    return await asyncio.to_thread(operation)


async def _read_collaboration(
    db: Any, *, workspace_id: str, run_limit: int
) -> dict[str, Any]:
    runs_query = (
        db.table("director_collaboration_runs")
        .select("id,workspace_id,status,requested_engines,started_at,completed_at")
        .order("created_at", desc=True)
        .limit(run_limit)
    )
    if workspace_id:
        runs_query = runs_query.eq("workspace_id", workspace_id)
    runs, runs_error = await _read_rows_checked(runs_query)
    if runs is None:
        return {
            "recent_run_count": None,
            "recent_status_counts": {},
            "attempt_receipt_rows_read": None,
            "assessed_workspace": workspace_id or None,
            "assessments": [],
            "collaboration_runs_available": False,
            "error": runs_error,
        }
    receipts, receipts_error = await _read_rows_checked(
        db.table("director_collaboration_attempt_receipts")
        .select("attempt_id,workspace_id,run_id,state")
        .limit(5000)
    )
    result: dict[str, Any] = {
        "recent_run_count": len(runs),
        "recent_status_counts": _count_by_status(runs),
        "attempt_receipt_rows_read": len(receipts) if receipts is not None else None,
        "collaboration_runs_available": True,
        "attempt_receipts_available": receipts is not None,
        "assessed_workspace": workspace_id or None,
        "assessments": [],
    }
    if receipts_error:
        result["attempt_receipts_error"] = receipts_error
    if not workspace_id:
        result["assessment_skipped"] = "KDO_PHASE0_WORKSPACE_ID is not set"
        return result

    for run in runs:
        try:
            assessment = await load_legacy_collaboration_run_assessment(
                db,
                workspace_id=workspace_id,
                run_id=str(run.get("id") or ""),
                db_call=_db_call,
            )
        except Exception as exc:
            result["assessments"].append({
                "run_id": run.get("id"),
                "status": run.get("status"),
                "error": type(exc).__name__,
                "read_only": True,
            })
            continue
        result["assessments"].append({
            "run_id": assessment.get("run_id"),
            "status": run.get("status"),
            "classification": assessment.get("classification"),
            "recovery_action": assessment.get("recovery_action"),
            "reason_code": assessment.get("reason_code"),
            "safe_to_replay": assessment.get("safe_to_replay"),
            "read_only": assessment.get("read_only"),
            "authority": assessment.get("authority"),
        })
    return result


async def _read_stale_waves(db: Any, *, wave_limit: int) -> dict[str, Any]:
    waves, waves_error = await _read_rows_checked(
        db.table("director_worker_waves")
        .select("wave_id,mission_id,workspace_id,status,lease_expires_at,updated_at")
        .in_("status", list(STALE_WAVE_STATUSES))
        .lte("lease_expires_at", datetime.now(timezone.utc).isoformat())
        .order("lease_expires_at")
        .limit(wave_limit)
    )
    if waves is None:
        return {
            "stale_wave_count": None,
            "stale_status_counts": {},
            "stale_waves_available": False,
            "error": waves_error,
            "waves": [],
            "reconciliation_invoked": False,
        }
    return {
        "stale_wave_count": len(waves),
        "stale_status_counts": _count_by_status(waves),
        "stale_waves_available": True,
        "waves": [
            {
                "wave_id": row.get("wave_id"),
                "mission_id": row.get("mission_id"),
                "workspace_id": row.get("workspace_id"),
                "status": row.get("status"),
                "lease_expires_at": row.get("lease_expires_at"),
                "updated_at": row.get("updated_at"),
            }
            for row in waves
        ],
        "reconciliation_invoked": False,
    }


async def collect_evidence(
    db: Any,
    *,
    workspace_id: str = "",
    run_limit: int = 25,
    wave_limit: int = 100,
) -> dict[str, Any]:
    bounded_runs = _bounded(run_limit, low=1, high=100)
    bounded_waves = _bounded(wave_limit, low=1, high=500)
    collaboration = await _read_collaboration(
        db, workspace_id=workspace_id.strip(), run_limit=bounded_runs
    )
    worker_waves = await _read_stale_waves(db, wave_limit=bounded_waves)
    return {
        "probe": "director_phase0_evidence",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "read_only": True,
        "provider_replay_invoked": False,
        "execution_authority_changed": False,
        "collaboration": collaboration,
        "worker_waves": worker_waves,
        "limitations": [
            "Read-only evidence does not prove a live reconciliation request succeeded.",
            "A stale wave is reported, not reconciled; reconciliation remains an explicit operator action.",
            "Attempt receipt rows are counted globally, not per workspace.",
        ],
    }


def _build_client() -> Any:
    from supabase import create_client

    url = (os.getenv("SUPABASE_URL") or "").strip()
    key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not url or not key:
        raise SystemExit("BLOCKED: set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY")
    return create_client(url, key)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workspace-id",
        default=os.getenv("KDO_PHASE0_WORKSPACE_ID", ""),
        help="Assess collaboration runs for exactly this workspace.",
    )
    parser.add_argument(
        "--run-limit",
        type=int,
        default=int(os.getenv("KDO_PHASE0_RUN_LIMIT", "25")),
    )
    parser.add_argument(
        "--wave-limit",
        type=int,
        default=int(os.getenv("KDO_PHASE0_WAVE_LIMIT", "100")),
    )
    args = parser.parse_args(argv)
    report = asyncio.run(collect_evidence(
        _build_client(),
        workspace_id=args.workspace_id,
        run_limit=args.run_limit,
        wave_limit=args.wave_limit,
    ))
    print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
