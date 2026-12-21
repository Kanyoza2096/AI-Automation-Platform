"""Machine-readable reasons for the scheduled source-job delegation check.

The publish handoff used to collapse five distinct failures into one 409 with a
single message, so a missing receipt, a wrong status and an identity mismatch
were indistinguishable without re-running the lookup by hand. The acceptance
rule is unchanged and still fail-closed; this module only names which condition
failed so operators and logs can tell them apart.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

REASON_OK = ""
REASON_RECORD_MISSING = "source_job_record_missing"
REASON_STATUS_NOT_DELEGATED = "source_job_status_not_delegated"
REASON_AUTOMATION_ID_MISMATCH = "source_job_automation_id_mismatch"
REASON_SCHEDULER_ID_MISMATCH = "source_job_scheduler_id_mismatch"
REASON_RECEIPT_MISSING = "delegation_receipt_missing"
REASON_REQUEST_ID_MISMATCH = "delegation_request_id_mismatch"

DELEGATION_REASONS = (
    REASON_RECORD_MISSING,
    REASON_STATUS_NOT_DELEGATED,
    REASON_AUTOMATION_ID_MISMATCH,
    REASON_SCHEDULER_ID_MISMATCH,
    REASON_RECEIPT_MISSING,
    REASON_REQUEST_ID_MISMATCH,
)


def evaluate_source_job_delegation(
    source_record: Any, source_job: Mapping[str, Any]
) -> tuple[bool, str]:
    """Return ``(delegated, reason)`` for one scheduled source job.

    ``source_record`` is the durable ``automation_jobs`` row, which may be
    ``None`` when the four-field identity lookup finds nothing. ``reason`` is
    empty only when the job is durably delegated to this mission's request.
    """
    if not isinstance(source_record, Mapping):
        return False, REASON_RECORD_MISSING
    if source_record.get("status") != "DELEGATED":
        return False, REASON_STATUS_NOT_DELEGATED
    if str(source_record.get("id") or "") != source_job["automation_job_id"]:
        return False, REASON_AUTOMATION_ID_MISMATCH
    if str(source_record.get("job_id") or "") != source_job["scheduler_job_id"]:
        return False, REASON_SCHEDULER_ID_MISMATCH
    result = source_record.get("result")
    delegation = result.get("director_delegation") if isinstance(result, Mapping) else None
    if not isinstance(delegation, Mapping):
        return False, REASON_RECEIPT_MISSING
    if delegation.get("request_id") != source_job["request_id"]:
        return False, REASON_REQUEST_ID_MISMATCH
    return True, REASON_OK
