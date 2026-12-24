"""Bounded dispatch SLO projection: pure, read-only, and alert-friendly."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from services.director.orchestration.dispatch_slo import (
    REASON_MISSION_STALLED,
    REASON_MISSION_STUCK,
    REASON_MISSIONS_BLOCKED,
    REASON_OUTCOME_UNKNOWN,
    REASON_WAVE_SLOW,
    REASON_WAVE_STUCK,
    SLO_BLOCKED,
    SLO_DEGRADED,
    SLO_HEALTHY,
    DispatchSLOContractError,
    DispatchSLOThresholds,
    build_dispatch_slo_report,
)

NOW = datetime(2026, 12, 24, 0, 0, 0, tzinfo=timezone.utc)


def _ago(seconds: float) -> str:
    return (NOW - timedelta(seconds=seconds)).isoformat()


def _mission(mission_id: str, status: str, age_seconds: float) -> dict:
    return {"mission_id": mission_id, "status": status, "created_at": _ago(age_seconds)}


def _wave(wave_id: str, status: str, start_age: float, end_age: float | None = None) -> dict:
    row = {"wave_id": wave_id, "status": status, "created_at": _ago(start_age)}
    if end_age is not None:
        row["updated_at"] = _ago(end_age)
    return row


def test_empty_window_is_healthy_and_grants_no_authority():
    report = build_dispatch_slo_report(now=NOW)
    payload = report.to_dict()

    assert report.status == SLO_HEALTHY
    assert report.degraded is False
    assert report.blocked is False
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False
    assert payload["publish_authority_granted"] is False
    assert payload["oldest_active_mission_age_seconds"] is None
    assert payload["max_wave_duration_seconds"] is None


def test_completed_missions_do_not_contribute_to_age_or_blocked():
    report = build_dispatch_slo_report(
        missions=[_mission("m1", "completed", 99999), _mission("m2", "cancelled", 99999)],
        now=NOW,
    )
    assert report.status == SLO_HEALTHY
    assert report.active_mission_count == 0


def test_stalled_active_mission_is_degraded():
    report = build_dispatch_slo_report(
        missions=[_mission("m1", "running", 2000)], now=NOW
    )
    assert report.status == SLO_DEGRADED
    assert report.blocked is False
    assert report.stalled_mission_count == 1
    assert report.reason_codes == (REASON_MISSION_STALLED,)
    assert report.oldest_active_mission_age_seconds == pytest.approx(2000.0)


def test_stuck_active_mission_is_blocked():
    report = build_dispatch_slo_report(
        missions=[_mission("m1", "running", 8000)], now=NOW
    )
    assert report.status == SLO_BLOCKED
    assert report.blocked is True
    assert report.stuck_mission_count == 1
    assert report.stalled_mission_count == 0
    assert report.reason_codes == (REASON_MISSION_STUCK,)


def test_needs_reconciliation_mission_counts_as_blocked():
    report = build_dispatch_slo_report(
        missions=[_mission("m-rec", "needs_reconciliation", 60)], now=NOW
    )
    assert report.status == SLO_BLOCKED
    assert report.blocked_mission_count == 1
    assert report.blocked_mission_ids == ("m-rec",)
    assert report.reason_codes == (REASON_MISSIONS_BLOCKED,)


def test_slow_completed_wave_is_degraded():
    report = build_dispatch_slo_report(
        waves=[_wave("w1", "completed", 200, 60)], now=NOW  # lasted 140s
    )
    assert report.status == SLO_DEGRADED
    assert report.slow_wave_count == 1
    assert report.reason_codes == (REASON_WAVE_SLOW,)
    assert report.max_wave_duration_seconds == pytest.approx(140.0)


def test_stuck_wave_is_blocked():
    report = build_dispatch_slo_report(
        waves=[_wave("w1", "completed", 900, 60)], now=NOW  # lasted 840s
    )
    assert report.status == SLO_BLOCKED
    assert report.stuck_wave_count == 1
    assert report.reason_codes == (REASON_WAVE_STUCK,)


def test_active_wave_duration_uses_now():
    report = build_dispatch_slo_report(
        waves=[_wave("w1", "running", 400)], now=NOW
    )
    assert report.stuck_wave_count == 1
    assert report.max_wave_duration_seconds == pytest.approx(400.0)


def test_needs_reconciliation_wave_counts_as_outcome_unknown():
    report = build_dispatch_slo_report(
        waves=[_wave("w-rec", "needs_reconciliation", 60)], now=NOW
    )
    assert report.status == SLO_BLOCKED
    assert report.outcome_unknown_count == 1
    assert report.outcome_unknown_wave_ids == ("w-rec",)
    assert REASON_OUTCOME_UNKNOWN in report.reason_codes


def test_outcome_unknown_in_result_summary_is_counted():
    wave = {
        "wave_id": "w-sum",
        "status": "completed",
        "result_summary": {"results": [{"status": "outcome_unknown"}]},
    }
    report = build_dispatch_slo_report(waves=[wave], now=NOW)
    assert report.outcome_unknown_count == 1
    assert report.status == SLO_BLOCKED


def test_outcome_unknown_agent_record_is_counted():
    wave = {
        "wave_id": "w-agent",
        "status": "running",
        "agents": [{"status": "outcome_unknown"}],
    }
    report = build_dispatch_slo_report(waves=[wave], now=NOW)
    assert report.outcome_unknown_count == 1


def test_truncation_flags_are_reported():
    report = build_dispatch_slo_report(
        missions=[_mission("m1", "running", 10)],
        waves=[_wave("w1", "completed", 100, 90)],
        now=NOW,
        missions_truncated=True,
        waves_truncated=True,
    )
    payload = report.to_dict()
    assert payload["missions_truncated"] is True
    assert payload["waves_truncated"] is True
    assert payload["missions_scanned"] == 1
    assert payload["waves_scanned"] == 1


def test_malformed_timestamps_are_tolerated():
    report = build_dispatch_slo_report(
        missions=[{"mission_id": "m1", "status": "running", "created_at": "not-a-time"}],
        waves=[{"wave_id": "w1", "status": "running", "created_at": None}],
        now=NOW,
    )
    assert report.active_mission_count == 1
    assert report.oldest_active_mission_age_seconds is None
    assert report.status == SLO_HEALTHY


def test_ids_are_bounded():
    missions = [_mission(f"m{i}", "needs_reconciliation", 5) for i in range(25)]
    report = build_dispatch_slo_report(missions=missions, now=NOW)
    assert report.blocked_mission_count == 25
    assert len(report.blocked_mission_ids) == 10


def test_thresholds_reject_inverted_order():
    with pytest.raises(DispatchSLOContractError):
        DispatchSLOThresholds(stalled_mission_age_seconds=9000, stuck_mission_age_seconds=100)
    with pytest.raises(DispatchSLOContractError):
        DispatchSLOThresholds(slow_wave_seconds=400, stuck_wave_seconds=100)
    with pytest.raises(DispatchSLOContractError):
        DispatchSLOThresholds(blocked_mission_count_blocked=0)


def test_custom_thresholds_are_applied():
    report = build_dispatch_slo_report(
        missions=[_mission("m1", "running", 400)],
        now=NOW,
        thresholds=DispatchSLOThresholds(stalled_mission_age_seconds=300, stuck_mission_age_seconds=600),
    )
    assert report.stalled_mission_count == 1
    assert report.status == SLO_DEGRADED


def test_payload_is_json_serializable():
    report = build_dispatch_slo_report(
        missions=[_mission("m1", "running", 2000)],
        waves=[_wave("w1", "completed", 200, 60)],
        now=NOW,
    )
    json.dumps(report.to_dict())
