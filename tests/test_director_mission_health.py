from types import SimpleNamespace

import pytest

from services.director.evidence_verification import (
    build_verification_record,
    evidence_hashes_for_refs,
)
from services.director.orchestration.mission_health import (
    DEGRADED,
    FAILED,
    HEALTHY,
    UNESTABLISHED,
    assess_mission_health,
)


def snapshot(
    *,
    version=None,
    status="completed",
    task_status=None,
    state_overrides=None,
    mission_id="mission-1",
    workspace_id="workspace-1",
    task_ids=("task-1",),
):
    effective_task_status = (
        task_status
        if task_status is not None
        else {task_id: "verified" for task_id in task_ids}
    )
    if version is None:
        event_count = {
            "verified": 5,
            "completed": 4,
            "failed": 4,
            "executing": 3,
            "approved": 2,
            "blocked": 2,
            "cancelled": 2,
        }
        version = max(
            7,
            sum(event_count.get(effective_task_status.get(task_id), 1) for task_id in task_ids),
        )
    state = {
        "task_ids": list(task_ids),
        "task_status": effective_task_status,
        "task_assignments": {
            task_id: {"engine_id": "engine-a", "capability": "research"}
            for task_id in task_ids
        },
        "task_results": {
            task_id: (
                {
                    "engine_id": "engine-a",
                    "capability": "research",
                    "summary": "Verified result",
                    "completed_at": "2026-11-30T00:00:01+00:00",
                }
                if effective_task_status.get(task_id) in {"completed", "verified"}
                else {
                    "engine_id": "engine-a",
                    "capability": "research",
                    "status": effective_task_status.get(task_id),
                    "reason": "Task did not complete successfully.",
                }
                if effective_task_status.get(task_id) in {"failed", "blocked"}
                else {}
            )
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
        scope_type="workspace" if workspace_id is not None else "platform",
        workspace_id=workspace_id,
        version=version,
        status=status,
        phase="completed" if status == "completed" else "review",
        task_ids=task_ids,
        state_snapshot=state,
    )

def verified_events(snap):
    """Build a complete synthetic journal using the live Director event contract."""
    lifecycle = []
    task_status = snap.state_snapshot["task_status"]
    for task_id in snap.task_ids:
        status = task_status.get(task_id, "missing")
        attempt_key = f"attempt-{task_id}"
        correlation_id = f"corr-{task_id}"

        def event(event_type, suffix, *, actor_type="director", actor_id="director", payload=None):
            return {
                "event_id": f"event-{task_id}-{suffix}",
                "sequence_number": 0,
                "mission_id": snap.mission_id,
                "scope_type": snap.scope_type,
                "workspace_id": snap.workspace_id,
                "task_id": task_id,
                "event_type": event_type,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "correlation_id": correlation_id,
                "idempotency_key": f"{attempt_key}:{suffix}",
                "payload": payload or {},
                "evidence_refs": [],
                "created_at": "2026-11-30T00:00:00+00:00",
            }

        lifecycle.append(
            event(
                "task.assigned",
                "assigned",
                payload={"engine_id": "engine-a", "capability": "research"},
            )
        )
        if status in {"approved", "executing", "completed", "verified", "failed"}:
            lifecycle.append(
                event(
                    "task.approved",
                    "approved",
                    actor_type="operator",
                    actor_id="operator-1",
                )
            )
        if status in {"executing", "completed", "verified", "failed"}:
            lifecycle.append(
                event(
                    "task.started",
                    "started",
                    actor_type="operator",
                    actor_id="operator-1",
                    payload={
                        "attempt_id": attempt_key,
                        "engine_id": "engine-a",
                        "capability": "research",
                    },
                )
            )
        if status in {"completed", "verified"}:
            lifecycle.append(
                event(
                    "task.completed",
                    "completed",
                    actor_type="engine",
                    actor_id="engine-a",
                    payload={
                        "summary": "Verified result",
                        "completed_at": "2026-11-30T00:00:01+00:00",
                    },
                )
            )
        if status == "verified":
            evidence_refs = (f"evidence-{task_id}",)
            record = build_verification_record(
                verification_id=f"verification-record-{task_id}",
                workspace_id=snap.workspace_id or "platform",
                mission_id=snap.mission_id,
                task_id=task_id,
                verifier_id="independent-reviewer",
                producer_id="engine-a",
                method="independent_review",
                independent=True,
                evidence_refs=evidence_refs,
                checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
                result="PASS",
                reason="Independent review passed.",
            )
            lifecycle.append(
                event(
                    "task.verified",
                    "verified",
                    payload={
                        "verification_ref": f"director-verification-{task_id}",
                        "verification_provenance": "independent_verifier",
                        "verification_attested_by": "director",
                        "verification_verifier_id": record.verifier_id,
                        "verification_producer_id": record.producer_id,
                        "verification_independent": True,
                        "verification_record": record.to_dict(),
                    },
                )
            )
        elif status == "failed":
            lifecycle.append(
                event(
                    "task.failed",
                    "failed",
                    actor_type="system",
                    actor_id="director_orchestrator",
                    payload={"reason": "Task failed."},
                )
            )
        elif status == "blocked":
            lifecycle.append(
                event(
                    "task.blocked",
                    "blocked",
                    actor_type="system",
                    actor_id="director_orchestrator",
                    payload={"reason": "Task blocked."},
                )
            )
        elif status == "cancelled":
            lifecycle.append(
                event(
                    "task.cancelled",
                    "cancelled",
                    actor_type="operator",
                    actor_id="operator-1",
                    payload={"reason": "Task cancelled."},
                )
            )

    if len(lifecycle) > snap.version:
        raise ValueError("test fixture needs a larger mission version")

    filler_count = snap.version - len(lifecycle)
    events = []
    for sequence_number in range(1, filler_count + 1):
        events.append({
            "event_id": f"event-mission-{sequence_number}",
            "sequence_number": sequence_number,
            "mission_id": snap.mission_id,
            "scope_type": snap.scope_type,
            "workspace_id": snap.workspace_id,
            "event_type": "mission.observed",
            "actor_type": "system",
            "actor_id": "test-fixture",
            "correlation_id": "mission-fixture",
            "idempotency_key": f"mission-fixture:{sequence_number}",
            "payload": {},
            "evidence_refs": [],
            "created_at": "2026-11-30T00:00:00+00:00",
        })
    for index, item in enumerate(lifecycle, start=filler_count + 1):
        item["sequence_number"] = index
        events.append(item)
    return events

def assess(snap, **kwargs):
    return assess_mission_health(
        snap,
        expected_version=kwargs.pop("expected_version", snap.version),
        events=kwargs.pop("events", verified_events(snap)),
        history_complete=kwargs.pop("history_complete", True),
        **kwargs,
    )


def worker_wave(snap, *, status="partial", agent_statuses=("failed",), workspace_id=None):
    wave_id = "wave-1"
    resolved_workspace = snap.workspace_id if workspace_id is None else workspace_id
    selected = [f"agent-{index + 1}" for index in range(len(agent_statuses))]
    agents = [
        {
            "wave_id": wave_id,
            "mission_id": snap.mission_id,
            "agent_id": agent_id,
            "task_id": snap.task_ids[0],
            "status": agent_status,
        }
        for agent_id, agent_status in zip(selected, agent_statuses)
    ]
    return {
        "wave_id": wave_id,
        "mission_id": snap.mission_id,
        "workspace_id": resolved_workspace,
        "status": status,
        "selected_agent_ids": selected,
        "agents": agents,
    }


def wave_assessment(wave, classification):
    return {
        **wave,
        "recovery_classification": classification,
        "automatic_retry_permitted": False,
    }


def recovery_assessment(snap, classification, *, task_id="task-1", **overrides):
    return {
        "mission_id": snap.mission_id,
        "workspace_id": snap.workspace_id,
        "task_id": task_id,
        "classification": classification,
        **overrides,
    }


def test_all_verified_complete_evidence_is_healthy_and_advisory():
    snap = snapshot()
    result = assess(snap)
    assert result.classification == HEALTHY
    assert result.mission_version == snap.version
    assert result.read_only is True
    assert result.automatic_retry_permitted is False
    assert result.execution_authority_granted is False
    assert result.evidence_event_ids == tuple(event["event_id"] for event in verified_events(snap))
    assert result.preserved_result_task_ids == ("task-1",)


def test_all_verified_running_mission_is_healthy_and_completion_ready():
    result = assess(snapshot(status="running"))
    assert result.classification == HEALTHY
    assert "all_tasks_verified_with_complete_scoped_evidence" in result.reason_codes


def test_health_assessment_serializes_read_only_contract():
    snap = snapshot()
    result = assess(snap)
    payload = result.to_dict()
    assert payload["classification"] == HEALTHY
    assert payload["mission_id"] == "mission-1"
    assert payload["scope_type"] == "workspace"
    assert payload["workspace_id"] == "workspace-1"
    assert payload["mission_version"] == snap.version
    assert payload["reason_codes"] == ["all_tasks_verified_with_complete_scoped_evidence"]
    assert payload["evidence_event_ids"] == [event["event_id"] for event in verified_events(snap)]
    assert payload["task_counts"] == {"verified": 1}
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False


def test_stale_expected_version_is_unestablished():
    snap = snapshot(version=8)
    result = assess(snap, expected_version=7)
    assert result.classification == UNESTABLISHED
    assert "canonical_snapshot_identity_or_version_invalid" in result.reason_codes


def test_incomplete_history_prevents_healthy():
    result = assess(snapshot(), history_complete=False)
    assert result.classification == UNESTABLISHED
    assert "mission_event_history_incomplete_or_truncated" in result.reason_codes


@pytest.mark.parametrize("value", [1, "true", None, False])
def test_history_completeness_requires_literal_true(value):
    assert assess(snapshot(), history_complete=value).classification == UNESTABLISHED


def test_missing_canonical_task_status_is_unestablished():
    snap = snapshot(state_overrides={"task_status": {}})
    assert assess(snap).classification == UNESTABLISHED


def test_snapshot_task_id_mirror_mismatch_is_unestablished():
    snap = snapshot(state_overrides={"task_ids": ["different-task"]})
    assert assess(snap).classification == UNESTABLISHED


def test_completed_mission_with_unverified_task_is_unestablished():
    snap = snapshot(task_status={"task-1": "completed"})
    assert assess(snap).classification == UNESTABLISHED


def test_missing_assignment_or_result_prevents_healthy():
    snap = snapshot(state_overrides={"task_results": {}})
    assert assess(snap).classification == UNESTABLISHED


def test_assignment_and_result_engine_provenance_must_match():
    snap = snapshot(state_overrides={
        "task_results": {
            "task-1": {
                "engine_id": "engine-b",
                "capability": "research",
                "summary": "Verified result",
            }
        }
    })
    assert assess(snap).classification == UNESTABLISHED


def test_missing_verified_event_prevents_healthy():
    snap = snapshot()
    events = verified_events(snap)
    next(event for event in events if event["event_type"] == "task.verified")["event_type"] = "task.progress"
    assert assess(snap, events=events).classification == UNESTABLISHED


def test_event_without_sequence_provenance_is_unestablished():
    snap = snapshot()
    events = verified_events(snap)
    events[0].pop("sequence_number")
    assert assess(snap, events=events).classification == UNESTABLISHED


def test_event_sequence_gap_is_unestablished():
    snap = snapshot()
    events = verified_events(snap)
    events[0]["sequence_number"] = events[1]["sequence_number"]
    assert assess(snap, events=events).classification == UNESTABLISHED


def test_future_event_sequence_is_unestablished():
    snap = snapshot()
    events = verified_events(snap)
    events[-1]["sequence_number"] = snap.version + 1
    assert assess(snap, events=events).classification == UNESTABLISHED


def test_event_without_stable_event_id_is_unestablished():
    snap = snapshot()
    events = verified_events(snap)
    events[0].pop("event_id")
    assert assess(snap, events=events).classification == UNESTABLISHED


def test_wrong_workspace_event_is_unestablished():
    snap = snapshot()
    events = verified_events(snap)
    events[0]["workspace_id"] = "another-workspace"
    assert assess(snap, events=events).classification == UNESTABLISHED


def test_duplicate_event_identity_with_conflicting_payload_is_unestablished():
    snap = snapshot()
    events = verified_events(snap)
    events[-1] = dict(
        events[0],
        sequence_number=events[-1]["sequence_number"],
        event_type="task.failed",
        task_id="task-1",
    )
    assert assess(snap, events=events).classification == UNESTABLISHED


def test_conflicting_terminal_event_and_canonical_status_is_unestablished():
    snap = snapshot()
    events = verified_events(snap)
    next(event for event in events if event["event_type"] == "task.verified")["event_type"] = "task.failed"
    assert assess(snap, events=events).classification == UNESTABLISHED


def test_canonical_failed_mission_is_failed():
    snap = snapshot(status="failed", task_status={"task-1": "failed"})
    assert assess(snap).classification == FAILED


def test_partial_task_failure_is_degraded():
    snap = snapshot(status="partial", task_status={"task-1": "failed"})
    assert assess(snap).classification == DEGRADED


def test_partial_failure_preserves_successful_result_references():
    snap = snapshot(
        status="partial",
        task_ids=("task-1", "task-2"),
        task_status={"task-1": "verified", "task-2": "failed"},
        state_overrides={
            "task_results": {
                "task-1": {
                    "engine_id": "engine-a",
                    "capability": "research",
                    "summary": "Verified contribution retained",
                    "completed_at": "2026-11-30T00:00:01+00:00",
                }
            }
        },
    )
    events = verified_events(snap)
    completed = next(
        event for event in events
        if event["task_id"] == "task-1" and event["event_type"] == "task.completed"
    )
    completed["payload"]["summary"] = "Verified contribution retained"
    result = assess(snap, events=events)
    assert result.classification == DEGRADED
    assert result.preserved_result_task_ids == ("task-1",)


def test_incomplete_work_is_degraded():
    snap = snapshot(status="running", task_status={"task-1": "executing"})
    assert assess(snap).classification == DEGRADED


def test_unknown_recovery_overrides_optimistic_completion():
    snap = snapshot()
    recovery = recovery_assessment(snap, "outcome_unknown", reason="adapter_timeout")
    result = assess(snap, task_recovery_assessments=[recovery])
    assert result.classification == UNESTABLISHED
    assert result.automatic_retry_permitted is False


def test_completed_response_lost_requires_review_not_retry():
    snap = snapshot(status="partial", task_status={"task-1": "completed"})
    events = verified_events(snap)
    start = next(event for event in events if event["event_type"] == "task.started")
    completed = next(event for event in events if event["event_type"] == "task.completed")
    # Runtime task.completed records bind through idempotency_key/correlation_id;
    # attempt_id is present on task.started, not repeated in this payload.
    assert "attempt_id" not in completed["payload"]
    recovery = recovery_assessment(
        snap,
        "completed_response_lost",
        attempt_key="attempt-task-1",
        evidence_event_ids=(start["event_id"], completed["event_id"]),
    )
    result = assess(snap, events=events, task_recovery_assessments=[recovery])
    assert result.classification == DEGRADED
    assert result.automatic_retry_permitted is False


def test_recovery_scope_mismatch_is_unestablished():
    snap = snapshot()
    recovery = recovery_assessment(snap, "outcome_unknown", workspace_id="other")
    assert assess(snap, task_recovery_assessments=[recovery]).classification == UNESTABLISHED


def test_recovery_assessment_for_task_outside_mission_is_unestablished():
    snap = snapshot()
    recovery = recovery_assessment(snap, "outcome_unknown", task_id="task-outside")
    assert assess(snap, task_recovery_assessments=[recovery]).classification == UNESTABLISHED


def test_recovery_evidence_must_belong_to_current_task_timeline():
    snap = snapshot(status="running", task_status={"task-1": "executing"})
    recovery = recovery_assessment(
        snap,
        "not_stale",
        attempt_key="attempt-task-1",
        evidence_event_ids=("event-from-another-version",),
    )
    assert assess(snap, task_recovery_assessments=[recovery]).classification == UNESTABLISHED


def test_not_started_assessment_is_only_consistent_with_approved_task():
    snap = snapshot(status="running", task_status={"task-1": "approved"})
    recovery = recovery_assessment(snap, "not_started", evidence_event_ids=())
    result = assess(snap, task_recovery_assessments=[recovery])
    assert result.classification == DEGRADED
    assert result.automatic_retry_permitted is False


def test_not_started_assessment_conflicting_with_executing_task_is_unestablished():
    snap = snapshot(status="running", task_status={"task-1": "executing"})
    recovery = recovery_assessment(snap, "not_started", evidence_event_ids=())
    assert assess(snap, task_recovery_assessments=[recovery]).classification == UNESTABLISHED


def test_not_stale_assessment_is_bound_to_start_event_and_attempt():
    snap = snapshot(status="running", task_status={"task-1": "executing"})
    events = verified_events(snap)
    started = next(event for event in events if event["event_type"] == "task.started")
    recovery = recovery_assessment(
        snap,
        "not_stale",
        attempt_key="attempt-task-1",
        evidence_event_ids=(started["event_id"],),
    )
    result = assess(snap, events=events, task_recovery_assessments=[recovery])
    assert result.classification == DEGRADED
    assert result.automatic_retry_permitted is False


def test_failed_reconsiderable_requires_authoritative_no_side_effects_proof():
    snap = snapshot(status="partial", task_status={"task-1": "failed"})
    events = verified_events(snap)
    started = next(event for event in events if event["event_type"] == "task.started")
    failed = next(event for event in events if event["event_type"] == "task.failed")
    failed["actor_type"] = "system"
    failed["actor_id"] = "director_recovery_reconciler"
    failed["payload"] = {
        "attempt_id": "attempt-task-1",
        "no_side_effects_confirmed": True,
        "no_side_effects_evidence_ref": "evidence://failure/no-side-effects",
    }
    recovery = recovery_assessment(
        snap,
        "failed_reconsiderable",
        attempt_key="attempt-task-1",
        evidence_event_ids=(started["event_id"], failed["event_id"]),
    )
    result = assess(snap, events=events, task_recovery_assessments=[recovery])
    assert result.classification == DEGRADED
    assert result.automatic_retry_permitted is False


def test_failed_reconsiderable_without_no_side_effects_proof_is_unestablished():
    snap = snapshot(status="partial", task_status={"task-1": "failed"})
    events = verified_events(snap)
    started = next(event for event in events if event["event_type"] == "task.started")
    failed = next(event for event in events if event["event_type"] == "task.failed")
    recovery = recovery_assessment(
        snap,
        "failed_reconsiderable",
        attempt_key="attempt-task-1",
        evidence_event_ids=(started["event_id"], failed["event_id"]),
    )
    assert assess(
        snap, events=events, task_recovery_assessments=[recovery]
    ).classification == UNESTABLISHED


@pytest.mark.parametrize("reason", ["adapter_timeout", "lease_expired", "local_cancel_requested"])
def test_timeout_lease_expiry_and_cancellation_never_enable_retry(reason):
    snap = snapshot()
    recovery = recovery_assessment(snap, "outcome_unknown", reason=reason)
    result = assess(snap, task_recovery_assessments=[recovery])
    assert result.classification == UNESTABLISHED
    assert result.automatic_retry_permitted is False




def test_verified_task_without_verification_reference_or_evidence_is_unestablished():
    snap = snapshot()
    events = verified_events(snap)
    verified = next(event for event in events if event["event_type"] == "task.verified")
    verified["payload"] = {"note": "verification event without evidence"}
    verified["evidence_refs"] = []
    assert assess(snap, events=events).classification == UNESTABLISHED


def test_verified_task_with_wrong_verification_actor_is_unestablished():
    snap = snapshot()
    events = verified_events(snap)
    verified = next(event for event in events if event["event_type"] == "task.verified")
    verified["actor_type"] = "engine"
    verified["actor_id"] = "engine-a"
    assert assess(snap, events=events).classification == UNESTABLISHED




def test_verified_task_handoff_assignment_can_use_authorized_actor_identity():
    snap = snapshot()
    events = verified_events(snap)
    assignment = next(event for event in events if event["event_type"] == "task.assigned")
    assignment["event_type"] = "task.handoff.accepted"
    assignment["actor_type"] = "engine"
    assignment["actor_id"] = "engine-a"
    assignment["payload"] = {}
    assert assess(snap, events=events).classification == HEALTHY

def test_verified_task_completion_actor_must_match_assigned_engine():
    snap = snapshot()
    events = verified_events(snap)
    completed = next(event for event in events if event["event_type"] == "task.completed")
    completed["actor_id"] = "engine-b"
    assert assess(snap, events=events).classification == UNESTABLISHED

def test_verified_task_completion_must_match_started_attempt_and_engine():
    snap = snapshot()
    events = verified_events(snap)
    completed = next(event for event in events if event["event_type"] == "task.completed")
    completed["idempotency_key"] = "different-attempt:completed"
    assert assess(snap, events=events).classification == UNESTABLISHED


def test_verified_task_requires_assignment_approval_start_completion_and_verification():
    snap = snapshot()
    events = verified_events(snap)
    missing = next(event for event in events if event["event_type"] == "task.approved")
    events[events.index(missing)] = {
        **missing,
        "event_id": "replacement-mission-observation",
        "event_type": "mission.observed",
        "task_id": None,
        "payload": {},
    }
    assert assess(snap, events=events).classification == UNESTABLISHED


def test_running_partial_worker_wave_with_authoritative_non_dispatch_is_degraded():
    snap = snapshot()
    wave = worker_wave(
        snap,
        status="running",
        agent_statuses=("completed", "reserved"),
    )
    result = assess(
        snap,
        worker_waves=[wave],
        worker_wave_assessments=[wave_assessment(wave, "partial_not_dispatched")],
    )
    assert result.classification == DEGRADED
    assert result.automatic_retry_permitted is False


def test_running_partial_worker_wave_without_recovery_assessment_is_unestablished():
    snap = snapshot()
    wave = worker_wave(
        snap,
        status="running",
        agent_statuses=("completed", "reserved"),
    )
    assert assess(snap, worker_waves=[wave]).classification == UNESTABLISHED


def test_completed_response_lost_rejects_conflicting_optional_attempt_payload():
    snap = snapshot(status="partial", task_status={"task-1": "completed"})
    events = verified_events(snap)
    started = next(event for event in events if event["event_type"] == "task.started")
    completed = next(event for event in events if event["event_type"] == "task.completed")
    completed["payload"]["attempt_id"] = "different-attempt"
    recovery = recovery_assessment(
        snap,
        "completed_response_lost",
        attempt_key="attempt-task-1",
        evidence_event_ids=(started["event_id"], completed["event_id"]),
    )
    assert assess(
        snap, events=events, task_recovery_assessments=[recovery]
    ).classification == UNESTABLISHED

def test_worker_wave_unknown_overrides_completed_mission():
    snap = snapshot()
    wave = worker_wave(
        snap,
        status="needs_reconciliation",
        agent_statuses=("outcome_unknown",),
    )
    result = assess(
        snap,
        worker_waves=[wave],
        worker_wave_assessments=[wave_assessment(wave, "outcome_unknown")],
    )
    assert result.classification == UNESTABLISHED
    assert result.automatic_retry_permitted is False


def test_worker_wave_partial_failure_degrades_completed_mission():
    snap = snapshot()
    wave = worker_wave(snap, status="partial", agent_statuses=("failed",))
    assert assess(snap, worker_waves=[wave]).classification == DEGRADED


def test_worker_wave_missing_agent_rows_is_unestablished():
    snap = snapshot()
    wave = worker_wave(snap, status="failed", agent_statuses=("failed",))
    wave["agents"] = []
    assert assess(snap, worker_waves=[wave]).classification == UNESTABLISHED


def test_worker_wave_cross_workspace_is_unestablished():
    snap = snapshot()
    wave = worker_wave(snap, status="completed", agent_statuses=("completed",), workspace_id="other")
    assert assess(snap, worker_waves=[wave]).classification == UNESTABLISHED


def test_worker_wave_unknown_agent_status_is_unestablished():
    snap = snapshot()
    wave = worker_wave(snap, status="completed", agent_statuses=("mystery",))
    assert assess(snap, worker_waves=[wave]).classification == UNESTABLISHED


def test_worker_wave_agent_mission_mismatch_is_unestablished():
    snap = snapshot()
    wave = worker_wave(snap, status="completed", agent_statuses=("completed",))
    wave["agents"][0]["mission_id"] = "another-mission"
    assert assess(snap, worker_waves=[wave]).classification == UNESTABLISHED


def test_cancel_requested_worker_wave_is_uncertain():
    snap = snapshot()
    wave = worker_wave(snap, status="cancel_requested", agent_statuses=("reserved",))
    assert assess(snap, worker_waves=[wave]).classification == UNESTABLISHED


def test_worker_wave_assessment_requires_known_classification():
    snap = snapshot()
    wave = worker_wave(snap, status="needs_reconciliation", agent_statuses=("reserved",))
    assessment = wave_assessment(wave, "")
    assert assess(
        snap, worker_waves=[wave], worker_wave_assessments=[assessment]
    ).classification == UNESTABLISHED


def test_worker_wave_assessment_cannot_grant_retry_authority():
    snap = snapshot()
    wave = worker_wave(snap, status="needs_reconciliation", agent_statuses=("reserved",))
    assessment = wave_assessment(wave, "not_dispatched")
    assessment["automatic_retry_permitted"] = True
    assert assess(
        snap, worker_waves=[wave], worker_wave_assessments=[assessment]
    ).classification == UNESTABLISHED


def test_not_dispatched_worker_wave_is_degraded_not_retryable():
    snap = snapshot()
    wave = worker_wave(snap, status="needs_reconciliation", agent_statuses=("reserved",))
    result = assess(
        snap,
        worker_waves=[wave],
        worker_wave_assessments=[wave_assessment(wave, "not_dispatched")],
    )
    assert result.classification == DEGRADED
    assert result.automatic_retry_permitted is False


def test_not_dispatched_assessment_conflicting_with_agent_state_is_unestablished():
    snap = snapshot()
    wave = worker_wave(snap, status="needs_reconciliation", agent_statuses=("completed",))
    assessment = wave_assessment(wave, "not_dispatched")
    assert assess(
        snap, worker_waves=[wave], worker_wave_assessments=[assessment]
    ).classification == UNESTABLISHED


def test_review_required_worker_wave_is_unestablished():
    snap = snapshot()
    wave = worker_wave(snap, status="needs_reconciliation", agent_statuses=("completed",))
    result = assess(
        snap,
        worker_waves=[wave],
        worker_wave_assessments=[wave_assessment(wave, "review_required")],
    )
    assert result.classification == UNESTABLISHED


@pytest.mark.parametrize("observation", [
    {"kind": "approval", "status": "expired"},
    {"kind": "approval", "status": "revoked"},
    {"kind": "cancellation", "status": "uncertain"},
    {"kind": "authorization", "status": "missing"},
    {"kind": "missing_authorization", "status": "present"},
    {"kind": "cancellation_uncertain", "status": "pending"},
])
def test_governance_uncertainty_overrides_success(observation):
    snap = snapshot()
    scoped = {
        "mission_id": snap.mission_id,
        "scope_type": snap.scope_type,
        "workspace_id": snap.workspace_id,
        **observation,
    }
    assert assess(snap, governance_observations=[scoped]).classification == UNESTABLISHED


def test_unrecognized_governance_observation_fails_closed():
    snap = snapshot()
    scoped = {
        "mission_id": snap.mission_id,
        "scope_type": snap.scope_type,
        "workspace_id": snap.workspace_id,
        "kind": "approval",
        "status": "maybe",
    }
    assert assess(snap, governance_observations=[scoped]).classification == UNESTABLISHED


def test_positive_approval_observation_does_not_grant_authority():
    snap = snapshot()
    scoped = {
        "mission_id": snap.mission_id,
        "scope_type": snap.scope_type,
        "workspace_id": snap.workspace_id,
        "kind": "approval",
        "status": "approved",
    }
    result = assess(snap, governance_observations=[scoped])
    assert result.classification == HEALTHY
    assert result.execution_authority_granted is False
    assert result.automatic_retry_permitted is False


def test_pending_collaboration_prevents_healthy():
    snap = snapshot(state_overrides={
        "pending_questions": {"question-1": {"status": "pending"}}
    })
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
    assert assess(snap, governance_observations=[{"kind": "approval", "status": "approved"}]).classification == UNESTABLISHED


def test_unscoped_worker_wave_assessment_is_unestablished():
    snap = snapshot()
    wave = worker_wave(snap, status="needs_reconciliation", agent_statuses=("reserved",))
    assessment = wave_assessment(wave, "not_dispatched")
    assessment.pop("mission_id")
    assert assess(
        snap, worker_waves=[wave], worker_wave_assessments=[assessment]
    ).classification == UNESTABLISHED


def test_terminal_agent_failure_prevents_healthy():
    snap = snapshot(state_overrides={
        "agents": {"agent-1": {"task_id": "task-1", "status": "failed"}}
    })
    assert assess(snap).classification == DEGRADED


def test_missing_canonical_agent_task_identity_is_unestablished():
    snap = snapshot(state_overrides={
        "agents": {"agent-1": {"status": "completed"}}
    })
    assert assess(snap).classification == UNESTABLISHED


def test_completed_mission_missing_collaboration_observation_is_unestablished():
    snap = snapshot(state_overrides={"pending_questions": None})
    assert assess(snap).classification == UNESTABLISHED


def test_agent_outcome_unknown_is_unknown_evidence_not_a_corrupt_snapshot():
    # ``outcome_unknown`` is a durable mission-agent lifecycle state written by
    # the runtime when an adapter outcome cannot be proven. It must classify as
    # unknown evidence, never as an invalid canonical snapshot.
    snap = snapshot(state_overrides={
        "agents": {"agent-1": {"task_id": "task-1", "status": "outcome_unknown"}}
    })
    result = assess(snap)
    assert result.classification == UNESTABLISHED
    assert "mission_agent_execution_outcome_unknown" in result.reason_codes
    assert "canonical_mission_agent_identity_or_status_invalid" not in result.reason_codes


def test_unrecognized_mission_agent_status_is_still_unestablished():
    snap = snapshot(state_overrides={
        "agents": {"agent-1": {"task_id": "task-1", "status": "dispatching"}}
    })
    result = assess(snap)
    assert result.classification == UNESTABLISHED
    assert "canonical_mission_agent_identity_or_status_invalid" in result.reason_codes
