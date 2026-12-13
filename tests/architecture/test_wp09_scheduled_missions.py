"""WP-08 scheduled mission lifecycle tests."""
from __future__ import annotations

import pytest

from services.director.scheduled_mission_lifecycle import (
    ScheduledMissionError,
    ScheduledMissionLedger,
    ScheduledMissionSpec,
)


def _spec(**overrides):
    values = {
        "schedule_id": "schedule-1",
        "workspace_id": "ws-1",
        "cron": "0 9 * * 1-5",
        "timezone_name": "UTC",
        "objective": "Run a bounded weekly advisory research mission.",
        "approval_mode": "single",
        "max_runs": 10,
    }
    values.update(overrides)
    return ScheduledMissionSpec(**values)


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"cron": "0 9 * *"}, "scheduled_cron_invalid"),
        ({"timezone_name": "Mars/Olympus"}, "schedule_timezone_invalid"),
        ({"approval_mode": "automatic"}, "schedule_approval_mode_invalid"),
        ({"max_runs": 0}, "schedule_max_runs_invalid"),
    ],
)
def test_invalid_schedule_spec_is_rejected(overrides, reason):
    with pytest.raises(ScheduledMissionError, match=reason):
        _spec(**overrides)


def test_external_actions_cannot_be_auto_admitted():
    with pytest.raises(ScheduledMissionError, match="schedule_external_action_cannot_auto_admit"):
        _spec(approval_mode="none", auto_admit_actions=("content_publish",))


def test_occurrence_is_idempotent_per_slot():
    ledger = ScheduledMissionLedger()
    spec = _spec()

    first = ledger.claim(spec, scheduled_for="2026-12-14T09:00:00Z")
    second = ledger.claim(spec, scheduled_for="2026-12-14T09:00:00Z")
    other = ledger.claim(spec, scheduled_for="2026-12-15T09:00:00Z")

    assert first == second
    assert first.occurrence_id != other.occurrence_id
    assert ledger.runs(spec.schedule_id) == 2


def test_disabled_schedule_cannot_claim():
    ledger = ScheduledMissionLedger()

    with pytest.raises(ScheduledMissionError, match="scheduled_mission_disabled"):
        ledger.claim(_spec(enabled=False), scheduled_for="2026-12-14T09:00:00Z")


def test_run_budget_is_enforced():
    ledger = ScheduledMissionLedger()
    spec = _spec(max_runs=1)
    ledger.claim(spec, scheduled_for="2026-12-14T09:00:00Z")

    with pytest.raises(ScheduledMissionError, match="scheduled_mission_run_budget_exhausted"):
        ledger.claim(spec, scheduled_for="2026-12-15T09:00:00Z")


def test_occurrence_lifecycle_and_duplicate_finish_are_guarded():
    ledger = ScheduledMissionLedger()
    occurrence = ledger.claim(_spec(), scheduled_for="2026-12-14T09:00:00Z")

    with pytest.raises(ScheduledMissionError, match="scheduled_occurrence_not_running"):
        ledger.finish(occurrence, status="completed")

    running = ledger.start(occurrence)
    completed = ledger.finish(running, status="completed", reason="verified")

    assert running.status == "running"
    assert completed.status == "completed"
    assert completed.finished_at
    with pytest.raises(ScheduledMissionError, match="scheduled_occurrence_not_running"):
        ledger.finish(completed, status="completed")


def test_spec_never_grants_authority():
    spec = _spec()

    assert spec.to_dict()["execution_authority_granted"] is False
    assert spec.to_dict()["external_action_authority_granted"] is False
