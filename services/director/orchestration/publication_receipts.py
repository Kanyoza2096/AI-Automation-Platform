"""Attributable, non-authoritative publication receipts for a Director mission.

An advisory Director mission can be finalized (``partial``/``review``) and then
hand one governed publish to the durable publish outbox. The outbox is the
authority for the external side effect; a model or advisory wave is not.

Without a receipt the mission journal only shows planned/approval-required
tasks, so a successful publication is invisible on the mission itself. This
module records the outbox admission and outcome as a bounded mission event
without approving a task, granting execution authority, or claiming that
verification happened.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

PUBLICATION_RECEIPT_EVENT = "mission.publication.recorded"
PUBLICATION_RECEIPT_SCHEMA = "kdo.director.publication-receipt.v1"
PUBLICATION_SUMMARY_SCHEMA = "kdo.director.publication-summary.v1"
PUBLICATION_RECONCILIATION_SCHEMA = "kdo.director.publication-reconciliation.v1"

# A queued receipt records outbox admission. The terminal statuses are the
# outbox's own words; none of them is a verification result.
RECEIPT_STATUSES = frozenset({"queued", "published", "uncertain", "failed", "held", "dead"})
TERMINAL_RECEIPT_STATUSES = frozenset({"published", "uncertain", "failed", "dead"})
# ``uncertain`` is a terminal *observation* that the outbox can still resolve
# (an operator confirms a post id or re-queues). ``published`` and ``dead`` are
# immutable; ``failed`` may only escalate to ``dead``.
FINAL_TERMINAL_RECEIPT_STATUSES = frozenset({"published", "failed", "dead"})
IMMUTABLE_TERMINAL_RECEIPT_STATUSES = frozenset({"published", "dead"})
TRIGGER_SOURCES = frozenset({"manual", "scheduled"})
MAX_RECEIPTS = 20

# Outcomes a reconciliation planner can return per outbox. Anything in
# ``BLOCKED_RECONCILIATION_OUTCOMES`` fails closed: no receipt is appended and
# the caller must surface it.
BLOCKED_RECONCILIATION_OUTCOMES = frozenset({
    "outbox_missing",
    "outbox_status_missing",
    "outbox_timestamp_missing",
    "outbox_not_linked",
    "linkage_mismatch",
    "conflicting_terminal_state",
    "receipt_build_failed",
})

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9_.:\-]{1,160}$")

_ALLOWED_KEYS = frozenset({
    "schema_version", "outbox_id", "mission_id", "workspace_id",
    "workspace_plan_id", "plan_fingerprint", "trigger_source", "platform",
    "draft_task_id", "knowledge_task_id", "automation_job_id",
    "correlation_id", "status", "platform_post_reference_present",
    "provider_outcome_uncertain", "error_code", "observed_at", "authority",
    "advisory_only", "execution_authority_granted", "publish_authority_changed",
    "verification_status",
})


class PublicationReceiptError(ValueError):
    pass


def _text(value: Any, name: str, *, limit: int = 160) -> str:
    text = str(value or "").strip()
    if not text or len(text) > limit:
        raise PublicationReceiptError(f"publication_receipt_{name}_invalid")
    return text


def _optional_text(value: Any, name: str, *, limit: int = 160) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) > limit:
        raise PublicationReceiptError(f"publication_receipt_{name}_invalid")
    return text


def _safe_id(value: Any, name: str) -> str:
    text = _text(value, name)
    if not _SAFE_ID.fullmatch(text):
        raise PublicationReceiptError(f"publication_receipt_{name}_invalid")
    return text


def _observed_at(value: Any) -> str:
    text = _text(value, "observed_at", limit=64)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PublicationReceiptError("publication_receipt_observed_at_invalid") from exc
    if parsed.tzinfo is None:
        raise PublicationReceiptError("publication_receipt_observed_at_requires_timezone")
    return text


def build_publication_receipt(
    *,
    outbox_id: Any,
    mission_id: Any,
    workspace_id: Any,
    workspace_plan_id: Any,
    plan_fingerprint: Any,
    trigger_source: Any,
    platform: Any,
    draft_task_id: Any,
    knowledge_task_id: Any,
    status: Any,
    observed_at: Any = None,
    automation_job_id: Any = None,
    correlation_id: Any = None,
    platform_post_reference_present: bool = False,
    provider_outcome_uncertain: bool = False,
    error_code: Any = None,
) -> dict[str, Any]:
    """Build one bounded receipt from durable outbox identity and state."""
    status_value = str(status or "").strip().lower()
    if status_value not in RECEIPT_STATUSES:
        raise PublicationReceiptError("publication_receipt_status_invalid")
    trigger = str(trigger_source or "").strip().lower()
    if trigger not in TRIGGER_SOURCES:
        raise PublicationReceiptError("publication_receipt_trigger_source_invalid")
    fingerprint = str(plan_fingerprint or "").strip().lower()
    if not _HEX64.fullmatch(fingerprint):
        raise PublicationReceiptError("publication_receipt_plan_fingerprint_invalid")
    observed = _observed_at(observed_at) if observed_at else datetime.now(timezone.utc).isoformat()
    return {
        "schema_version": PUBLICATION_RECEIPT_SCHEMA,
        "outbox_id": _safe_id(outbox_id, "outbox_id"),
        "mission_id": _safe_id(mission_id, "mission_id"),
        "workspace_id": _safe_id(workspace_id, "workspace_id"),
        "workspace_plan_id": _safe_id(workspace_plan_id, "workspace_plan_id"),
        "plan_fingerprint": fingerprint,
        "trigger_source": trigger,
        "platform": _safe_id(platform, "platform"),
        "draft_task_id": _safe_id(draft_task_id, "draft_task_id"),
        "knowledge_task_id": _safe_id(knowledge_task_id, "knowledge_task_id"),
        "automation_job_id": _optional_text(automation_job_id, "automation_job_id"),
        "correlation_id": _optional_text(correlation_id, "correlation_id"),
        "status": status_value,
        "platform_post_reference_present": bool(platform_post_reference_present),
        "provider_outcome_uncertain": status_value == "uncertain" or bool(provider_outcome_uncertain),
        "error_code": _optional_text(error_code, "error_code", limit=80),
        "observed_at": observed,
        "authority": "none",
        "advisory_only": True,
        "execution_authority_granted": False,
        "publish_authority_changed": False,
        "verification_status": "not_verified",
    }


def validate_publication_receipt(
    receipt: Any,
    *,
    mission_id: str,
    workspace_id: str | None,
) -> dict[str, Any]:
    """Validate a receipt before it may enter the mission journal.

    The payload must be exactly the receipt contract: an unknown key is
    rejected so a caller cannot smuggle task or authority state through a
    publication event.
    """
    if not isinstance(receipt, Mapping):
        raise PublicationReceiptError("publication_receipt_payload_invalid")
    keys = set(receipt)
    if keys != _ALLOWED_KEYS:
        raise PublicationReceiptError("publication_receipt_keys_invalid")
    if receipt.get("schema_version") != PUBLICATION_RECEIPT_SCHEMA:
        raise PublicationReceiptError("publication_receipt_schema_invalid")
    if str(receipt.get("mission_id") or "").strip() != mission_id:
        raise PublicationReceiptError("publication_receipt_mission_mismatch")
    if workspace_id is None or str(receipt.get("workspace_id") or "").strip() != workspace_id:
        raise PublicationReceiptError("publication_receipt_workspace_mismatch")
    if receipt.get("authority") != "none":
        raise PublicationReceiptError("publication_receipt_authority_invalid")
    if receipt.get("advisory_only") is not True:
        raise PublicationReceiptError("publication_receipt_advisory_flag_invalid")
    if receipt.get("execution_authority_granted") is not False:
        raise PublicationReceiptError("publication_receipt_execution_authority_invalid")
    if receipt.get("publish_authority_changed") is not False:
        raise PublicationReceiptError("publication_receipt_publish_authority_invalid")
    if receipt.get("verification_status") != "not_verified":
        raise PublicationReceiptError("publication_receipt_verification_status_invalid")
    # Rebuild from the same contract so every value is re-validated and
    # normalized; this also rejects a receipt whose identity fields are not
    # the safe bounded form.
    return build_publication_receipt(
        outbox_id=receipt.get("outbox_id"),
        mission_id=receipt.get("mission_id"),
        workspace_id=receipt.get("workspace_id"),
        workspace_plan_id=receipt.get("workspace_plan_id"),
        plan_fingerprint=receipt.get("plan_fingerprint"),
        trigger_source=receipt.get("trigger_source"),
        platform=receipt.get("platform"),
        draft_task_id=receipt.get("draft_task_id"),
        knowledge_task_id=receipt.get("knowledge_task_id"),
        status=receipt.get("status"),
        observed_at=receipt.get("observed_at"),
        automation_job_id=receipt.get("automation_job_id"),
        correlation_id=receipt.get("correlation_id"),
        platform_post_reference_present=receipt.get("platform_post_reference_present"),
        provider_outcome_uncertain=receipt.get("provider_outcome_uncertain"),
        error_code=receipt.get("error_code"),
    )


def receipt_idempotency_key(outbox_id: str, status: str) -> str:
    """One durable event per outbox identity and receipt status."""
    return f"publication:{outbox_id}:{status}"[:160]


def merge_publication_receipts(
    existing: Any,
    receipt: Mapping[str, Any],
    *,
    limit: int = MAX_RECEIPTS,
) -> list[dict[str, Any]]:
    """Keep one bounded record per outbox id, newest status last."""
    records = [
        dict(item) for item in (existing or [])
        if isinstance(item, Mapping) and item.get("outbox_id")
    ]
    outbox_id = receipt.get("outbox_id")
    records = [item for item in records if item.get("outbox_id") != outbox_id]
    records.append(dict(receipt))
    return records[-max(1, int(limit)):]


def normalize_outbox_status(value: Any) -> str | None:
    """Map a durable outbox status into the bounded receipt vocabulary.

    ``pending``/``processing`` mean the outbox is still working, which the
    journal represents as ``queued``. Every other non-empty status is returned
    verbatim so an unknown status is never silently coerced into success.
    """
    status = str(value or "").strip().lower()
    if not status:
        return None
    if status in {"pending", "processing"}:
        return "queued"
    return status


def _live_status(value: Any) -> str | None:
    if not isinstance(value, Mapping):
        return None
    return normalize_outbox_status(value.get("status"))


def summarize_publication_receipts(
    receipts: Any,
    *,
    outbox_states: Mapping[str, Mapping[str, Any]] | None = None,
    task_statuses: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Project recorded receipts against the live durable outbox.

    ``outbox_states`` is optional and is keyed by outbox id. When present the
    live outbox status wins over the recorded admission status, because the
    outbox is the authority for the external side effect.
    """
    records = [
        dict(item) for item in (receipts or [])
        if isinstance(item, Mapping) and item.get("outbox_id")
    ][-MAX_RECEIPTS:]
    statuses = {
        str(key): str(value) for key, value in dict(task_statuses or {}).items()
    }
    executed = bool(statuses) and all(
        value in {"completed", "verified"} for value in statuses.values()
    )
    verified = bool(statuses) and all(value == "verified" for value in statuses.values())

    latest = records[-1] if records else None
    live_record: Mapping[str, Any] | None = None
    classification = "not_started"
    inconsistent = False
    outbox_found = False
    if latest is not None:
        recorded = str(latest.get("status") or "").strip().lower()
        live_record = (outbox_states or {}).get(str(latest.get("outbox_id")))
        lookup_error = bool(
            isinstance(live_record, Mapping) and live_record.get("lookup_error") is True
        )
        live = _live_status(live_record)
        outbox_found = live is not None
        if lookup_error:
            # Do not misreport an unavailable read as a missing durable row.
            classification = "outbox_lookup_unavailable"
        elif live is not None:
            classification = live
            if recorded in TERMINAL_RECEIPT_STATUSES and live in TERMINAL_RECEIPT_STATUSES and recorded != live:
                classification = "inconsistent"
                inconsistent = True
        elif outbox_states is not None:
            # The caller completed the live lookup and this outbox id was not
            # present in its result. This applies to queued receipts too: a
            # recorded admission is not evidence that the durable row still
            # exists. Keep lookup failures separate via lookup_error above.
            classification = "receipt_recorded_outbox_missing"
        else:
            # No live lookup was supplied; preserve the recorded state rather
            # than claiming either presence or absence of the outbox row.
            classification = recorded

    post_reference = bool(
        (live_record or {}).get("platform_post_reference_present")
        if live_record is not None
        else (latest or {}).get("platform_post_reference_present")
    )
    if classification == "published" and not post_reference:
        classification = "published_without_reference"

    return {
        "schema_version": PUBLICATION_SUMMARY_SCHEMA,
        "receipt_count": len(records),
        "latest": latest,
        "classification": classification,
        "inconsistent": inconsistent,
        "outbox_record_found": outbox_found,
        "platform_post_reference_present": post_reference,
        "provider_outcome_uncertain": classification in {
            "uncertain", "published_without_reference", "outbox_lookup_unavailable"
        } or bool(latest and latest.get("provider_outcome_uncertain")),
        "canonical_tasks_executed": executed,
        "canonical_tasks_verified": verified,
        "canonical_task_states": statuses,
        "receipts": records,
        "authority": "none",
        "advisory_only": True,
        "execution_authority_granted": False,
        "publish_authority_changed": False,
        "verification_status": "not_verified",
    }


