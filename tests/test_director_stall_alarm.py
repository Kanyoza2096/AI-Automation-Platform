"""Per-mission stall alarms: explicit, machine-readable, and authority-free."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from services.director.orchestration.stall_alarm import (
    ALARM_EVENT_RAISED,
    ALARM_NEEDS_RECONCILIATION,
    ALARM_PROGRESS_STALLED,
    ALARM_PROGRESS_UNREADABLE,
    PROGRESS_SOURCE_MISSION,
    PROGRESS_SOURCE_NONE,
    PROGRESS_SOURCE_WAVE,
    SEVERITY_CRITICAL,
    SEVERITY_WARNING,
    MissionStallAlarm,
    StallAlarmContractError,
    StallAlarmLedger,
    StallAlarmThresholds,
    alarm_event_record,
    build_alarm_summary,
    derive_mission_stall_alarms,
    workspace_digest,
)

NOW = datetime(2026, 12, 25, 0, 0, 0, tzinfo=timezone.utc)


def _ago(seconds: float) -> str:
    return (NOW - timedelta(seconds=seconds)).isoformat()


def _mission(mission_id: str, status: str, *, updated_ago=None, created_ago=99999) -> dict:
    row = {"mission_id": mission_id, "status": status, "created_at": _ago(created_ago)}
    if updated_ago is not None:
        row["updated_at"] = _ago(updated_ago)
    return row


def test_empty_window_raises_no_alarm():
    assert derive_mission_stall_alarms(now=NOW) == ()


def test_terminal_missions_never_alarm():
    missions = [
        _mission("m1", "completed", updated_ago=99999),
        _mission("m2", "cancelled", updated_ago=99999),
        _mission("m3", "failed", updated_ago=99999),
    ]
    assert derive_mission_stall_alarms(missions=missions, now=NOW) == ()


def test_progressing_mission_does_not_alarm_even_when_old():
    # Created long ago, but a durable write happened 10s ago: still moving.
    missions = [_mission("m1", "running", updated_ago=10, created_ago=99999)]
    assert derive_mission_stall_alarms(missions=missions, now=NOW) == ()


def test_stalled_mission_raises_a_warning_alarm_with_a_stable_id():
    missions = [_mission("m1", "running", updated_ago=2000)]

    first = derive_mission_stall_alarms(missions=missions, now=NOW)
    second = derive_mission_stall_alarms(missions=missions, now=NOW)

    assert len(first) == 1
    alarm = first[0]
    assert alarm.alarm_code == ALARM_PROGRESS_STALLED
    assert alarm.severity == SEVERITY_WARNING
    assert alarm.mission_id == "m1"
    assert alarm.stalled_for_seconds == pytest.approx(2000.0)
    assert alarm.progress_source == PROGRESS_SOURCE_MISSION
    assert alarm.alarm_id == f"{ALARM_PROGRESS_STALLED}:m1"
    assert second[0].alarm_id == alarm.alarm_id
    assert alarm.requires_operator_action is True


def test_stall_beyond_critical_threshold_is_critical():
    missions = [_mission("m1", "running", updated_ago=8000)]
    (alarm,) = derive_mission_stall_alarms(missions=missions, now=NOW)
    assert alarm.severity == SEVERITY_CRITICAL
    assert alarm.reason == "progress_stalled_beyond_critical"


def test_wave_activity_counts_as_mission_progress():
    missions = [_mission("m1", "running", updated_ago=9000)]
    waves = [
        {"wave_id": "w1", "mission_id": "m1", "status": "running", "updated_at": _ago(20)}
    ]
    assert derive_mission_stall_alarms(missions=missions, waves=waves, now=NOW) == ()


def test_wave_progress_is_reported_as_the_progress_source():
    missions = [_mission("m1", "running", updated_ago=9000)]
    waves = [
        {"wave_id": "w1", "mission_id": "m1", "status": "completed", "updated_at": _ago(4000)}
    ]
    (alarm,) = derive_mission_stall_alarms(missions=missions, waves=waves, now=NOW)
    assert alarm.progress_source == PROGRESS_SOURCE_WAVE
    assert alarm.stalled_for_seconds == pytest.approx(4000.0)


def test_waves_of_other_missions_do_not_mask_a_stall():
    missions = [_mission("m1", "running", updated_ago=9000)]
    waves = [
        {"wave_id": "w-other", "mission_id": "m2", "status": "running", "updated_at": _ago(5)}
    ]
    (alarm,) = derive_mission_stall_alarms(missions=missions, waves=waves, now=NOW)
    assert alarm.mission_id == "m1"
    assert alarm.stalled_for_seconds == pytest.approx(9000.0)


def test_needs_reconciliation_alarms_immediately_and_never_clears_on_progress():
    missions = [_mission("m-rec", "needs_reconciliation", updated_ago=5)]
    (alarm,) = derive_mission_stall_alarms(missions=missions, now=NOW)
    assert alarm.alarm_code == ALARM_NEEDS_RECONCILIATION
    assert alarm.severity == SEVERITY_CRITICAL
    assert alarm.reason == "mission_requires_operator_reconciliation"
    assert alarm.mission_status == "needs_reconciliation"


def test_unreadable_progress_fails_closed_instead_of_silence():
    missions = [{"mission_id": "m1", "status": "running"}]
    (alarm,) = derive_mission_stall_alarms(missions=missions, now=NOW)
    assert alarm.alarm_code == ALARM_PROGRESS_UNREADABLE
    assert alarm.severity == SEVERITY_CRITICAL
    assert alarm.progress_source == PROGRESS_SOURCE_NONE
    assert alarm.stalled_for_seconds is None


def test_unidentifiable_mission_row_is_a_contract_error():
    with pytest.raises(StallAlarmContractError) as excinfo:
        derive_mission_stall_alarms(
            missions=[{"status": "running", "created_at": _ago(9000)}], now=NOW
        )
    assert excinfo.value.reason == "mission_row_identity_missing"


def test_alarms_are_ordered_critical_first_then_oldest():
    missions = [
        _mission("m-warn", "running", updated_ago=2000),
        _mission("m-old", "running", updated_ago=9000),
        _mission("m-rec", "needs_reconciliation", updated_ago=5),
    ]
    alarms = derive_mission_stall_alarms(missions=missions, now=NOW)
    assert [alarm.mission_id for alarm in alarms] == ["m-old", "m-rec", "m-warn"]
    assert alarms[0].severity == SEVERITY_CRITICAL


def test_alarm_list_is_capped_and_deterministic():
    missions = [_mission(f"m{index}", "running", updated_ago=9000) for index in range(10)]
    thresholds = StallAlarmThresholds(max_alarms=3)
    alarms = derive_mission_stall_alarms(missions=missions, now=NOW, thresholds=thresholds)
    assert [alarm.mission_id for alarm in alarms] == ["m0", "m1", "m2"]


def test_thresholds_reject_inverted_or_non_positive_values():
    with pytest.raises(StallAlarmContractError) as excinfo:
        StallAlarmThresholds(progress_stall_seconds=9000, progress_critical_seconds=10)
    assert excinfo.value.reason == "progress_stall_exceeds_critical"

    with pytest.raises(StallAlarmContractError):
        StallAlarmThresholds(progress_stall_seconds=0)

    with pytest.raises(StallAlarmContractError):
        StallAlarmThresholds(max_alarms=0)


def test_alarm_payload_grants_no_authority():
    missions = [_mission("m1", "running", updated_ago=9000)]
    (alarm,) = derive_mission_stall_alarms(missions=missions, now=NOW)
    payload = alarm.to_dict()
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False
    assert payload["publish_authority_granted"] is False
    assert payload["workspace_id"] is None


def test_workspace_scope_is_stamped_when_the_row_omits_it():
    missions = [_mission("m1", "running", updated_ago=9000)]
    (alarm,) = derive_mission_stall_alarms(
        missions=missions, workspace_id="workspace-a", now=NOW
    )
    assert alarm.workspace_id == "workspace-a"


def test_ledger_raises_once_then_reports_still_active_then_cleared():
    ledger = StallAlarmLedger()
    missions = [_mission("m1", "running", updated_ago=9000)]

    first = ledger.observe(derive_mission_stall_alarms(missions=missions, now=NOW))
    assert first.newly_raised == (f"{ALARM_PROGRESS_STALLED}:m1",)
    assert first.still_active == ()

    second = ledger.observe(derive_mission_stall_alarms(missions=missions, now=NOW))
    assert second.newly_raised == ()
    assert second.still_active == (f"{ALARM_PROGRESS_STALLED}:m1",)

    third = ledger.observe(())
    assert third.cleared == (f"{ALARM_PROGRESS_STALLED}:m1",)
    assert ledger.active_alarm_ids == ()


def test_ledger_reports_escalation_as_a_new_raise():
    ledger = StallAlarmLedger()
    warn = derive_mission_stall_alarms(
        missions=[_mission("m1", "running", updated_ago=2000)], now=NOW
    )
    critical = derive_mission_stall_alarms(
        missions=[_mission("m1", "running", updated_ago=9000)], now=NOW
    )
    ledger.observe(warn)
    delta = ledger.observe(critical)
    assert delta.escalated == (f"{ALARM_PROGRESS_STALLED}:m1",)
    assert delta.newly_raised == ()
    assert delta.still_active == ()


def test_ledger_refuses_to_clear_on_a_truncated_read():
    ledger = StallAlarmLedger()
    missions = [_mission("m1", "running", updated_ago=9000)]
    ledger.observe(derive_mission_stall_alarms(missions=missions, now=NOW))

    delta = ledger.observe((), allow_clear=False)

    assert delta.cleared == ()
    assert ledger.active_alarm_ids == (f"{ALARM_PROGRESS_STALLED}:m1",)


def test_ledgers_are_independent_per_scope():
    mission_a = derive_mission_stall_alarms(
        missions=[_mission("a1", "running", updated_ago=9000)], now=NOW
    )
    mission_b = derive_mission_stall_alarms(
        missions=[_mission("b1", "running", updated_ago=9000)], now=NOW
    )
    ledger_a = StallAlarmLedger()
    ledger_b = StallAlarmLedger()

    ledger_a.observe(mission_a)
    ledger_b.observe(mission_b)
    # Observing only workspace A must not clear workspace B's alarm.
    again_a = ledger_a.observe(mission_a)

    assert again_a.cleared == ()
    assert ledger_b.active_alarm_ids == (f"{ALARM_PROGRESS_STALLED}:b1",)


def test_alarm_summary_is_alert_rule_friendly():
    alarm = MissionStallAlarm(
        alarm_id="x",
        alarm_code=ALARM_PROGRESS_STALLED,
        severity=SEVERITY_CRITICAL,
        scope_type="workspace",
        workspace_id="workspace-a",
        mission_id="m1",
        mission_status="running",
        stalled_for_seconds=9000.0,
        last_progress_at=_ago(9000),
        progress_source=PROGRESS_SOURCE_MISSION,
        reason="progress_stalled_beyond_critical",
    )
    summary = build_alarm_summary([alarm], truncated=True)
    assert summary["active_alarm_count"] == 1
    assert summary["critical_count"] == 1
    assert summary["warning_count"] == 0
    assert summary["highest_severity"] == SEVERITY_CRITICAL
    assert summary["alarm_raised"] is True
    assert summary["alarm_codes"] == [ALARM_PROGRESS_STALLED]
    assert summary["truncated"] is True

    empty = build_alarm_summary([])
    assert empty["alarm_raised"] is False
    assert empty["highest_severity"] is None


def test_event_record_is_json_serialisable_and_hides_raw_workspace_id():
    alarm = MissionStallAlarm(
        alarm_id="x",
        alarm_code=ALARM_PROGRESS_STALLED,
        severity=SEVERITY_WARNING,
        scope_type="workspace",
        workspace_id="workspace-secret-name",
        mission_id="m1",
        mission_status="running",
        stalled_for_seconds=2000.0,
        last_progress_at=_ago(2000),
        progress_source=PROGRESS_SOURCE_MISSION,
        reason="progress_stalled",
    )
    record = alarm_event_record(alarm, event=ALARM_EVENT_RAISED, generated_at=NOW.isoformat())
    encoded = json.dumps(record, sort_keys=True)
    assert "workspace-secret-name" not in encoded
    assert record["workspace_digest"] == workspace_digest("workspace-secret-name")
    assert record["event"] == ALARM_EVENT_RAISED
    assert record["alarm_id"] == "x"
    assert record["automatic_retry_permitted"] is False
    assert record["execution_authority_granted"] is False
    assert record["publish_authority_granted"] is False
