"""Read-only partial-result retention and synthesis gating.

Preserves verified task results, surfaces failed or unverified work, and decides
whether a mission may complete partially. This module never retries, mutates
state, or grants execution authority.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .mission_health import DEGRADED, FAILED, HEALTHY, UNESTABLISHED
from .state_machine import MissionRuntimeSnapshot

COMPLETE = "complete"
PARTIAL = "partial"
BLOCKED = "blocked"

_FAILURE_STATUSES = {"failed", "blocked", "cancelled"}


@dataclass(frozen=True)
class PartialResultPolicy:
    allow_partial_completion: bool = False
    max_failed_tasks: int = 0
    max_blocked_tasks: int = 0
    required_task_ids: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        for name in ("max_failed_tasks", "max_blocked_tasks"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name}_must_be_non_negative_integer")
        object.__setattr__(
            self,
            "required_task_ids",
            frozenset(
                str(item).strip() for item in self.required_task_ids if str(item).strip()
            ),
        )


@dataclass(frozen=True)
class RetainedTaskResult:
    task_id: str
    engine_id: str
    capability: str
    summary: str
    evidence_refs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "engine_id": self.engine_id,
            "capability": self.capability,
            "summary": self.summary,
            "evidence_refs": list(self.evidence_refs),
        }


@dataclass(frozen=True)
class PartialResultAssessment:
    classification: str
    mission_id: str
    workspace_id: str | None
    mission_version: int
    health_classification: str
    verified_task_ids: tuple[str, ...]
    failed_task_ids: tuple[str, ...]
    blocked_task_ids: tuple[str, ...]
    unverified_task_ids: tuple[str, ...]
    retained_results: tuple[RetainedTaskResult, ...]
    gaps: tuple[str, ...]
    reason_codes: tuple[str, ...]
    readiness_blocked: bool
    completeness_ratio: float = 0.0
    confidence_limit: float = 0.0
    synthesis_permitted: bool = False
    synthesis_limits: tuple[str, ...] = ()
    read_only: bool = True
    automatic_retry_permitted: bool = False
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "mission_id": self.mission_id,
            "workspace_id": self.workspace_id,
            "mission_version": int(self.mission_version),
            "health_classification": self.health_classification,
            "verified_task_ids": list(self.verified_task_ids),
            "failed_task_ids": list(self.failed_task_ids),
            "blocked_task_ids": list(self.blocked_task_ids),
            "unverified_task_ids": list(self.unverified_task_ids),
            "retained_results": [item.to_dict() for item in self.retained_results],
            "gaps": list(self.gaps),
            "reason_codes": list(self.reason_codes),
            "readiness_blocked": bool(self.readiness_blocked),
            "completeness_ratio": float(self.completeness_ratio),
            "confidence_limit": float(self.confidence_limit),
            "synthesis_permitted": bool(self.synthesis_permitted),
            "synthesis_limits": list(self.synthesis_limits),
            "read_only": True,
            "automatic_retry_permitted": False,
            "execution_authority_granted": False,
        }


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _text_sequence(value: Any) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return ()
    return tuple(item for item in (_text(entry) for entry in value) if item)


def _blocked(
    *,
    mission_id: str,
    workspace_id: str | None,
    version: int,
    health: str,
    task_ids: tuple[str, ...],
    reasons: list[str],
    gaps: list[str],
) -> PartialResultAssessment:
    return PartialResultAssessment(
        classification=BLOCKED,
        mission_id=mission_id,
        workspace_id=workspace_id,
        mission_version=version,
        health_classification=health or UNESTABLISHED,
        verified_task_ids=(),
        failed_task_ids=(),
        blocked_task_ids=(),
        unverified_task_ids=task_ids,
        retained_results=(),
        gaps=tuple(dict.fromkeys(gaps)),
        reason_codes=tuple(dict.fromkeys(reasons + ["readiness_blocked"])),
        readiness_blocked=True,
        completeness_ratio=0.0,
        confidence_limit=0.0,
        synthesis_permitted=False,
        synthesis_limits=("synthesis_blocked",),
    )


def assess_partial_result(
    snapshot: MissionRuntimeSnapshot,
    *,
    health_classification: str,
    policy: PartialResultPolicy | None = None,
) -> PartialResultAssessment:
    """Preserve verified work and gate partial completion without side effects."""
    policy = policy or PartialResultPolicy()
    mission_id = _text(getattr(snapshot, "mission_id", ""))
    workspace_id = getattr(snapshot, "workspace_id", None)
    version = getattr(snapshot, "version", -1)
    if isinstance(version, bool) or not isinstance(version, int):
        version = -1
    health = _text(health_classification).upper()
    task_ids = tuple(
        item
        for item in (
            _text(value) for value in (getattr(snapshot, "task_ids", ()) or ())
        )
        if item
    )
    state = _mapping(getattr(snapshot, "state_snapshot", None))
    task_status = _mapping(state.get("task_status"))
    assignments = _mapping(state.get("task_assignments"))
    results = _mapping(state.get("task_results"))

    if not mission_id or not task_ids or any(task_id not in task_status for task_id in task_ids):
        return _blocked(
            mission_id=mission_id,
            workspace_id=workspace_id,
            version=version,
            health=health,
            task_ids=task_ids,
            reasons=["canonical_snapshot_identity_or_task_status_invalid"],
            gaps=["canonical_task_status_missing"],
        )

    statuses = {task_id: _text(task_status.get(task_id)).lower() for task_id in task_ids}
    verified: list[str] = []
    failed: list[str] = []
    blocked: list[str] = []
    unverified: list[str] = []
    retained: list[RetainedTaskResult] = []
    gaps: list[str] = []
    reasons: list[str] = []

    for task_id in task_ids:
        status = statuses[task_id]
        if status == "verified":
            result = _mapping(results.get(task_id))
            assignment = _mapping(assignments.get(task_id))
            summary = _text(result.get("summary"))
            engine_id = _text(result.get("engine_id") or assignment.get("engine_id"))
            capability = _text(result.get("capability") or assignment.get("capability"))
            if not summary or not engine_id or not capability:
                unverified.append(task_id)
                gaps.append(f"verified_task_missing_result_evidence:{task_id}")
                reasons.append("verified_task_missing_result_evidence")
                continue
            verified.append(task_id)
            retained.append(
                RetainedTaskResult(
                    task_id=task_id,
                    engine_id=engine_id,
                    capability=capability,
                    summary=summary,
                    evidence_refs=_text_sequence(result.get("evidence_refs")),
                )
            )
        elif status == "failed":
            failed.append(task_id)
            gaps.append(f"failed_task:{task_id}")
        elif status in _FAILURE_STATUSES:
            blocked.append(task_id)
            gaps.append(f"{status}_task:{task_id}")
        else:
            unverified.append(task_id)
            gaps.append(f"unverified_task:{task_id}")

    if health == FAILED:
        reasons.append("mission_health_failed")
    elif health == UNESTABLISHED:
        reasons.append("mission_health_unestablished")
    elif health not in {HEALTHY, DEGRADED}:
        reasons.append("mission_health_unrecognized")

    missing_required = sorted(policy.required_task_ids.difference(verified))
    if missing_required:
        reasons.append("required_task_gap")
        gaps.extend(f"required_task_gap:{task_id}" for task_id in missing_required)

    if len(failed) > policy.max_failed_tasks:
        reasons.append("failed_task_threshold_exceeded")
    if len(blocked) > policy.max_blocked_tasks:
        reasons.append("blocked_task_threshold_exceeded")

    all_verified = len(verified) == len(task_ids)
    mission_status = _text(getattr(snapshot, "status", "")).lower()
    pending_questions = _mapping(state.get("pending_questions"))
    pending_handoffs = _mapping(state.get("pending_handoffs"))
    unresolved_disagreements = tuple(
        item for item in (state.get("unresolved_disagreements") or ())
        if _text(item)
    )
    collaboration_unresolved = bool(
        pending_questions or pending_handoffs or unresolved_disagreements
    )
    terminal_failure_mission = mission_status in {
        "failed", "cancelled", "needs_reconciliation"
    }
    completed_mission_inconsistent = mission_status == "completed" and not all_verified

    no_verified_results = not verified
    if no_verified_results:
        reasons.append("no_verified_results_available")
    if unverified:
        reasons.append("unverified_task_remaining")
    if collaboration_unresolved:
        reasons.append("mission_has_unresolved_collaboration")
        if pending_questions:
            gaps.append("pending_engine_questions")
        if pending_handoffs:
            gaps.append("pending_engine_handoffs")
        if unresolved_disagreements:
            gaps.append("unresolved_disagreements")
    if terminal_failure_mission:
        reasons.append("mission_status_not_eligible_for_synthesis")
    if completed_mission_inconsistent:
        reasons.append("completed_mission_has_unverified_tasks")

    if (
        terminal_failure_mission
        or completed_mission_inconsistent
        or no_verified_results
        or unverified
        or collaboration_unresolved
    ):
        classification = BLOCKED
    elif all_verified and health == HEALTHY:
        classification = COMPLETE
    elif health not in {HEALTHY, DEGRADED}:
        classification = BLOCKED
    elif (
        missing_required
        or len(failed) > policy.max_failed_tasks
        or len(blocked) > policy.max_blocked_tasks
    ):
        classification = BLOCKED
    elif not policy.allow_partial_completion:
        reasons.append("partial_completion_not_permitted")
        classification = BLOCKED
    else:
        classification = PARTIAL

    if classification == BLOCKED:
        reasons.append("readiness_blocked")

    completeness_ratio = (
        round(len(verified) / len(task_ids), 4) if task_ids else 0.0
    )
    if classification == COMPLETE:
        confidence_limit = 1.0
        synthesis_permitted = True
        synthesis_limits: tuple[str, ...] = ()
    elif classification == PARTIAL:
        confidence_limit = min(0.75, completeness_ratio)
        synthesis_permitted = True
        synthesis_limits = (
            "partial_evidence_only",
            "no_unverified_claim_promotion",
            "operator_review_required",
        )
    else:
        confidence_limit = 0.0
        synthesis_permitted = False
        synthesis_limits = ("synthesis_blocked",)

    return PartialResultAssessment(
        classification=classification,
        mission_id=mission_id,
        workspace_id=workspace_id,
        mission_version=version,
        health_classification=health or UNESTABLISHED,
        verified_task_ids=tuple(verified),
        failed_task_ids=tuple(failed),
        blocked_task_ids=tuple(blocked),
        unverified_task_ids=tuple(unverified),
        retained_results=tuple(retained),
        gaps=tuple(dict.fromkeys(gaps)),
        reason_codes=tuple(dict.fromkeys(reasons)),
        readiness_blocked=classification == BLOCKED,
        completeness_ratio=completeness_ratio,
        confidence_limit=confidence_limit,
        synthesis_permitted=synthesis_permitted,
        synthesis_limits=synthesis_limits,
    )