def build_terminal_publication_receipt(
    recorded: Mapping[str, Any],
    *,
    status: Any,
    observed_at: Any,
    platform_post_reference_present: bool = False,
    error_code: Any = None,
) -> dict[str, Any]:
    """Build a terminal receipt from an already-linked admission receipt.

    Identity (mission, workspace, plan, tasks, trigger) is copied from the
    recorded admission receipt, so a terminal transition can never relabel an
    outbox as belonging to another mission. ``observed_at`` must be a stable
    outbox timestamp so a redelivered reconciliation rebuilds the identical
    receipt (same idempotency key and fingerprint).
    """
    status_value = str(status or "").strip().lower()
    if status_value not in TERMINAL_RECEIPT_STATUSES:
        raise PublicationReceiptError("publication_receipt_status_invalid")
    return build_publication_receipt(
        outbox_id=recorded.get("outbox_id"),
        mission_id=recorded.get("mission_id"),
        workspace_id=recorded.get("workspace_id"),
        workspace_plan_id=recorded.get("workspace_plan_id"),
        plan_fingerprint=recorded.get("plan_fingerprint"),
        trigger_source=recorded.get("trigger_source"),
        platform=recorded.get("platform"),
        draft_task_id=recorded.get("draft_task_id"),
        knowledge_task_id=recorded.get("knowledge_task_id"),
        status=status_value,
        observed_at=observed_at,
        automation_job_id=recorded.get("automation_job_id"),
        correlation_id=recorded.get("correlation_id"),
        platform_post_reference_present=platform_post_reference_present,
        provider_outcome_uncertain=status_value == "uncertain",
        error_code=error_code,
    )


