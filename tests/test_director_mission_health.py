from types import SimpleNamespace

import pytest

from services.director.orchestration.mission_health import (
    DEGRADED,
    FAILED,
    HEALTHY,
    UNESTABLISHED,
    assess_mission_health,
)


def snapshot(*, version=7, status="completed", task_status=None, state_overrides=None,
             mission_id="mission-1", workspace_id="workspace-1", task_ids=("task-1",)):
    state = {
        "task_status": task_status if task_status is not None else {task_id: "verified" for task_id in task_ids},
        "task_assignments": {
            task_id: {"engine_id": "engine-a", "capability": "research"}
            for task_id in task_ids
        },
        "task_results": {
            task_id: {
                "engine_id": "engine-a",
                "capability": "research",
                "summary": "Verified result",
            }
            for task_id in task_ids
        },
        "pending_handoffs": {},
        "pending_questions": {},
        "unresolved_disagreements": [],
        "agents": {},
    }
    state.update(state_overrides or {})
    return SimpleNamespace(
        mission_id=mission_id,
        scope_type="workspace" if workspace_id else "platform",
        workspace_id=workspace_id,
        version=version,
        status=status,
        phase="completed" if status == "completed" else "review",
        task_ids=task_ids,
        state_snapshot=state,
    )


def verified_events(snap):
    return [
        {
            "event_id": f"event-{task_id}",
            "mission_id": snap.mission_id,
            "scope_type": snap.scope_type,
            "workspace_id": snap.workspace_id,
            "task_id": task_id,
            "event_type": "task.verified",
        }
        for task_id in snap.task_ids
    ]


def assess(snap, **kwargs):
    return assess_mission_health(
        snap,
        expected_version=snap.version,
        events=kwargs.pop("events", verified_events(snap)),
        history_complete=kwargs.pop("history_complete", True),
        **kwargs,
    )


def test_all_verified_complete_evidence_is_healthy_and_advisory():
    snap = snapshot()
    result = assess(snap)
    assert result.classification == HEALTHY
    assert result.mission_version == snap.version
    assert result.read_only is True
    assert result.automatic_retry_permitted is False
    assert result.execution_authority_granted is False
    assert result.evidence_event_ids == ("event-task-1",)


def test_all_verified_running_mission_is_healthy_and_completion_ready():
    result = assess(snapshot(status="running"))
    assert result.classification == HEALTHY
    assert "all_tasks_verified_with_complete_scoped_evidence" in result.reason_codes


def test_health_assessment_serializes_read_only_contract():
    result = assess(snapshot())
    payload = result.to_dict()
    assert payload == {
        "classification": HEALTHY,
        "mission_id": "mission-1",
        "scope_type": "workspace",
        "workspace_id": "workspace-1",
        "mission_version": 7,
        "reason_codes": ["all_tasks_verified_with_complete_scoped_evidence"],
        "evidence_event_ids": ["event-task-1"],
        "task_counts": {"verified": 1},
        "read_only": True,
        "automatic_retry_permitted": False,
        "execution_authority_granted": False,
    }


def test_stale_expected_version_is_unestablished():
    result = assess_mission_health(
        snapshot(version=8), expected_version=7,
        events=verified_events(snapshot(version=8)), history_complete=True,
    )
    assert result.classification == UNESTABLISHED
    assert "canonical_snapshot_identity_or_version_invalid" in result.reason_codes


def test_incomplete_history_prevents_healthy():
    result = assess(snapshot(), history_complete=False)
    assert result.classification == UNESTABLISHED
    assert "mission_event_history_incomplete_or_truncated" in result.reason_codes


def test_missing_canonical_task_status_is_unestablished():
    snap = snapshot(state_overrides={"task_status": {}})
    assert assess(snap).classification == UNESTABLISHED


def test_completed_mission_with_unverified_task_is_unestablished():
    snap = snapshot(task_status={"task-1": "completed"})
    assert assess(snap).classification == UNESTABLISHED


def test_missing_assignment_or_result_prevents_healthy():
    snap = snapshot(state_overrides={"task_results": {}})
    assert assess(snap).classification == UNESTABLISHED


def test_missing_verified_event_prevents_healthy():
    assert assess(snapshot(), events=[]).classification == UNESTABLISHED


def test_verified_event_without_stable_identity_prevents_healthy():
    snap = snapshot()
    event = verified_events(snap)[0]
    event.pop("event_id")
    assert assess(snap, events=[event]).classification == UNESTABLISHED


def test_conflicting_terminal_event_and_canonical_status_is_unestablished():
    snap = snapshot()
    failed = {
        "event_id": "event-failed",
        "mission_id": snap.mission_id,
        "scope_type": snap.scope_type,
        "workspace_id": snap.workspace_id,
        "task_id": "task-1",
        "event_type": "task.failed",
        "sequence_number": 12,
    }
    assert assess(snap, events=verified_events(snap) + [failed]).classification == UNESTABLISHED


def test_wrong_workspace_event_is_unestablished():
    snap = snapshot()
    events = verified_events(snap)
    events[0]["workspace_id"] = "another-workspace"
    assert assess(snap, events=events).classification == UNESTABLISHED


