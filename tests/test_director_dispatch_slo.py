from datetime import datetime, timedelta, timezone

from services.director.orchestration.dispatch_slo import (
    BLOCKED,
    DEGRADED,
    OK,
    REASON_ACTIVE_BACKLOG,
    REASON_BLOCKED_MISSION,
    REASON_OUTCOME_UNKNOWN,
    REASON_SLOW_WAVE,
    REASON_STALE_MISSION,
    WARNING_MISSIONS_TRUNCATED,
    WARNING_TIMESTAMPS_UNPARSEABLE,
    WARNING_WAVES_TRUNCATED,
    project_dispatch_slo,
)

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def _iso(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def _mission(mission_id, status, *, created_minutes_ago=10, updated_minutes_ago=5):
    return {
        "mission_id": mission_id,
        "status": status,
        "created_at": _iso(created_minutes_ago),
        "updated_at": _iso(updated_minutes_ago),
    }


def _wave(wave_id, status, *, created_minutes_ago=5, updated_minutes_ago=1):
    return {
        "wave_id": wave_id,
        "mission_id": "mission-a",
        "status": status,
        "created_at": _iso(created_minutes_ago),
        "updated_at": _iso(updated_minutes_ago),
    }


def test_healthy_dispatch_reports_ok_with_no_reasons():
    report = project_dispatch_slo(
        [_mission("m-1", "completed"), _mission("m-2", "failed")],
        [_wave("w-1", "completed", created_minutes_ago=2, updated_minutes_ago=1)],
        workspace_id="workspace-a",
        now=NOW,
    ).to_dict()
    assert report["status"] == OK
    assert report["degraded"] is False
    assert report["blocked"] is False
    assert report["reason_codes"] == []
    assert report["missions"]["terminal"] == 2
    assert report["waves"]["terminal"] == 1


def test_blocked_mission_forces_blocked_status():
    report = project_dispatch_slo(
        [_mission("m-1", "needs_reconciliation")],
        [],
        workspace_id="workspace-a",
        now=NOW,
    ).to_dict()
    assert report["status"] == BLOCKED
    assert report["blocked"] is True
    assert REASON_BLOCKED_MISSION in report["reason_codes"]
    assert report["missions"]["blocked"] == 1


def test_outcome_unknown_wave_forces_blocked_status():
    report = project_dispatch_slo(
        [],
        [_wave("w-1", "needs_reconciliation")],
        workspace_id="workspace-a",
        now=NOW,
    ).to_dict()
    assert report["status"] == BLOCKED
    assert REASON_OUTCOME_UNKNOWN in report["reason_codes"]
    assert report["waves"]["outcome_unknown"] == 1


def test_stale_active_mission_degrades():
    report = project_dispatch_slo(
        [_mission("m-1", "running", created_minutes_ago=120, updated_minutes_ago=30)],
        [],
        workspace_id="workspace-a",
        now=NOW,
        stale_mission_seconds=900,
    ).to_dict()
    assert report["status"] == DEGRADED
    assert report["missions"]["stale"] == 1
    assert REASON_STALE_MISSION in report["reason_codes"]


def test_fresh_active_mission_does_not_degrade():
    report = project_dispatch_slo(
        [_mission("m-1", "running", created_minutes_ago=5, updated_minutes_ago=1)],
        [],
        workspace_id="workspace-a",
        now=NOW,
        stale_mission_seconds=900,
    ).to_dict()
    assert report["status"] == OK
    assert report["missions"]["stale"] == 0
    assert report["missions"]["active"] == 1


def test_slow_completed_wave_degrades():
    report = project_dispatch_slo(
        [],
        [_wave("w-1", "completed", created_minutes_ago=20, updated_minutes_ago=1)],
        workspace_id="workspace-a",
        now=NOW,
        slow_wave_seconds=300,
    ).to_dict()
    assert report["status"] == DEGRADED
    assert report["waves"]["slow"] == 1
    assert REASON_SLOW_WAVE in report["reason_codes"]
    assert report["waves"]["duration_seconds"]["max"] == 19 * 60


def test_active_backlog_degrades_only_above_threshold():
    missions = [_mission(f"m-{i}", "running") for i in range(3)]
    report = project_dispatch_slo(
        missions,
        [],
        workspace_id="workspace-a",
        now=NOW,
        max_active_missions=2,
    ).to_dict()
    assert report["status"] == DEGRADED
    assert REASON_ACTIVE_BACKLOG in report["reason_codes"]

    within = project_dispatch_slo(
        missions, [], workspace_id="workspace-a", now=NOW, max_active_missions=3,
    ).to_dict()
    assert within["status"] == OK


def test_mission_age_metrics_and_oldest_identity():
    report = project_dispatch_slo(
        [
            _mission("m-new", "running", created_minutes_ago=10, updated_minutes_ago=1),
            _mission("m-old", "queued", created_minutes_ago=60, updated_minutes_ago=1),
        ],
        [],
        workspace_id="workspace-a",
        now=NOW,
        stale_mission_seconds=100000,
    ).to_dict()
    assert report["missions"]["age_seconds"]["max"] == 60 * 60
    assert report["missions"]["age_seconds"]["median"] == 35 * 60
    assert report["missions"]["oldest_mission_id"] == "m-old"
    assert report["missions"]["oldest_mission_status"] == "queued"


def test_truncated_windows_are_reported_as_warnings_not_reasons():
    report = project_dispatch_slo(
        [_mission("m-1", "completed")],
        [],
        workspace_id="workspace-a",
        now=NOW,
        missions_truncated=True,
        waves_truncated=True,
    ).to_dict()
    assert report["status"] == OK
    assert WARNING_MISSIONS_TRUNCATED in report["warnings"]
    assert WARNING_WAVES_TRUNCATED in report["warnings"]
    assert report["reason_codes"] == []
    assert report["missions"]["truncated"] is True
    assert report["waves"]["truncated"] is True


def test_unparseable_timestamps_are_skipped_and_warned():
    report = project_dispatch_slo(
        [{"mission_id": "m-1", "status": "running", "created_at": "not-a-date", "updated_at": None}],
        [{"wave_id": "w-1", "status": "completed", "created_at": None, "updated_at": None}],
        workspace_id="workspace-a",
        now=NOW,
    ).to_dict()
    assert WARNING_TIMESTAMPS_UNPARSEABLE in report["warnings"]
    assert report["missions"]["age_seconds"]["count"] == 0
    assert report["waves"]["duration_seconds"]["count"] == 0
    assert report["status"] == OK


def test_report_is_read_only_and_grants_no_authority():
    report = project_dispatch_slo(
        [_mission("m-1", "completed")], [], workspace_id="workspace-a", now=NOW,
    ).to_dict()
    assert report["read_only"] is True
    assert report["execution_authority_granted"] is False
    assert report["automatic_retry_permitted"] is False
    assert report["publish_authority_granted"] is False


def test_paused_and_unknown_statuses_do_not_alarm():
    report = project_dispatch_slo(
        [_mission("m-1", "paused"), _mission("m-2", "unknown_status")],
        [],
        workspace_id="workspace-a",
        now=NOW,
    ).to_dict()
    assert report["status"] == OK
    assert report["missions"]["paused"] == 1
    assert report["missions"]["counts_by_status"] == {"paused": 1, "unknown_status": 1}