def _terminal_observed_at(record: Mapping[str, Any]) -> str | None:
    """Pick a stable, timezone-aware terminal timestamp from the outbox row."""
    for key in ("published_at", "updated_at", "observed_at"):
        value = record.get(key)
        if value is None:
            continue
        if isinstance(value, datetime):
            parsed = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
            return parsed.isoformat()
        text = str(value).strip()
        if text:
            return text
    return None


def _terminal_error_code(record: Mapping[str, Any], status: str) -> str | None:
    explicit = str(record.get("error_code") or "").strip()
    if explicit:
        return explicit[:80]
    if status == "published":
        return None
    return f"outbox_{status}"[:80]


def _outbox_linkage_error(
    record: Mapping[str, Any],
    recorded: Mapping[str, Any],
    *,
    mission_id: str,
    workspace_id: str,
) -> str | None:
    """Prove the durable outbox row is the exact one this mission recorded."""
    if not isinstance(record, Mapping):
        return "outbox_record_invalid"
    record_workspace = str(record.get("workspace_id") or "").strip()
    if not record_workspace or record_workspace != workspace_id:
        return "workspace_mismatch"
    if str(recorded.get("workspace_id") or "").strip() != workspace_id:
        return "workspace_mismatch"
    if str(recorded.get("mission_id") or "").strip() != mission_id:
        return "mission_mismatch"
    handoff = record.get("handoff")
    if not isinstance(handoff, Mapping):
        return "handoff_missing"
    if str(handoff.get("mission_id") or "").strip() != mission_id:
        return "mission_linkage_mismatch"
    for key in ("workspace_plan_id", "draft_task_id", "knowledge_task_id"):
        if str(handoff.get(key) or "").strip() != str(recorded.get(key) or "").strip():
            return f"{key}_linkage_mismatch"
    if (
        str(handoff.get("plan_fingerprint") or "").strip().lower()
        != str(recorded.get("plan_fingerprint") or "").strip().lower()
    ):
        return "plan_fingerprint_linkage_mismatch"
    if (
        str(handoff.get("trigger_source") or "").strip().lower()
        != str(recorded.get("trigger_source") or "").strip().lower()
    ):
        return "trigger_source_linkage_mismatch"
    record_platform = str(record.get("platform") or "").strip().lower()
    if record_platform and record_platform != str(recorded.get("platform") or "").strip().lower():
        return "platform_mismatch"
    return None