def test_duplicate_event_identity_with_conflicting_payload_is_unestablished():
    snap = snapshot()
    events = verified_events(snap)
    conflicting = dict(events[0], event_type="task.failed")
    assert assess(snap, events=events + [conflicting]).classification == UNESTABLISHED


def test_canonical_failed_mission_is_failed():
    snap = snapshot(status="failed", task_status={"task-1": "failed"})
    result = assess(snap, events=[])
    assert result.classification == FAILED


def test_partial_task_failure_is_degraded():
    snap = snapshot(status="partial", task_status={"task-1": "failed"})
    assert assess(snap, events=[]).classification == DEGRADED


def test_incomplete_work_is_degraded():
    snap = snapshot(status="running", task_status={"task-1": "executing"})
    assert assess(snap, events=[]).classification == DEGRADED


def test_unknown_recovery_overrides_optimistic_completion():
    snap = snapshot()
    recovery = {
        "mission_id": snap.mission_id,
        "workspace_id": snap.workspace_id,
        "classification": "outcome_unknown",
    }
    result = assess(snap, task_recovery_assessments=[recovery])
    assert result.classification == UNESTABLISHED


def test_completed_response_lost_requires_review_not_retry():
    snap = snapshot()
    recovery = {
        "mission_id": snap.mission_id,
        "workspace_id": snap.workspace_id,
        "classification": "completed_response_lost",
    }
    result = assess(snap, task_recovery_assessments=[recovery])
    assert result.classification == DEGRADED
    assert result.automatic_retry_permitted is False


def test_recovery_scope_mismatch_is_unestablished():
    snap = snapshot()
    recovery = {
        "mission_id": snap.mission_id,
        "workspace_id": "other",
        "classification": "outcome_unknown",
    }
    assert assess(snap, task_recovery_assessments=[recovery]).classification == UNESTABLISHED


def test_worker_wave_unknown_overrides_completed_mission():
    snap = snapshot()
    wave = {
        "wave_id": "wave-1",
        "mission_id": snap.mission_id,
        "workspace_id": snap.workspace_id,
        "status": "needs_reconciliation",
        "agents": [{"status": "outcome_unknown"}],
    }
    assessment = dict(wave, recovery_classification="outcome_unknown")
    result = assess(snap, worker_waves=[wave], worker_wave_assessments=[assessment])
    assert result.classification == UNESTABLISHED


def test_worker_wave_partial_failure_degrades_completed_mission():
    snap = snapshot()
    wave = {
        "wave_id": "wave-1",
        "mission_id": snap.mission_id,
        "workspace_id": snap.workspace_id,
        "status": "completed",
        "agents": [{"status": "failed"}],
    }
    assert assess(snap, worker_waves=[wave]).classification == DEGRADED


def test_worker_wave_cross_workspace_is_unestablished():
    snap = snapshot()
    wave = {
        "wave_id": "wave-1",
        "mission_id": snap.mission_id,
        "workspace_id": "other",
        "status": "completed",
        "agents": [],
    }
    assert assess(snap, worker_waves=[wave]).classification == UNESTABLISHED


@pytest.mark.parametrize("observation", [
    {"status": "expired"},
    {"status": "revoked"},
    {"kind": "cancellation_uncertain"},
])
def test_governance_uncertainty_overrides_success(observation):
    snap = snapshot()
    scoped = {
        "mission_id": snap.mission_id,
        "workspace_id": snap.workspace_id,
        **observation,
    }
    assert assess(snap, governance_observations=[scoped]).classification == UNESTABLISHED


def test_pending_collaboration_prevents_healthy():
    snap = snapshot(state_overrides={"pending_questions": {"question-1": {"status": "pending"}}})
    assert assess(snap).classification == UNESTABLISHED


def test_empty_successful_worker_observation_is_not_a_failure():
    snap = snapshot()
    assert assess(snap, worker_waves=[], worker_wave_assessments=[]).classification == HEALTHY


def test_platform_scope_requires_null_workspace():
    snap = snapshot(workspace_id=None)
    result = assess(snap)
    assert result.classification == HEALTHY
    assert result.scope_type == "platform"


def test_duplicate_task_ids_are_unestablished():
    snap = snapshot(task_ids=("task-1", "task-1"))
    assert assess(snap).classification == UNESTABLISHED


def test_unscoped_governance_observation_is_unestablished():
    snap = snapshot()
    assert assess(snap, governance_observations=[{"status": "valid"}]).classification == UNESTABLISHED


def test_unscoped_worker_wave_assessment_is_unestablished():
    snap = snapshot()
    wave = {
        "wave_id": "wave-1",
        "mission_id": snap.mission_id,
        "workspace_id": snap.workspace_id,
        "status": "completed",
        "agents": [],
    }
    assessment = {"wave_id": "wave-1", "recovery_classification": "review_required"}
    assert assess(
        snap, worker_waves=[wave], worker_wave_assessments=[assessment]
    ).classification == UNESTABLISHED


def test_terminal_agent_failure_prevents_healthy():
    snap = snapshot(state_overrides={
        "agents": {"agent-1": {"status": "failed"}}
    })
    assert assess(snap).classification == DEGRADED
