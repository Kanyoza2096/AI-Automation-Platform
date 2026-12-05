"""Read-only tenant and workspace scope audit for Director mission evidence.

The audit checks that every event in a mission timeline belongs to the same
mission, scope type, workspace, and task set. It never mutates state, retries
work, or grants execution authority.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

CLEAN = "clean"
VIOLATED = "violated"


@dataclass(frozen=True)
class ScopeViolation:
    event_id: str
    reason: str
    observed: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "reason": self.reason,
            "observed": self.observed,
        }


@dataclass(frozen=True)
class ScopeAudit:
    classification: str
    mission_id: str
    scope_type: str
    workspace_id: str | None
    checked_event_count: int
    violations: tuple[ScopeViolation, ...]
    read_only: bool = True
    automatic_retry_permitted: bool = False
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "mission_id": self.mission_id,
            "scope_type": self.scope_type,
            "workspace_id": self.workspace_id,
            "checked_event_count": self.checked_event_count,
            "violations": [item.to_dict() for item in self.violations],
            "read_only": True,
            "automatic_retry_permitted": False,
            "execution_authority_granted": False,
        }


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def audit_event_scope(
    *,
    mission_id: str,
    scope_type: str,
    workspace_id: str | None,
    events: Sequence[Mapping[str, Any]],
    task_ids: Sequence[str] = (),
) -> ScopeAudit:
    """Return every tenant, mission, workspace, task, and provenance violation."""
    mission = _text(mission_id)
    scope = _text(scope_type)
    workspace = _text(workspace_id) if workspace_id is not None else None
    allowed_tasks = {_text(item) for item in task_ids if _text(item)}
    violations: list[ScopeViolation] = []

    if not mission or scope not in {"workspace", "platform"}:
        violations.append(ScopeViolation("", "audit_identity_invalid"))
        return ScopeAudit(VIOLATED, mission, scope, workspace, 0, tuple(violations))
    if scope == "workspace" and not workspace:
        violations.append(ScopeViolation("", "audit_workspace_required"))
        return ScopeAudit(VIOLATED, mission, scope, workspace, 0, tuple(violations))
    if scope == "platform" and workspace is not None:
        violations.append(ScopeViolation("", "platform_audit_cannot_have_workspace"))
        return ScopeAudit(VIOLATED, mission, scope, workspace, 0, tuple(violations))

    checked = 0
    for raw in events or ():
        if not isinstance(raw, Mapping):
            violations.append(ScopeViolation("", "event_not_object"))
            continue
        checked += 1
        event_id = _text(raw.get("event_id") or raw.get("id"))
        if not event_id:
            violations.append(ScopeViolation("", "event_identity_missing"))

        event_mission = _text(raw.get("mission_id"))
        if event_mission != mission:
            violations.append(
                ScopeViolation(event_id, "mission_scope_mismatch", event_mission or None)
            )

        event_scope = _text(raw.get("scope_type"))
        if event_scope != scope:
            violations.append(
                ScopeViolation(event_id, "scope_type_mismatch", event_scope or None)
            )

        event_workspace = raw.get("workspace_id")
        event_workspace_text = (
            _text(event_workspace) if event_workspace is not None else None
        )
        if scope == "workspace" and event_workspace_text != workspace:
            violations.append(
                ScopeViolation(
                    event_id, "workspace_scope_mismatch", event_workspace_text
                )
            )
        if scope == "platform" and event_workspace is not None:
            violations.append(
                ScopeViolation(
                    event_id, "platform_event_has_workspace", event_workspace_text
                )
            )

        event_task = _text(raw.get("task_id"))
        if event_task and allowed_tasks and event_task not in allowed_tasks:
            violations.append(
                ScopeViolation(event_id, "task_scope_mismatch", event_task)
            )

        if not _text(raw.get("actor_id")):
            violations.append(ScopeViolation(event_id, "actor_provenance_missing"))

    return ScopeAudit(
        classification=CLEAN if not violations else VIOLATED,
        mission_id=mission,
        scope_type=scope,
        workspace_id=workspace,
        checked_event_count=checked,
        violations=tuple(violations),
    )
