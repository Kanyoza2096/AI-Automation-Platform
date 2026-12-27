"""Read-only, version-bound health projection for Director missions.

This module derives an advisory view from the canonical mission snapshot and
explicitly supplied evidence. It does not read stores, mutate state, or grant
execution/recovery authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..evidence_verification import (
    VERIFICATION_PROVENANCE_INDEPENDENT,
    VERIFICATION_PROVENANCE_INDEPENDENT_ADVISORY,
    VerificationContractError,
    VerificationRecord,
    verification_allows_completion,
)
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
}
_MISSION_STATUSES = {
    "admitted", "queued", "running", "awaiting_review", "paused",
    "completed", "partial", "failed", "cancelled", "needs_reconciliation",
}
_WORKER_WAVE_STATUSES = {
    "admitted", "running", "partial", "completed", "failed",
    "cancel_requested", "needs_reconciliation",
}
_WORKER_AGENT_STATUSES = {
    "reserved", "dispatching", "running", "completed", "failed",
    "outcome_unknown", "cancelled", "not_started",
}
_WORKER_WAVE_RECOVERY = {
    "outcome_unknown", "partial_not_dispatched", "not_dispatched", "review_required",
}
_GOVERNANCE_UNCERTAIN_STATUSES = {
    "unknown", "uncertain", "expired", "revoked", "outcome_unknown",
    "missing", "absent", "unauthorized", "not_authorized",
}
_GOVERNANCE_UNCERTAIN_KINDS = {
    "cancellation_uncertain", "approval_expired", "approval_revoked",
    "missing_authorization", "authorization_missing", "approval_missing",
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
    preserved_result_task_ids: tuple[str, ...] = ()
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




def _is_sequence(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def _scope_matches(
    value: Mapping[str, Any], *, mission_id: str, scope_type: str, workspace_id: str | None
) -> bool:
    supplied_scope_type = value.get("scope_type")
    return (
        value.get("mission_id") == mission_id
        and value.get("workspace_id") == workspace_id
        and (supplied_scope_type is None or supplied_scope_type == scope_type)
    )


def _event_attempt_matches(
    event: Mapping[str, Any],
    attempt_key: str,
    suffix: str,
    *,
    require_payload_attempt_id: bool = False,
) -> bool:
    """Bind an event to an attempt using its durable idempotency identity.

    The canonical task.started event carries attempt_id in its payload. The
    runtime's task.completed/task.failed events bind through the same
    attempt-specific idempotency-key suffix and correlation ID, but do not
    repeat attempt_id in their payload. If a terminal payload does include an
    attempt_id, it must agree with the start event.
    """
    payload = _mapping(event.get("payload"))
    payload_attempt_id = payload.get("attempt_id")
    payload_matches = (
        payload_attempt_id == attempt_key
        if require_payload_attempt_id
        else payload_attempt_id in (None, attempt_key)
    )
    return (
        event.get("idempotency_key") == f"{attempt_key}:{suffix}"
        and payload_matches
    )


def _verified_task_lifecycle_reason(
    task_events: Sequence[Mapping[str, Any]],
    assignment: Mapping[str, Any],
    task_result: Mapping[str, Any],
) -> str | None:
    """Return a fail-closed reason when verified task provenance is incomplete."""
    ordered = sorted(task_events, key=lambda item: item["sequence_number"])
    assignment_events = [
        item for item in ordered
        if item.get("event_type") in {
            "task.assigned", "task.reassigned", "task.handoff.accepted",
        }
    ]
    if not assignment_events:
        return "verified_task_assignment_event_missing"

    assignment_event = assignment_events[-1]
    assignment_type = _text(assignment_event.get("event_type"))
    assignment_payload = _mapping(assignment_event.get("payload"))
    engine_id = _text(assignment.get("engine_id"))
    capability = _text(assignment.get("capability"))
    if not engine_id or not capability:
        return "verified_task_canonical_assignment_missing"

    if assignment_type == "task.handoff.accepted":
        assignment_actor_valid = (
            assignment_event.get("actor_type") == "engine"
            and assignment_event.get("actor_id") == engine_id
            and (
                not _text(assignment_payload.get("engine_id"))
                or _text(assignment_payload.get("engine_id")) == engine_id
            )
        )
    else:
        assignment_actor_valid = (
            assignment_event.get("actor_type") in {"director", "system"}
            and _text(assignment_event.get("actor_id"))
            and _text(assignment_payload.get("engine_id")) == engine_id
            and _text(assignment_payload.get("capability")) == capability
        )
    if not assignment_actor_valid:
        return "verified_task_assignment_event_provenance_mismatch"

    approval_events = [
        item for item in ordered
        if item.get("event_type") == "task.approved"
        and item["sequence_number"] > assignment_event["sequence_number"]
    ]
    if not approval_events:
        return "verified_task_governed_approval_event_missing"
    approval_event = approval_events[-1]
    if (
        approval_event.get("actor_type") not in {"operator", "system"}
        or not _text(approval_event.get("actor_id"))
    ):
        return "verified_task_approval_event_provenance_invalid"

    start_events = [
        item for item in ordered
        if item.get("event_type") == "task.started"
        and item["sequence_number"] > approval_event["sequence_number"]
    ]
    if not start_events:
        return "verified_task_start_event_missing"
    start_event = start_events[-1]
    start_payload = _mapping(start_event.get("payload"))
    attempt_key = _text(start_payload.get("attempt_id"))
    if (
        not attempt_key
        or not _event_attempt_matches(
            start_event, attempt_key, "started", require_payload_attempt_id=True
        )
        or start_event.get("actor_type") not in {"operator", "director", "system"}
        or not _text(start_event.get("actor_id"))
        or _text(start_payload.get("engine_id")) != engine_id
        or _text(start_payload.get("capability")) != capability
    ):
        return "verified_task_start_attempt_or_assignment_mismatch"

    completion_events = [
        item for item in ordered
        if item.get("event_type") == "task.completed"
        and item["sequence_number"] > start_event["sequence_number"]
    ]
    if not completion_events:
        return "verified_task_completion_event_missing"
    completion_event = completion_events[-1]
    completion_payload = _mapping(completion_event.get("payload"))
    result_summary = _text(task_result.get("summary"))
    event_summary = _text(completion_payload.get("summary"))
    result_completed_at = _text(task_result.get("completed_at"))
    event_completed_at = _text(completion_payload.get("completed_at"))
    if (
        not _event_attempt_matches(completion_event, attempt_key, "completed")
        or completion_event.get("actor_type") != "engine"
        or completion_event.get("actor_id") != engine_id
        or completion_event.get("correlation_id") != start_event.get("correlation_id")
        or not result_summary
        or not event_summary
        or event_summary[:500] != result_summary
        or not result_completed_at
        or not event_completed_at
        or event_completed_at[:64] != result_completed_at
    ):
        return "verified_task_completion_attempt_actor_or_result_mismatch"

    verification_events = [
        item for item in ordered
        if item.get("event_type") == "task.verified"
        and item["sequence_number"] > completion_event["sequence_number"]
    ]
    if not verification_events:
        return "verified_task_verification_event_missing"
    verification_event = verification_events[-1]
    verification_payload = _mapping(verification_event.get("payload"))
    raw_refs = verification_event.get("evidence_refs")
    has_evidence_refs = _is_sequence(raw_refs) and any(
        isinstance(item, Mapping) and _text(item.get("ref"))
        for item in raw_refs
    )
    verification_actor_type = verification_event.get("actor_type")
    verification_actor_id = _text(verification_event.get("actor_id"))
    verification_provenance = _text(verification_payload.get("verification_provenance"))
    verification_attested_by = _text(verification_payload.get("verification_attested_by"))
    record_payload = verification_payload.get("verification_record")
    if not isinstance(record_payload, Mapping):
        return "verified_task_verification_record_missing"
    try:
        record = VerificationRecord.from_mapping(record_payload)
    except VerificationContractError:
        return "verified_task_verification_record_invalid"
    producer_id = _text(
        task_result.get("engine_id") or task_result.get("agent_id")
    )
    event_task_id = _text(verification_event.get("task_id"))
    if (
        verification_provenance != VERIFICATION_PROVENANCE_INDEPENDENT
        or not verification_allows_completion(record)
        or record.task_id != event_task_id
        or not producer_id
        or record.producer_id != producer_id
        or _text(verification_payload.get("verification_verifier_id"))
        != record.verifier_id
        or verification_payload.get("verification_independent") is not True
    ):
        return "verified_task_verification_provenance_or_evidence_missing"
    actor_valid = (
        verification_actor_type in {"director", "system"}
        or (
            verification_actor_type == "operator"
            and verification_attested_by == verification_actor_id
        )
    )
    if (
        not actor_valid
        or not verification_actor_id
        or not (_text(verification_payload.get("verification_ref")) or has_evidence_refs)
    ):
        return "verified_task_verification_provenance_or_evidence_missing"

    return None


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
    """Project health from a canonical, version-bound snapshot and scoped evidence.

    The mission event journal has no separate event-version column. Its
    sequence_number is the mission version: the append RPC inserts
    expected_version + 1 and atomically advances the aggregate to that same
    version. A complete event history must therefore contain exactly the
    contiguous sequence 1..snapshot.version.

    Worker waves are separate durable records and currently have no
    mission_version field. They are scope/identity checked, but the caller must
    obtain them from a current authoritative read. Governance observations
    remain a provisional consumer envelope until Agent E publishes a typed DTO.

    This function is pure and advisory. It never retries, replays, cancels,
    admits, approves, authorizes, or executes work.
    """
    reasons: list[str] = []
    evidence_ids: list[str] = []
    canonical_statuses: dict[str, str] = {}

    mission_id = _text(getattr(snapshot, "mission_id", None))
    scope_type = _text(getattr(snapshot, "scope_type", None))
    workspace_id = getattr(snapshot, "workspace_id", None)
    version = getattr(snapshot, "version", None)
    mission_status = _text(getattr(snapshot, "status", None)).lower()

    raw_state = getattr(snapshot, "state_snapshot", None)
    state = raw_state if isinstance(raw_state, Mapping) else {}
    raw_task_ids = getattr(snapshot, "task_ids", None)
    task_ids = tuple(_text(item) for item in raw_task_ids) if _is_sequence(raw_task_ids) else ()
    task_status = _mapping(state.get("task_status"))
    assignments = _mapping(state.get("task_assignments"))
    task_results = _mapping(state.get("task_results"))

    def result(classification: str) -> MissionHealthAssessment:
        preserved = []
        for task_id in task_ids:
            task_result = _mapping(task_results.get(task_id))
            assignment = _mapping(assignments.get(task_id))
            if (
                _text(task_result.get("summary"))
                and _text(task_result.get("engine_id"))
                and _text(task_result.get("capability"))
                and task_result.get("engine_id") == assignment.get("engine_id")
                and task_result.get("capability") == assignment.get("capability")
            ):
                preserved.append(task_id)
        count_source = canonical_statuses or task_status
        return MissionHealthAssessment(
            classification=classification,
            mission_id=mission_id,
            scope_type=scope_type,
            workspace_id=workspace_id,
            mission_version=version if isinstance(version, int) and not isinstance(version, bool) else -1,
            reason_codes=tuple(dict.fromkeys(reasons)),
            evidence_event_ids=tuple(dict.fromkeys(item for item in evidence_ids if item)),
            task_counts=_counts(count_source),
            preserved_result_task_ids=tuple(preserved),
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
        or mission_status not in _MISSION_STATUSES
        or not isinstance(raw_state, Mapping)
    ):
        reasons.append("canonical_snapshot_identity_or_version_invalid")
        return result(UNESTABLISHED)

    if (
        not _is_sequence(raw_task_ids)
        or not task_ids
        or any(not isinstance(item, str) or not item.strip() or item != item.strip() for item in raw_task_ids)
        or any(not item for item in task_ids)
        or len(set(task_ids)) != len(task_ids)
    ):
        reasons.append("canonical_task_identity_missing_or_duplicated")
        return result(UNESTABLISHED)

    state_task_ids = state.get("task_ids")
    if (
        not _is_sequence(state_task_ids)
        or any(not isinstance(item, str) or not item.strip() for item in state_task_ids)
        or len(set(state_task_ids)) != len(state_task_ids)
        or set(state_task_ids) != set(task_ids)
    ):
        reasons.append("canonical_snapshot_task_id_set_mismatch")
        return result(UNESTABLISHED)

    if not isinstance(state.get("task_status"), Mapping):
        reasons.append("canonical_task_status_map_malformed")
        return result(UNESTABLISHED)
    if set(task_status) != set(task_ids):
        reasons.append("canonical_task_status_missing_or_out_of_scope")
        return result(UNESTABLISHED)

    allowed_task_statuses = {
        "approval_required", "approved", "executing", "completed",
        "verified", "failed", "blocked", "cancelled",
        "review_required", "revision_requested",
    }
    canonical_statuses = {
        task_id: _text(task_status.get(task_id)).lower()
        for task_id in task_ids
    }
    if any(status not in allowed_task_statuses for status in canonical_statuses.values()):
        reasons.append("canonical_task_status_unrecognized")
        return result(UNESTABLISHED)

    if history_complete is not True or not _is_sequence(events):
        reasons.append("mission_event_history_incomplete_or_truncated")
        return result(UNESTABLISHED)
    if len(events) != version:
        reasons.append("mission_event_history_does_not_cover_snapshot_version")
        return result(UNESTABLISHED)

    event_by_id: dict[str, Mapping[str, Any]] = {}
    event_by_sequence: dict[int, Mapping[str, Any]] = {}
    events_by_task: dict[str, list[Mapping[str, Any]]] = {task_id: [] for task_id in task_ids}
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

        event_id = _text(event.get("event_id"))
        sequence_number = event.get("sequence_number")
        event_type = _text(event.get("event_type"))
        if (
            not event_id
            or isinstance(sequence_number, bool)
            or not isinstance(sequence_number, int)
            or sequence_number < 1
            or sequence_number > version
            or not event_type
        ):
            reasons.append("mission_event_identity_sequence_or_type_invalid")
            return result(UNESTABLISHED)
        if event_id in event_by_id or sequence_number in event_by_sequence:
            reasons.append("mission_event_identity_or_sequence_duplicated")
            return result(UNESTABLISHED)

        raw_event_task_id = event.get("task_id")
        event_task_id = _text(raw_event_task_id) if raw_event_task_id is not None else ""
        if raw_event_task_id is not None and (
            not event_task_id or event_task_id not in canonical_statuses
        ):
            reasons.append("mission_event_task_scope_mismatch")
            return result(UNESTABLISHED)
        if event_type.startswith("task.") and not event_task_id:
            reasons.append("mission_task_event_missing_task_identity")
            return result(UNESTABLISHED)

        event_by_id[event_id] = event
        event_by_sequence[sequence_number] = event
        evidence_ids.append(event_id)
        if event_task_id:
            events_by_task[event_task_id].append(event)

    if sorted(event_by_sequence) != list(range(1, version + 1)):
        reasons.append("mission_event_sequence_gap_or_future_evidence")
        return result(UNESTABLISHED)

    terminal_types = {
        "task.completed", "task.failed", "task.blocked",
        "task.verified", "task.advisory.verified", "task.cancelled",
        "task.review.required", "task.review.recorded", "task.revision.requested",
    }
    expected_terminal_events = {
        "completed": {"task.completed"},
        "verified": {"task.verified", "task.advisory.verified"},
        "failed": {"task.failed"},
        "blocked": {"task.blocked"},
        "cancelled": {"task.cancelled"},
        "review_required": {"task.review.required", "task.review.recorded"},
        "revision_requested": {"task.revision.requested"},
    }
    for task_id, status in canonical_statuses.items():
        task_events = sorted(events_by_task[task_id], key=lambda item: item["sequence_number"])
        task_event_types = [_text(item.get("event_type")) for item in task_events]
        terminal_events = [item for item in task_events if item.get("event_type") in terminal_types]

        expected_events = expected_terminal_events.get(status)
        if expected_events:
            if not terminal_events or _text(terminal_events[-1].get("event_type")) not in expected_events:
                reasons.append("canonical_task_status_missing_or_conflicts_with_terminal_event")
                return result(UNESTABLISHED)
        elif status == "executing" and not any(
            item in {"task.started", "task.progress"} for item in task_event_types
        ):
            reasons.append("executing_task_missing_start_or_progress_event")
            return result(UNESTABLISHED)
        elif status == "approved" and "task.approved" not in task_event_types:
            reasons.append("approved_task_missing_approval_event")
            return result(UNESTABLISHED)

        if status == "verified" and "task.verified" in task_event_types:
            lifecycle_reason = _verified_task_lifecycle_reason(
                task_events,
                _mapping(assignments.get(task_id)),
                _mapping(task_results.get(task_id)),
            )
            if lifecycle_reason:
                reasons.append(lifecycle_reason)
                return result(UNESTABLISHED)

    all_verified = all(status == "verified" for status in canonical_statuses.values())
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
        record_payload = task_result.get("verification_record")
        record = None
        if isinstance(record_payload, Mapping):
            try:
                record = VerificationRecord.from_mapping(record_payload)
            except VerificationContractError:
                record = None
        producer_id = _text(
            task_result.get("engine_id") or task_result.get("agent_id")
        )
        if (
            task_result.get("advisory") is not True
            or _text(task_result.get("authority")) != "none"
            or _text(task_result.get("verification_provenance"))
            != VERIFICATION_PROVENANCE_INDEPENDENT_ADVISORY
            or task_result.get("verification_independent") is not True
            or record is None
            or not verification_allows_completion(record)
            or record.task_id != task_id
            or not producer_id
            or record.producer_id != producer_id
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
                or task_result.get("engine_id") != assignment.get("engine_id")
                or task_result.get("capability") != assignment.get("capability")
            ):
                reasons.append("verified_task_missing_or_mismatched_assignment_result_evidence")
                return result(UNESTABLISHED)

    unknown_evidence = False
    degraded_evidence = False

    if not _is_sequence(task_recovery_assessments):
        reasons.append("task_recovery_assessment_collection_malformed")
        return result(UNESTABLISHED)

    for assessment in task_recovery_assessments:
        if not isinstance(assessment, (RecoveryAssessment, Mapping)):
            reasons.append("task_recovery_assessment_malformed")
            return result(UNESTABLISHED)
        if (
            _assessment_value(assessment, "mission_id") != mission_id
            or _assessment_value(assessment, "workspace_id") != workspace_id
        ):
            reasons.append("task_recovery_assessment_scope_mismatch")
            return result(UNESTABLISHED)

        supplied_scope_type = _assessment_value(assessment, "scope_type")
        task_id = _text(_assessment_value(assessment, "task_id"))
        if (
            (supplied_scope_type is not None and supplied_scope_type != scope_type)
            or not task_id
            or task_id not in canonical_statuses
        ):
            reasons.append("task_recovery_assessment_task_or_scope_mismatch")
            return result(UNESTABLISHED)

        classification = _text(_assessment_value(assessment, "classification")).lower()
        if classification in _UNKNOWN_RECOVERY:
            unknown_evidence = True
            reasons.append("task_recovery_outcome_unknown")
            continue
        if classification not in _INCOMPLETE_RECOVERY:
            unknown_evidence = True
            reasons.append("task_recovery_classification_unrecognized")
            continue

        raw_evidence_ids = _assessment_value(assessment, "evidence_event_ids", ())
        if not _is_sequence(raw_evidence_ids):
            reasons.append("task_recovery_evidence_ids_malformed")
            return result(UNESTABLISHED)
        assessment_event_ids = tuple(_text(item) for item in raw_evidence_ids)
        if (
            any(not item for item in assessment_event_ids)
            or len(set(assessment_event_ids)) != len(assessment_event_ids)
        ):
            reasons.append("task_recovery_evidence_identity_invalid")
            return result(UNESTABLISHED)

        task_status_value = canonical_statuses[task_id]
        task_event_types = {
            _text(item.get("event_type")) for item in events_by_task[task_id]
        }
        if classification == "not_started":
            if (
                assessment_event_ids
                or task_status_value != "approved"
                or task_event_types & {
                    "task.started", "task.progress", "task.completed",
                    "task.failed", "task.blocked", "task.cancelled",
                }
            ):
                reasons.append("not_started_assessment_conflicts_with_canonical_task_evidence")
                return result(UNESTABLISHED)
        else:
            if not assessment_event_ids or not _text(_assessment_value(assessment, "attempt_key")):
                reasons.append("task_recovery_attempt_or_event_evidence_missing")
                return result(UNESTABLISHED)
            referenced_events = []
            for event_id in assessment_event_ids:
                referenced = event_by_id.get(event_id)
                if referenced is None or referenced.get("task_id") != task_id:
                    reasons.append("task_recovery_evidence_not_bound_to_current_task_history")
                    return result(UNESTABLISHED)
                referenced_events.append(referenced)

            attempt_key = _text(_assessment_value(assessment, "attempt_key"))
            referenced_types = {_text(item.get("event_type")) for item in referenced_events}
            start_events = [item for item in referenced_events if item.get("event_type") == "task.started"]
            if (
                not start_events
                or not any(
                    _event_attempt_matches(
                        item, attempt_key, "started", require_payload_attempt_id=True
                    )
                    for item in start_events
                )
            ):
                reasons.append("task_recovery_start_event_does_not_match_attempt")
                return result(UNESTABLISHED)

            if classification == "not_stale" and task_status_value != "executing":
                reasons.append("not_stale_assessment_conflicts_with_task_status")
                return result(UNESTABLISHED)
            if classification == "completed_response_lost":
                completions = [item for item in referenced_events if item.get("event_type") == "task.completed"]
                matching_completion = next(
                    (item for item in completions if _event_attempt_matches(item, attempt_key, "completed")),
                    None,
                )
                completion_payload = _mapping(matching_completion.get("payload")) if matching_completion else {}
                if (
                    task_status_value != "completed"
                    or matching_completion is None
                    or matching_completion.get("actor_type") != "engine"
                    or not _text(completion_payload.get("summary"))
                    or not _text(completion_payload.get("completed_at"))
                ):
                    reasons.append("lost_completion_assessment_lacks_matching_durable_completion")
                    return result(UNESTABLISHED)
            if classification == "failed_reconsiderable":
                failures = [item for item in referenced_events if item.get("event_type") == "task.failed"]
                if (
                    task_status_value != "failed"
                    or not any(_event_attempt_matches(item, attempt_key, "failed") for item in failures)
                ):
                    reasons.append("failed_reconsiderable_assessment_lacks_matching_failure")
                    return result(UNESTABLISHED)
                failure_event = next(
                    item for item in failures if _event_attempt_matches(item, attempt_key, "failed")
                )
                failure_payload = _mapping(failure_event.get("payload"))
                if (
                    failure_payload.get("no_side_effects_confirmed") is not True
                    or not _text(failure_payload.get("no_side_effects_evidence_ref"))
                    or failure_event.get("actor_type") != "system"
                    or failure_event.get("actor_id") != "director_recovery_reconciler"
                ):
                    reasons.append("failed_reconsiderable_no_side_effects_proof_missing")
                    return result(UNESTABLISHED)

        degraded_evidence = True
        reasons.append("task_recovery_requires_review_or_reconciliation")

    if not _is_sequence(worker_waves) or not _is_sequence(worker_wave_assessments):
        reasons.append("worker_wave_evidence_collection_malformed")
        return result(UNESTABLISHED)

    if worker_waves and (scope_type != "workspace" or not _text(workspace_id)):
        reasons.append("worker_wave_schema_requires_workspace_scope")
        return result(UNESTABLISHED)

    wave_by_id: dict[str, Mapping[str, Any]] = {}
    wave_agent_statuses: dict[str, dict[str, tuple[str, str]]] = {}
    needs_reconciliation: set[str] = set()

    for wave in worker_waves:
        if not isinstance(wave, Mapping):
            reasons.append("worker_wave_record_malformed")
            return result(UNESTABLISHED)
        wave_id = _text(wave.get("wave_id"))
        wave_status = _text(wave.get("status")).lower()
        if (
            not wave_id
            or wave_id in wave_by_id
            or not _scope_matches(
                wave, mission_id=mission_id, scope_type=scope_type, workspace_id=workspace_id
            )
            or wave_status not in _WORKER_WAVE_STATUSES
        ):
            reasons.append("worker_wave_identity_scope_or_status_invalid")
            return result(UNESTABLISHED)

        selected_raw = wave.get("selected_agent_ids")
        agents_raw = wave.get("agents")
        if (
            not _is_sequence(selected_raw)
            or not 1 <= len(selected_raw) <= 4
            or not _is_sequence(agents_raw)
        ):
            reasons.append("worker_wave_selected_agents_or_agent_records_missing")
            return result(UNESTABLISHED)
        selected_ids = tuple(_text(item) for item in selected_raw)
        if (
            any(not item for item in selected_ids)
            or len(set(selected_ids)) != len(selected_ids)
            or len(agents_raw) != len(selected_ids)
        ):
            reasons.append("worker_wave_selected_agent_identity_invalid")
            return result(UNESTABLISHED)

        agent_statuses: dict[str, tuple[str, str]] = {}
        for agent in agents_raw:
            if not isinstance(agent, Mapping):
                reasons.append("worker_wave_agent_record_malformed")
                return result(UNESTABLISHED)
            agent_id = _text(agent.get("agent_id"))
            agent_task_id = _text(agent.get("task_id"))
            agent_status = _text(agent.get("status")).lower()
            if (
                not agent_id
                or agent_id in agent_statuses
                or agent_id not in selected_ids
                or agent.get("wave_id") != wave_id
                or agent.get("mission_id") != mission_id
                or agent_task_id not in canonical_statuses
                or agent_status not in _WORKER_AGENT_STATUSES
            ):
                reasons.append("worker_wave_agent_identity_scope_or_status_invalid")
                return result(UNESTABLISHED)
            agent_statuses[agent_id] = (agent_task_id, agent_status)
            if agent_status in {"dispatching", "running", "outcome_unknown"}:
                unknown_evidence = True
                reasons.append("worker_wave_agent_outcome_unknown")
            elif agent_status in {"reserved", "not_started", "failed", "cancelled"}:
                degraded_evidence = True
                reasons.append("worker_wave_agent_partial_or_not_dispatched")

        if set(agent_statuses) != set(selected_ids):
            reasons.append("worker_wave_agent_records_do_not_match_selection")
            return result(UNESTABLISHED)

        if wave_status == "completed":
            if any(status != "completed" for _, status in agent_statuses.values()):
                unknown_evidence = True
                reasons.append("completed_worker_wave_conflicts_with_agent_outcomes")
        elif wave_status in {"partial", "failed"}:
            if all(status == "completed" for _, status in agent_statuses.values()):
                unknown_evidence = True
                reasons.append("failed_or_partial_worker_wave_conflicts_with_agent_outcomes")
            else:
                degraded_evidence = True
                reasons.append("worker_wave_has_partial_failure")
        elif wave_status == "admitted":
            if any(status not in {"reserved", "not_started"} for _, status in agent_statuses.values()):
                unknown_evidence = True
                reasons.append("admitted_worker_wave_conflicts_with_agent_dispatch_state")
            else:
                degraded_evidence = True
                reasons.append("worker_wave_is_admitted_but_not_terminal")
        elif wave_status == "running":
            statuses_for_wave = {status for _, status in agent_statuses.values()}
            if (
                "reserved" in statuses_for_wave
                and statuses_for_wave & {"completed", "failed"}
                and statuses_for_wave <= {"reserved", "not_started", "completed", "failed"}
            ):
                # The store's stale-wave assessor classifies this exact shape
                # as partial_not_dispatched. It is only DEGRADED after that
                # matching authoritative assessment is supplied below.
                needs_reconciliation.add(wave_id)
                reasons.append("worker_wave_partial_non_dispatch_requires_assessment")
            else:
                unknown_evidence = True
                reasons.append("worker_wave_execution_outcome_unknown")
        elif wave_status == "cancel_requested":
            unknown_evidence = True
            reasons.append("worker_wave_cancellation_outcome_unknown")
        elif wave_status == "needs_reconciliation":
            needs_reconciliation.add(wave_id)

        wave_by_id[wave_id] = wave
        wave_agent_statuses[wave_id] = agent_statuses

    assessed_wave_ids: set[str] = set()
    non_dispatch_assessments: set[str] = set()
    for assessment in worker_wave_assessments:
        if not isinstance(assessment, Mapping):
            reasons.append("worker_wave_assessment_malformed")
            return result(UNESTABLISHED)
        wave_id = _text(assessment.get("wave_id"))
        wave = wave_by_id.get(wave_id)
        if (
            not wave_id
            or wave is None
            or wave_id in assessed_wave_ids
            or not _scope_matches(
                assessment, mission_id=mission_id, scope_type=scope_type, workspace_id=workspace_id
            )
            or assessment.get("status") != wave.get("status")
            or assessment.get("selected_agent_ids") != wave.get("selected_agent_ids")
            or assessment.get("automatic_retry_permitted") is not False
        ):
            reasons.append("worker_wave_assessment_scope_identity_or_retry_contract_invalid")
            return result(UNESTABLISHED)

        assessment_agents = assessment.get("agents")
        if not _is_sequence(assessment_agents):
            reasons.append("worker_wave_assessment_agent_evidence_missing")
            return result(UNESTABLISHED)
        assessment_agent_map: dict[str, tuple[str, str]] = {}
        for agent in assessment_agents:
            if not isinstance(agent, Mapping):
                reasons.append("worker_wave_assessment_agent_malformed")
                return result(UNESTABLISHED)
            agent_id = _text(agent.get("agent_id"))
            if not agent_id or agent_id in assessment_agent_map:
                reasons.append("worker_wave_assessment_agent_identity_invalid")
                return result(UNESTABLISHED)
            assessment_agent_map[agent_id] = (
                _text(agent.get("task_id")),
                _text(agent.get("status")).lower(),
            )
        if assessment_agent_map != wave_agent_statuses.get(wave_id):
            reasons.append("worker_wave_assessment_agent_state_conflicts_with_wave")
            return result(UNESTABLISHED)

        assessed_wave_ids.add(wave_id)
        classification = _text(assessment.get("recovery_classification")).lower()
        if classification not in _WORKER_WAVE_RECOVERY:
            unknown_evidence = True
            reasons.append("worker_wave_recovery_classification_missing_or_unrecognized")
        elif classification in {"outcome_unknown", "review_required"}:
            unknown_evidence = True
            reasons.append("worker_wave_recovery_requires_authoritative_reconciliation")
        elif classification == "not_dispatched":
            statuses_for_wave = {status for _, status in wave_agent_statuses[wave_id].values()}
            if (
                wave.get("status") not in {"admitted", "needs_reconciliation"}
                or not statuses_for_wave
                or not statuses_for_wave <= {"reserved", "not_started"}
                or "reserved" not in statuses_for_wave
            ):
                reasons.append("not_dispatched_assessment_conflicts_with_agent_evidence")
                return result(UNESTABLISHED)
            degraded_evidence = True
            non_dispatch_assessments.add(wave_id)
            reasons.append("worker_wave_not_dispatched")
        else:
            statuses_for_wave = {status for _, status in wave_agent_statuses[wave_id].values()}
            if (
                wave.get("status") not in {"running", "needs_reconciliation"}
                or "reserved" not in statuses_for_wave
                or not statuses_for_wave & {"completed", "failed"}
                or not statuses_for_wave <= {"reserved", "not_started", "completed", "failed"}
            ):
                reasons.append("partial_not_dispatched_assessment_conflicts_with_agent_evidence")
                return result(UNESTABLISHED)
            degraded_evidence = True
            non_dispatch_assessments.add(wave_id)
            reasons.append("worker_wave_partially_not_dispatched")

    for wave_id in needs_reconciliation:
        if wave_id not in non_dispatch_assessments:
            unknown_evidence = True
            reasons.append("worker_wave_needs_reconciliation_without_proven_non_dispatch")

    raw_agents = state.get("agents", {})
    if not isinstance(raw_agents, Mapping):
        reasons.append("canonical_mission_agent_map_malformed")
        return result(UNESTABLISHED)
    if mission_status == "completed" and "agents" not in state:
        reasons.append("completed_mission_agent_observation_missing")
        return result(UNESTABLISHED)

    for agent_id_key, agent in raw_agents.items():
        if not isinstance(agent, Mapping):
            reasons.append("canonical_mission_agent_record_malformed")
            return result(UNESTABLISHED)
        agent_id = _text(agent_id_key)
        agent_task_id = _text(agent.get("task_id"))
        agent_status = _text(agent.get("status")).lower()
        if (
            not agent_id
            or (agent.get("agent_id") is not None and _text(agent.get("agent_id")) != agent_id)
            or agent_task_id not in canonical_statuses
            or agent_status not in {"spawned", "running", "completed", "failed", "terminated"}
        ):
            reasons.append("canonical_mission_agent_identity_or_status_invalid")
            return result(UNESTABLISHED)
        if agent_status == "running":
            unknown_evidence = True
            reasons.append("mission_agent_execution_outcome_unknown")
        elif agent_status in {"spawned", "failed", "terminated"}:
            degraded_evidence = True
            reasons.append("mission_agent_not_completed_or_terminal_failure")

    if not _is_sequence(governance_observations):
        reasons.append("governance_observation_collection_malformed")
        return result(UNESTABLISHED)

    for observation in governance_observations:
        if not isinstance(observation, Mapping):
            reasons.append("governance_observation_malformed")
            return result(UNESTABLISHED)
        if not _scope_matches(
            observation, mission_id=mission_id, scope_type=scope_type, workspace_id=workspace_id
        ):
            reasons.append("governance_observation_scope_mismatch")
            return result(UNESTABLISHED)

        status = _text(observation.get("status") or observation.get("outcome")).lower()
        kind = _text(observation.get("kind") or observation.get("type")).lower()
        if status in _GOVERNANCE_UNCERTAIN_STATUSES or kind in _GOVERNANCE_UNCERTAIN_KINDS:
            unknown_evidence = True
            reasons.append("governance_or_cancellation_authority_uncertain")
        elif kind in {"approval", "approval_state"} and status in {
            "active", "approved", "valid", "present",
        }:
            pass
        elif kind in {"authorization", "authorization_state"} and status in {
            "active", "valid", "present", "authorized",
        }:
            pass
        elif kind in {"cancellation", "cancellation_state"} and status in {
            "confirmed", "cancelled", "completed",
        }:
            degraded_evidence = True
            reasons.append("mission_cancellation_is_confirmed")
        else:
            unknown_evidence = True
            reasons.append("governance_observation_kind_or_status_unrecognized")

    pending_handoffs = state.get("pending_handoffs")
    pending_questions = state.get("pending_questions")
    unresolved_disagreements = state.get("unresolved_disagreements")
    collaboration_challenges = state.get("collaboration_challenges")
    open_challenges = [
        item for item in (collaboration_challenges or [])
        if isinstance(item, Mapping)
        and (str(item.get("status") or "open").lower() == "open")
    ] if isinstance(collaboration_challenges, (list, tuple)) else []
    if mission_status == "completed" and (
        not isinstance(pending_handoffs, Mapping)
        or not isinstance(pending_questions, Mapping)
        or not _is_sequence(unresolved_disagreements)
    ):
        reasons.append("completed_mission_collaboration_observation_missing_or_malformed")
        return result(UNESTABLISHED)
    if (
        ("pending_handoffs" in state and not isinstance(pending_handoffs, Mapping))
        or ("pending_questions" in state and not isinstance(pending_questions, Mapping))
        or (
            "unresolved_disagreements" in state
            and not _is_sequence(unresolved_disagreements)
        )
        or (
            "collaboration_challenges" in state
            and not isinstance(collaboration_challenges, (list, tuple))
        )
    ):
        reasons.append("mission_collaboration_observation_malformed")
        return result(UNESTABLISHED)

    if unknown_evidence:
        return result(UNESTABLISHED)

    if mission_status == "failed":
        reasons.append("canonical_mission_failed")
        return result(FAILED)

    if mission_status in {"completed", "running", "awaiting_review"} and all_verified:
        if (
            bool(pending_handoffs)
            or bool(pending_questions)
            or bool(unresolved_disagreements)
        ):
            reasons.append("mission_has_unresolved_collaboration")
            return result(UNESTABLISHED)
        if open_challenges:
            reasons.append("mission_has_open_challenges")
            return result(UNESTABLISHED)
        active_agents = [
            agent for agent in raw_agents.values()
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

    if any(status in {"failed", "blocked", "cancelled"} for status in canonical_statuses.values()):
        reasons.append("mission_contains_partial_task_failure")
        return result(DEGRADED)
    if degraded_evidence or any(status != "verified" for status in canonical_statuses.values()):
        reasons.append("mission_work_incomplete_or_awaiting_review")
        return result(DEGRADED)
    if mission_status in {
        "admitted", "queued", "running", "awaiting_review", "paused",
        "partial", "cancelled", "needs_reconciliation",
    }:
        reasons.append("mission_not_fully_healthy")
        return result(DEGRADED)

    reasons.append("mission_health_not_established_by_supported_terminal_state")
    return result(UNESTABLISHED)
