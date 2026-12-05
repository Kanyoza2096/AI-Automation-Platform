"""Read-only, version-bound health projection for Director missions.

This module derives an advisory view from the canonical mission snapshot and
explicitly supplied evidence. It does not read stores, mutate state, or grant
execution/recovery authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .recovery import RecoveryAssessment
from .state_machine import MissionRuntimeSnapshot


HEALTHY = "HEALTHY"
DEGRADED = "DEGRADED"
FAILED = "FAILED"
UNESTABLISHED = "UNESTABLISHED"

_UNKNOWN_RECOVERY = {"outcome_unknown", "unknown", "inconsistent"}
_INCOMPLETE_RECOVERY = {
    "not_started",
    "not_stale",
    "completed_response_lost",
    "failed_reconsiderable",
    "partial_not_dispatched",
    "not_dispatched",
    "review_required",
}
_ACTIVE_AGENT_STATES = {"spawned", "running", "dispatching"}


@dataclass(frozen=True)
class MissionHealthAssessment:
    """Immutable assessment tied to one canonical mission version."""

    classification: str
    mission_id: str
    scope_type: str
    workspace_id: str | None
    mission_version: int
    reason_codes: tuple[str, ...]
    evidence_event_ids: tuple[str, ...]
    task_counts: tuple[tuple[str, int], ...]
    read_only: bool = True
    automatic_retry_permitted: bool = False
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "mission_id": self.mission_id,
            "scope_type": self.scope_type,
            "workspace_id": self.workspace_id,
            "mission_version": int(self.mission_version),
            "reason_codes": list(self.reason_codes),
            "evidence_event_ids": list(self.evidence_event_ids),
            "task_counts": {key: int(value) for key, value in self.task_counts},
            "read_only": bool(self.read_only),
            "automatic_retry_permitted": bool(self.automatic_retry_permitted),
            "execution_authority_granted": bool(self.execution_authority_granted),
        }


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _assessment_value(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _counts(statuses: Mapping[str, Any]) -> tuple[tuple[str, int], ...]:
    counts: dict[str, int] = {}
    for value in statuses.values():
        key = _text(value) or "unknown"
        counts[key] = counts.get(key, 0) + 1
    return tuple(sorted(counts.items()))


def assess_mission_health(
    snapshot: MissionRuntimeSnapshot,
    *,
    expected_version: int,
    events: Sequence[Mapping[str, Any]],
    history_complete: bool,
    worker_waves: Sequence[Mapping[str, Any]] = (),
    worker_wave_assessments: Sequence[Mapping[str, Any]] = (),
    task_recovery_assessments: Sequence[RecoveryAssessment | Mapping[str, Any]] = (),
    governance_observations: Sequence[Mapping[str, Any]] = (),
) -> MissionHealthAssessment:
    """Project health from a version-bound canonical snapshot.

    The caller must pass the version it intended to assess and set
    history_complete only when the supplied event history is known complete.
    Supplemental evidence is accepted only for the exact mission/workspace
    scope. Unknown or contradictory evidence takes precedence over success.

    This function is pure: no store access, event writes, retries, replays,
    cancellation, admission, approval, or execution occur here.
    """
    reasons: list[str] = []
    evidence_ids: list[str] = []
    state = _mapping(getattr(snapshot, "state_snapshot", None))
    mission_id = _text(getattr(snapshot, "mission_id", None))
    scope_type = _text(getattr(snapshot, "scope_type", None))
    workspace_id = getattr(snapshot, "workspace_id", None)
    version = getattr(snapshot, "version", None)
    mission_status = _text(getattr(snapshot, "status", None)).lower()
    task_ids = tuple(_text(item) for item in (getattr(snapshot, "task_ids", ()) or ()))
    task_ids = tuple(item for item in task_ids if item)
    degraded_evidence = False
    unknown_evidence = False

    def result(classification: str) -> MissionHealthAssessment:
        return MissionHealthAssessment(
            classification=classification,
            mission_id=mission_id,
            scope_type=scope_type,
            workspace_id=workspace_id,
            mission_version=version if isinstance(version, int) and not isinstance(version, bool) else -1,
            reason_codes=tuple(dict.fromkeys(reasons)),
            evidence_event_ids=tuple(dict.fromkeys(item for item in evidence_ids if item)),
            task_counts=_counts(_mapping(state.get("task_status"))),
        )

    if (
        not mission_id
        or scope_type not in {"workspace", "platform"}
        or (scope_type == "workspace" and not _text(workspace_id))
        or (scope_type == "platform" and workspace_id is not None)
        or isinstance(version, bool)
        or not isinstance(version, int)
        or version < 0
        or isinstance(expected_version, bool)
        or not isinstance(expected_version, int)
        or expected_version != version
    ):
        reasons.append("canonical_snapshot_identity_or_version_invalid")
        return result(UNESTABLISHED)

    if not task_ids:
        reasons.append("mission_has_no_canonical_tasks")
        return result(UNESTABLISHED)
    if len(set(task_ids)) != len(task_ids):
        reasons.append("canonical_task_identity_duplicated")
        return result(UNESTABLISHED)

    task_status = _mapping(state.get("task_status"))
    assignments = _mapping(state.get("task_assignments"))
    task_results = _mapping(state.get("task_results"))
    if any(task_id not in task_status for task_id in task_ids):
        reasons.append("canonical_task_status_missing")
        return result(UNESTABLISHED)

    if not history_complete:
        reasons.append("mission_event_history_incomplete_or_truncated")
        return result(UNESTABLISHED)
    seen_event_ids: dict[str, Mapping[str, Any]] = {}
    for event in events:
        if not isinstance(event, Mapping):
            reasons.append("mission_event_record_malformed")
            return result(UNESTABLISHED)
        if (
            event.get("mission_id") != mission_id
            or event.get("scope_type") != scope_type
            or event.get("workspace_id") != workspace_id
        ):
            reasons.append("mission_event_scope_or_identity_mismatch")
            return result(UNESTABLISHED)
        event_id = _text(event.get("event_id") or event.get("id"))
        if event_id:
            previous = seen_event_ids.get(event_id)
            if previous is not None and dict(previous) != dict(event):
                reasons.append("mission_event_identity_conflict")
                return result(UNESTABLISHED)
            seen_event_ids[event_id] = event
            evidence_ids.append(event_id)

    statuses = {task_id: _text(task_status.get(task_id)).lower() for task_id in task_ids}
    allowed_task_statuses = {
        "approval_required", "approved", "executing", "completed",
        "verified", "failed", "blocked", "cancelled",
    }
    if any(status not in allowed_task_statuses for status in statuses.values()):
        reasons.append("canonical_task_status_unrecognized")
        return result(UNESTABLISHED)

    # A terminal event that conflicts with the canonical task status is not
    # silently resolved by preferring whichever source looks more optimistic.
    latest_terminal_by_task: dict[str, Mapping[str, Any]] = {}
    for event in events:
        task_id = _text(event.get("task_id"))
        event_type = _text(event.get("event_type"))
        if task_id in statuses and event_type in {
            "task.completed", "task.failed", "task.blocked", "task.verified",
            "task.advisory.verified", "task.cancelled"
        }:
            latest = latest_terminal_by_task.get(task_id)
            current_sequence = event.get("sequence_number")
            latest_sequence = latest.get("sequence_number") if latest else None
            if latest is None or (
                isinstance(current_sequence, int)
                and not isinstance(current_sequence, bool)
                and (not isinstance(latest_sequence, int) or current_sequence > latest_sequence)
            ):
                latest_terminal_by_task[task_id] = event

    expected_terminal_events = {
        "completed": {"task.completed"},
        "verified": {"task.verified", "task.advisory.verified"},
        "failed": {"task.failed"},
        "blocked": {"task.blocked"},
        "cancelled": {"task.cancelled"},
    }
    for task_id, terminal in latest_terminal_by_task.items():
        expected_events = expected_terminal_events.get(statuses[task_id])
        if expected_events and terminal.get("event_type") not in expected_events:
            reasons.append("canonical_task_status_conflicts_with_terminal_event")
            return result(UNESTABLISHED)

    all_verified = all(status == "verified" for status in statuses.values())
    if mission_status == "completed" and not all_verified:
        reasons.append("completed_mission_has_unverified_canonical_tasks")
        return result(UNESTABLISHED)

    verified_event_tasks = {
        _text(event.get("task_id"))
        for event in events
        if event.get("event_type") in {"task.verified", "task.advisory.verified"}
        and _text(event.get("task_id"))
        and _text(event.get("event_id") or event.get("id"))
    }
    advisory_verified_tasks = {
        _text(event.get("task_id"))
        for event in events
        if event.get("event_type") == "task.advisory.verified"
        and _text(event.get("task_id"))
        and _text(event.get("event_id") or event.get("id"))
    }
    for task_id in advisory_verified_tasks:
        task_result = _mapping(task_results.get(task_id))
        if (
            task_result.get("advisory") is not True
            or _text(task_result.get("authority")) != "none"
            or _text(task_result.get("verification_provenance")) != "operator_attested_advisory"
        ):
            reasons.append("advisory_verification_missing_authority_boundary")
            return result(UNESTABLISHED)
    if all_verified:
        for task_id in task_ids:
            assignment = _mapping(assignments.get(task_id))
            task_result = _mapping(task_results.get(task_id))
            if (
                not _text(assignment.get("engine_id"))
                or not _text(assignment.get("capability"))
                or not _text(task_result.get("summary"))
                or not _text(task_result.get("engine_id"))
                or not _text(task_result.get("capability"))
            ):
                reasons.append("verified_task_missing_assignment_or_result_evidence")
                return result(UNESTABLISHED)
        if any(task_id not in verified_event_tasks for task_id in task_ids):
            reasons.append("verified_task_event_evidence_missing")
            return result(UNESTABLISHED)

    for assessment in task_recovery_assessments:
        if (
            _assessment_value(assessment, "mission_id") != mission_id
            or _assessment_value(assessment, "workspace_id") != workspace_id
        ):
            reasons.append("task_recovery_assessment_scope_mismatch")
            return result(UNESTABLISHED)
        classification = _text(_assessment_value(assessment, "classification")).lower()
        if classification in _UNKNOWN_RECOVERY:
            unknown_evidence = True
            reasons.append("task_recovery_outcome_unknown")
        elif classification in _INCOMPLETE_RECOVERY:
            degraded_evidence = True
            reasons.append("task_recovery_requires_review_or_reconciliation")
        else:
            unknown_evidence = True
            reasons.append("task_recovery_classification_unrecognized")

    wave_by_id = {
        _text(wave.get("wave_id")): wave
        for wave in worker_waves
        if isinstance(wave, Mapping) and _text(wave.get("wave_id"))
    }
    for assessment in worker_wave_assessments:
        if not isinstance(assessment, Mapping):
            reasons.append("worker_wave_assessment_malformed")
            return result(UNESTABLISHED)
        wave_id = _text(assessment.get("wave_id"))
        wave = wave_by_id.get(wave_id)
        if (
            not wave_id
            or wave is None
            or wave.get("mission_id") != mission_id
            or wave.get("workspace_id") != workspace_id
            or assessment.get("mission_id") != mission_id
            or assessment.get("workspace_id") != workspace_id
        ):
            reasons.append("worker_wave_assessment_scope_or_identity_mismatch")
            return result(UNESTABLISHED)
        classification = _text(assessment.get("recovery_classification")).lower()
        if classification == "outcome_unknown":
            unknown_evidence = True
            reasons.append("worker_wave_outcome_unknown")
        elif classification in {"partial_not_dispatched", "not_dispatched", "review_required"}:
            degraded_evidence = True
            reasons.append("worker_wave_requires_review")
        elif classification:
            unknown_evidence = True
            reasons.append("worker_wave_classification_unrecognized")

    for wave in worker_waves:
        if not isinstance(wave, Mapping):
            reasons.append("worker_wave_record_malformed")
            return result(UNESTABLISHED)
        if wave.get("mission_id") != mission_id or wave.get("workspace_id") != workspace_id:
            reasons.append("worker_wave_scope_mismatch")
            return result(UNESTABLISHED)
        wave_status = _text(wave.get("status")).lower()
        if wave_status in {"running", "admitted", "cancel_requested", "needs_reconciliation"}:
            degraded_evidence = True
            reasons.append("worker_wave_not_terminal")
        agents = wave.get("agents")
        if isinstance(agents, Sequence) and not isinstance(agents, (str, bytes)):
            for agent in agents:
                agent_status = _text(_mapping(agent).get("status")).lower()
                if agent_status in {"running", "dispatching", "outcome_unknown"}:
                    unknown_evidence = True
                    reasons.append("worker_wave_agent_outcome_unknown")
                elif agent_status == "reserved":
                    degraded_evidence = True
                    reasons.append("worker_wave_agent_not_dispatched")
                elif agent_status in {"failed", "terminated"}:
                    degraded_evidence = True
                    reasons.append("worker_wave_partial_failure")

    # The canonical mission agent map is also part of the snapshot evidence.
    for agent in _mapping(state.get("agents")).values():
        agent_status = _text(_mapping(agent).get("status")).lower()
        if agent_status in {"failed", "terminated"}:
            degraded_evidence = True
            reasons.append("mission_agent_terminal_failure")
        elif agent_status in {"running", "dispatching"}:
            unknown_evidence = True
            reasons.append("mission_agent_execution_outcome_unknown")
        elif agent_status and agent_status not in {"spawned", "completed"}:
            unknown_evidence = True
            reasons.append("mission_agent_status_unrecognized")

    for observation in governance_observations:
        if not isinstance(observation, Mapping):
            reasons.append("governance_observation_malformed")
            return result(UNESTABLISHED)
        if (
            observation.get("mission_id") != mission_id
            or observation.get("workspace_id") != workspace_id
        ):
            reasons.append("governance_observation_scope_mismatch")
            return result(UNESTABLISHED)
        status = _text(observation.get("status") or observation.get("outcome")).lower()
        kind = _text(observation.get("kind") or observation.get("type")).lower()
        if status in {"unknown", "uncertain", "expired", "revoked", "outcome_unknown"} or kind in {
            "cancellation_uncertain", "approval_expired", "approval_revoked"
        }:
            unknown_evidence = True
            reasons.append("governance_or_cancellation_authority_uncertain")

    if unknown_evidence:
        return result(UNESTABLISHED)

    if mission_status == "failed":
        reasons.append("canonical_mission_failed")
        return result(FAILED)

    if mission_status in {"completed", "running", "awaiting_review"} and all_verified:
        if (
            _mapping(state.get("pending_handoffs"))
            or _mapping(state.get("pending_questions"))
            or bool(state.get("unresolved_disagreements"))
        ):
            reasons.append("mission_has_unresolved_collaboration")
            return result(UNESTABLISHED)
        active_agents = [
            agent for agent in _mapping(state.get("agents")).values()
            if _text(_mapping(agent).get("status")).lower() in _ACTIVE_AGENT_STATES
        ]
        if active_agents:
            reasons.append("completed_mission_has_active_agents")
            return result(UNESTABLISHED)
        if degraded_evidence:
            reasons.append("mission_has_recovery_or_worker_wave_review_items")
            return result(DEGRADED)
        reasons.append("all_tasks_verified_with_complete_scoped_evidence")
        return result(HEALTHY)

    if any(status in {"failed", "blocked", "cancelled"} for status in statuses.values()):
        reasons.append("mission_contains_partial_task_failure")
        return result(DEGRADED)
    if degraded_evidence or any(status != "verified" for status in statuses.values()):
        reasons.append("mission_work_incomplete_or_awaiting_review")
        return result(DEGRADED)
    if mission_status in {"partial", "cancelled", "needs_reconciliation", "awaiting_review"}:
        reasons.append("mission_not_fully_healthy")
        return result(DEGRADED)

    reasons.append("mission_health_not_established_by_supported_terminal_state")
    return result(UNESTABLISHED)
