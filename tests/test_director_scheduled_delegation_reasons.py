"""Regression tests for the scheduled source-job delegation reason split.

Production (2026-12-18, mission_e572801a17da076a6c4e): the publish handoff
returned 409 ``scheduled_source_job_not_delegated`` for five delegated
Ships & Shrugs jobs. The predicate collapsed five distinct failures into one
message, so the blocking condition could not be identified from the response.

These tests pin the split: the acceptance rule is unchanged and fail-closed, and
every rejection names exactly one condition.
"""
from __future__ import annotations

import pytest

from services.director.orchestration.source_job_delegation import (
    DELEGATION_REASONS,
    REASON_AUTOMATION_ID_MISMATCH,
    REASON_OK,
    REASON_RECEIPT_MISSING,
    REASON_RECORD_MISSING,
    REASON_REQUEST_ID_MISMATCH,
    REASON_SCHEDULER_ID_MISMATCH,
    REASON_STATUS_NOT_DELEGATED,
    evaluate_source_job_delegation,
)

SOURCE_JOB = {
    "source_type": "scheduled_automation_job",
    "workspace_id": "ws-a",
    "brand_id": "brand-a",
    "automation_job_id": "job_0343f7d3fc0c",
    "scheduler_job_id": "sched-1",
    "automation_job_idempotency_key": "slot-2026-12-17T17",
    "idempotency_key": "scheduled-content:slot-2026-12-17T17",
    "request_id": "b74d5ec6-c807-5522-af69-9121dc9e2105",
    "correlation_id": "corr-1",
    "request_fingerprint": "a" * 64,
}


def _record(**overrides):
    record = {
        "id": "job_0343f7d3fc0c",
        "job_id": "sched-1",
        "status": "DELEGATED",
        "result": {
            "director_delegation": {
                "status": "received",
                "request_id": "b74d5ec6-c807-5522-af69-9121dc9e2105",
                "correlation_id": "corr-1",
                "idempotency_key": "scheduled-content:slot-2026-12-17T17",
            }
        },
    }
    record.update(overrides)
    return record


def test_fully_matching_delegation_is_accepted():
    assert evaluate_source_job_delegation(_record(), SOURCE_JOB) == (True, REASON_OK)


@pytest.mark.parametrize("missing", [None, "job_0343f7d3fc0c", object()])
def test_absent_or_non_mapping_record_names_the_lookup_miss(missing):
    assert evaluate_source_job_delegation(missing, SOURCE_JOB) == (
        False,
        REASON_RECORD_MISSING,
    )


@pytest.mark.parametrize("status", ["QUEUED", "RUNNING", "PUBLISHED", "FAILED", None])
def test_wrong_status_is_named(status):
    assert evaluate_source_job_delegation(_record(status=status), SOURCE_JOB) == (
        False,
        REASON_STATUS_NOT_DELEGATED,
    )


def test_automation_job_id_mismatch_is_named():
    assert evaluate_source_job_delegation(_record(id="job_other"), SOURCE_JOB) == (
        False,
        REASON_AUTOMATION_ID_MISMATCH,
    )


def test_scheduler_job_id_mismatch_is_named():
    assert evaluate_source_job_delegation(_record(job_id="sched-other"), SOURCE_JOB) == (
        False,
        REASON_SCHEDULER_ID_MISMATCH,
    )


@pytest.mark.parametrize(
    "result",
    [None, "not-a-mapping", {}, {"director_delegation": None}, {"director_delegation": "x"}],
)
def test_missing_receipt_is_named(result):
    assert evaluate_source_job_delegation(_record(result=result), SOURCE_JOB) == (
        False,
        REASON_RECEIPT_MISSING,
    )


def test_request_id_mismatch_is_named():
    record = _record(
        result={"director_delegation": {"request_id": "b74d5ec6-other"}}
    )
    assert evaluate_source_job_delegation(record, SOURCE_JOB) == (
        False,
        REASON_REQUEST_ID_MISMATCH,
    )


def test_reason_codes_are_distinct_and_never_empty():
    assert len(set(DELEGATION_REASONS)) == len(DELEGATION_REASONS)
    assert all(code.strip() for code in DELEGATION_REASONS)
    assert REASON_OK not in DELEGATION_REASONS


def test_acceptance_requires_every_condition():
    """A record that satisfies all but one condition is always rejected."""
    broken = [
        _record(status="PUBLISHED"),
        _record(id="job_other"),
        _record(job_id="sched-other"),
        _record(result={}),
        _record(result={"director_delegation": {"request_id": "other"}}),
    ]
    for record in broken:
        accepted, reason = evaluate_source_job_delegation(record, SOURCE_JOB)
        assert accepted is False
        assert reason in DELEGATION_REASONS
