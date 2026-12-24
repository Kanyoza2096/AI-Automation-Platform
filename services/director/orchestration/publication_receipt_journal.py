"""Journal-layer guard against publication-receipt status regression.

The durable publish outbox is the authority for a publication outcome. Once a
terminal observation (``published``/``failed``/``dead``) is recorded on a
mission journal, a later, staler record must never erase it: a ``queued``
admission arriving after ``published`` would hide a real publication and make
the mission under-report a completed side effect.

``plan_terminal_publication_receipts`` enforces this ordering for the
reconciliation planner. This module enforces the same ordering at the journal
boundary, so *every* caller of the publication-receipt event - including a
retried handoff that recomputes a deterministic outbox id after the durable row
was archived - cannot regress a terminal record.

The guard is deliberately fail-closed: a contradictory transition raises
instead of silently overwriting, so an operator can reconcile it. It never
grants authority; it only refuses to lose evidence.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

# Statuses that record a settled external outcome and must never change.
IMMUTABLE_TERMINAL_STATUSES = frozenset({"published", "dead"})
# A recorded ``failed`` may only escalate to ``dead``; it may not become a
# success or regress to a non-terminal admission.
FINAL_TERMINAL_STATUSES = frozenset({"published", "failed", "dead"})


class PublicationReceiptTransitionError(ValueError):
    """A recorded publication receipt would regress a terminal observation."""


def latest_status_for_outbox(records: Any, outbox_id: str) -> str | None:
    """Return the most recently recorded status for one outbox id, if any."""
    target = str(outbox_id or "").strip()
    if not target:
        return None
    latest: str | None = None
    for item in records or ():
        if not isinstance(item, Mapping):
            continue
        if str(item.get("outbox_id") or "").strip() != target:
            continue
        # State keeps one record per outbox id; the last one is authoritative.
        latest = str(item.get("status") or "").strip().lower() or None
    return latest


def guard_publication_receipt_transition(
    existing: Any, incoming: Mapping[str, Any]
) -> None:
    """Reject an incoming receipt that would regress a terminal observation.

    Mirrors the reconciliation planner's conflict rules at the journal layer:

    * a recorded ``published``/``dead`` is immutable;
    * a recorded ``failed`` may only escalate to ``dead``;
    * a recorded non-final status (``queued``/``held``/``uncertain``) may
      progress to any status.

    Raises ``PublicationReceiptTransitionError`` for a contradictory
    transition and returns ``None`` otherwise (including a same-status repeat,
    which the durable journal already deduplicates).
    """
    outbox_id = str((incoming or {}).get("outbox_id") or "").strip()
    incoming_status = str((incoming or {}).get("status") or "").strip().lower()
    if not outbox_id or not incoming_status:
        return
    prior = latest_status_for_outbox(existing, outbox_id)
    if prior is None or prior == incoming_status:
        return
    if prior in IMMUTABLE_TERMINAL_STATUSES:
        raise PublicationReceiptTransitionError(
            f"publication_receipt_terminal_regression:{prior}->{incoming_status}"
        )
    if prior == "failed" and incoming_status != "dead":
        raise PublicationReceiptTransitionError(
            f"publication_receipt_terminal_regression:{prior}->{incoming_status}"
        )


__all__ = [
    "FINAL_TERMINAL_STATUSES",
    "IMMUTABLE_TERMINAL_STATUSES",
    "PublicationReceiptTransitionError",
    "guard_publication_receipt_transition",
    "latest_status_for_outbox",
]