def _classify_transition(recorded_status: str | None, live_status: str) -> str:
    """Decide what a recorded receipt status should do against the live outbox."""
    recorded = str(recorded_status or "").strip().lower()
    if live_status == recorded:
        return "already_reconciled"
    if live_status in TERMINAL_RECEIPT_STATUSES:
        if recorded in IMMUTABLE_TERMINAL_RECEIPT_STATUSES:
            # published/dead never regress or change outcome.
            return "conflicting_terminal_state"
        if recorded == "failed":
            # A failed publish may only escalate to dead; it cannot become
            # published/uncertain or a different terminal state.
            return "append" if live_status == "dead" else "conflicting_terminal_state"
        # queued/held/uncertain/unknown -> record the terminal observation.
        return "append"
    # The live outbox is not terminal yet.
    if recorded in FINAL_TERMINAL_RECEIPT_STATUSES:
        # A final receipt cannot regress to a non-terminal outbox status.
        return "conflicting_terminal_state"
    # A recorded ``uncertain`` regressing to ``pending`` is a legitimate
    # operator re-queue; nothing new is appended until it settles.
    return "awaiting_terminal"


def plan_terminal_publication_receipts(
    recorded_receipts: Any,
    outbox_records: Mapping[str, Mapping[str, Any]] | None,
    *,
    mission_id: str,
    workspace_id: str,
    outbox_id: str | None = None,
    limit: int = MAX_RECEIPTS,
) -> dict[str, Any]:
    """Plan terminal receipt appends from the durable outbox (pure, read-only).

    The planner never invents a success. A missing outbox row, a row that is
    not provably linked to this mission/workspace/plan/task, a contradictory
    terminal state, or a missing durable timestamp all fail closed and are
    reported in ``blocked``.
    """
    records_by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in (recorded_receipts or []):
        if not isinstance(item, Mapping):
            continue
        oid = str(item.get("outbox_id") or "").strip()
        if not oid:
            continue
        if oid not in records_by_id:
            order.append(oid)
        # State keeps one record per outbox; the last one is the latest.
        records_by_id[oid] = dict(item)

    outcomes: list[dict[str, Any]] = []
    to_append: list[dict[str, Any]] = []
    if outbox_id:
        requested = str(outbox_id).strip()
        if requested not in records_by_id:
            outcome = {
                "outbox_id": requested,
                "recorded_status": None,
                "live_status": None,
                "outcome": "outbox_not_linked",
                "reason": "no_mission_publication_receipt",
            }
            return {
                "schema_version": PUBLICATION_RECONCILIATION_SCHEMA,
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "to_append": [],
                "outcomes": [outcome],
                "blocked": [outcome],
                "has_blocked": True,
            }
        order = [requested]

    for oid in order[-max(1, int(limit)):]:
        recorded = records_by_id[oid]
        outcome: dict[str, Any] = {
            "outbox_id": oid,
            "recorded_status": str(recorded.get("status") or "").strip().lower() or None,
            "live_status": None,
            "outcome": None,
            "reason": None,
        }
        record = (outbox_records or {}).get(oid)
        if not isinstance(record, Mapping):
            outcome["outcome"] = "outbox_missing"
            outcome["reason"] = "durable_outbox_row_not_found"
            outcomes.append(outcome)
            continue
        record_outbox_id = str(record.get("outbox_id") or "").strip()
        if record_outbox_id and record_outbox_id != oid:
            outcome["outcome"] = "linkage_mismatch"
            outcome["reason"] = "outbox_id_mismatch"
            outcomes.append(outcome)
            continue
        linkage_error = _outbox_linkage_error(
            record, recorded, mission_id=mission_id, workspace_id=workspace_id
        )
        if linkage_error:
            outcome["outcome"] = "linkage_mismatch"
            outcome["reason"] = linkage_error
            outcomes.append(outcome)
            continue
        live = normalize_outbox_status(record.get("status"))
        outcome["live_status"] = live
        if not live:
            outcome["outcome"] = "outbox_status_missing"
            outcome["reason"] = "durable_outbox_status_missing"
            outcomes.append(outcome)
            continue
        decision = _classify_transition(outcome["recorded_status"], live)
        outcome["outcome"] = decision
        if decision == "append":
            observed_at = _terminal_observed_at(record)
            if not observed_at:
                outcome["outcome"] = "outbox_timestamp_missing"
                outcome["reason"] = "durable_outbox_timestamp_missing"
                outcomes.append(outcome)
                continue
            try:
                receipt = build_terminal_publication_receipt(
                    recorded,
                    status=live,
                    observed_at=observed_at,
                    platform_post_reference_present=bool(
                        record.get("platform_post_reference_present")
                    ),
                    error_code=_terminal_error_code(record, live),
                )
            except PublicationReceiptError as exc:
                outcome["outcome"] = "receipt_build_failed"
                outcome["reason"] = str(exc)[:120]
                outcomes.append(outcome)
                continue
            to_append.append(receipt)
        outcomes.append(outcome)

    blocked = [
        item for item in outcomes
        if item["outcome"] in BLOCKED_RECONCILIATION_OUTCOMES
    ]
    return {
        "schema_version": PUBLICATION_RECONCILIATION_SCHEMA,
        "mission_id": mission_id,
        "workspace_id": workspace_id,
        "to_append": to_append,
        "outcomes": outcomes,
        "blocked": blocked,
        "has_blocked": bool(blocked),
    }


__all__ = [
    "BLOCKED_RECONCILIATION_OUTCOMES",
    "FINAL_TERMINAL_RECEIPT_STATUSES",
    "IMMUTABLE_TERMINAL_RECEIPT_STATUSES",
    "MAX_RECEIPTS",
    "PUBLICATION_RECEIPT_EVENT",
    "PUBLICATION_RECEIPT_SCHEMA",
    "PUBLICATION_RECONCILIATION_SCHEMA",
    "PUBLICATION_SUMMARY_SCHEMA",
    "PublicationReceiptError",
    "RECEIPT_STATUSES",
    "TERMINAL_RECEIPT_STATUSES",
    "build_publication_receipt",
    "build_terminal_publication_receipt",
    "merge_publication_receipts",
    "normalize_outbox_status",
    "plan_terminal_publication_receipts",
    "receipt_idempotency_key",
    "summarize_publication_receipts",
    "validate_publication_receipt",
]
