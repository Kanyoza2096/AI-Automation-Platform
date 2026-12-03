"""Idempotent finalization of fully persisted legacy Director collaboration runs.

This module never dispatches or replays provider work. It only seals a running
workspace-scoped row when the recovery assessor proves that every attempt
result, structured stage, and final synthesis is already durably persisted.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from uuid import uuid4

from services.director.legacy_collaboration_recovery import assess_legacy_collaboration_run


class LegacyCollaborationReconciliationConflict(RuntimeError):
    """The run changed concurrently or no longer matches the safe-finalize gate."""


_RUN_COLUMNS = (
    "id,workspace_id,requested_engines,status,consultations,synthesis,"
    "synthesis_provider,synthesis_model,evidence_summary,started_at,completed_at"
)
_RECEIPT_COLUMNS = (
    "attempt_id,workspace_id,run_id,state,result_payload,"
    "result_fingerprint,provider_request_id"
)


def _run_query(db: Any, *, workspace_id: str, run_id: str):
    return (
        db.table("director_collaboration_runs")
        .select(_RUN_COLUMNS)
        .eq("id", run_id)
        .eq("workspace_id", workspace_id)
        .limit(1)
    )


def _receipts_query(db: Any, *, workspace_id: str, run_id: str):
    return (
        db.table("director_collaboration_attempt_receipts")
        .select(_RECEIPT_COLUMNS)
        .eq("run_id", run_id)
        .eq("workspace_id", workspace_id)
        .order("started_at")
    )


async def _read_run(
    db: Any,
    *,
    workspace_id: str,
    run_id: str,
    db_call: Callable[[Callable[[], Any]], Awaitable[Any]],
) -> dict[str, Any] | None:
    result = await db_call(lambda: _run_query(
        db, workspace_id=workspace_id, run_id=run_id
    ).execute())
    rows = list(getattr(result, "data", None) or [])
    return rows[0] if rows else None


async def _read_attempt_receipts(
    db: Any,
    *,
    workspace_id: str,
    run_id: str,
    db_call: Callable[[Callable[[], Any]], Awaitable[Any]],
) -> list[dict[str, Any]]:
    result = await db_call(lambda: _receipts_query(
        db, workspace_id=workspace_id, run_id=run_id
    ).execute())
    return list(getattr(result, "data", None) or [])


async def load_legacy_collaboration_run_assessment(
    db: Any,
    *,
    workspace_id: str,
    run_id: str,
    db_call: Callable[[Callable[[], Any]], Awaitable[Any]],
) -> dict[str, Any]:
    """Assess one workspace-scoped run with its durable attempt receipts."""
    if not str(workspace_id or "").strip() or not str(run_id or "").strip():
        raise ValueError("collaboration_run_scope_required")

    run = await _read_run(
        db, workspace_id=workspace_id, run_id=run_id, db_call=db_call,
    )
    if run is None:
        raise LookupError("Director collaboration run not found in this workspace")
    attempt_receipts = await _read_attempt_receipts(
        db, workspace_id=workspace_id, run_id=run_id, db_call=db_call,
    )
    return assess_legacy_collaboration_run(
        run, workspace_id=workspace_id, attempt_receipts=attempt_receipts
    )


async def reconcile_legacy_collaboration_run(
    db: Any,
    *,
    workspace_id: str,
    run_id: str,
    db_call: Callable[[Callable[[], Any]], Awaitable[Any]],
) -> dict[str, Any]:
    """Finalize an already-persisted result once; never retry provider dispatch.

    Reads and writes are both bound to the authenticated workspace and run ID.
    The conditional status update plus terminal-row immutability makes repeated
    requests idempotent. A concurrent winner is re-read and returned as such.
    """
    run = await _read_run(
        db, workspace_id=workspace_id, run_id=run_id, db_call=db_call,
    )
    if run is None:
        raise LookupError("Director collaboration run not found in this workspace")
    attempt_receipts = await _read_attempt_receipts(
        db, workspace_id=workspace_id, run_id=run_id, db_call=db_call,
    )
    assessment = assess_legacy_collaboration_run(
        run, workspace_id=workspace_id, attempt_receipts=attempt_receipts
    )
    if assessment.get("classification") in {"terminal_completed", "terminal_partial"}:
        return {
            "run_id": run_id,
            "status": run.get("status"),
            "reconciled": False,
            "idempotent": True,
            "recovery_assessment": assessment,
        }

    if assessment.get("recovery_action") != "finalize_persisted_result":
        return {
            "run_id": run_id,
            "status": run.get("status"),
            "reconciled": False,
            "idempotent": False,
            "recovery_assessment": assessment,
        }

    summary = run.get("evidence_summary")
    summary = summary if isinstance(summary, dict) else {}
    final_synthesis = summary.get("final_synthesis")
    if not isinstance(final_synthesis, dict):
        raise LegacyCollaborationReconciliationConflict(
            "recovery assessment lost its persisted final synthesis"
        )

    terminal_status = assessment.get("terminal_status")
    if terminal_status not in {"completed", "partial"}:
        raise LegacyCollaborationReconciliationConflict(
            "recovery assessment did not provide an allowed terminal status"
        )

    now = datetime.now(timezone.utc).isoformat()
    progress_events = summary.get("progress_events")
    progress_events = list(progress_events) if isinstance(progress_events, list) else []
    last_sequence = (
        progress_events[-1].get("sequence", 0)
        if progress_events and isinstance(progress_events[-1], dict)
        else len(progress_events)
    )
    try:
        next_sequence = int(last_sequence) + 1
    except (TypeError, ValueError):
        next_sequence = len(progress_events) + 1
    progress_events.append({
        "event_id": str(uuid4()),
        "sequence": next_sequence,
        "phase": f"reconciled_{terminal_status}",
        "occurred_at": now,
        "engines": [],
    })
    interruption = summary.get("interruption")
    if isinstance(interruption, dict):
        interruption = {
            **interruption,
            "classification": "reconciled_from_persisted_results",
            "reconciled_at": now,
            "provider_replay": False,
        }
    reconciled_summary = {
        **summary,
        **({"interruption": interruption} if isinstance(interruption, dict) else {}),
        "phase": terminal_status,
        "updated_at": now,
        "reconciled_at": now,
        "progress_events": progress_events[-250:],
        "reconciliation": {
            "action": "finalize_persisted_result",
            "source": "durable_provider_attempt_receipts_and_synthesis_records",
            "provider_replay": False,
            "execution_authority": "none",
        },
    }
    payload = {
        "status": terminal_status,
        "completed_at": now,
        "synthesis": str(final_synthesis["text"])[:12000],
        "synthesis_provider": str(final_synthesis["provider"])[:120],
        "synthesis_model": str(final_synthesis["model"])[:160],
        "evidence_summary": reconciled_summary,
    }

    def _update():
        return (
            db.table("director_collaboration_runs")
            .update(payload)
            .eq("id", run_id)
            .eq("workspace_id", workspace_id)
            .eq("status", "running")
            .select("id,status,completed_at")
            .execute()
        )

    updated = await db_call(_update)
    updated_rows = list(getattr(updated, "data", None) or [])
    if updated_rows:
        return {
            "run_id": run_id,
            "status": terminal_status,
            "reconciled": True,
            "idempotent": False,
            "completed_at": updated_rows[0].get("completed_at") or now,
            "recovery_assessment": assessment,
        }

    # A concurrent request may have finalized the same row. Re-read under the
    # same workspace predicate and accept only an authoritative terminal row.
    current = await _read_run(
        db, workspace_id=workspace_id, run_id=run_id, db_call=db_call,
    )
    if current is not None:
        current_attempt_receipts = await _read_attempt_receipts(
            db, workspace_id=workspace_id, run_id=run_id, db_call=db_call,
        )
        current_assessment = assess_legacy_collaboration_run(
            current, workspace_id=workspace_id,
            attempt_receipts=current_attempt_receipts,
        )
        if current_assessment.get("classification") in {
            "terminal_completed", "terminal_partial"
        }:
            return {
                "run_id": run_id,
                "status": current.get("status"),
                "reconciled": False,
                "idempotent": True,
                "recovery_assessment": current_assessment,
            }

    raise LegacyCollaborationReconciliationConflict(
        "collaboration run changed before safe finalization; re-assess before retrying"
    )
