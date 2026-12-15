"""Scheduled mission lifecycle contract.

One scheduler owns one workspace-scoped scheduled mission. Occurrences are
idempotent per scheduled slot, bounded by a run budget, and never grant
external-action authority. Approval mode is explicit; external actions cannot
be pre-authorised.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import re
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


SPEC_SCHEMA = "kdo.scheduled-mission-spec.v1"
OCCURRENCE_SCHEMA = "kdo.scheduled-mission-occurrence.v1"
APPROVAL_MODES = frozenset({"none", "single", "dual"})
EXTERNAL_ACTIONS = frozenset(
    {
        "content_publish",
        "external_communication",
        "financial_commitment",
        "destructive_change",
        "privilege_change",
    }
)
_CRON_FIELD = re.compile(r"^[0-9*/,\-]+$")


class ScheduledMissionError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any, name: str, *, limit: int = 128) -> str:
    value = str(value or "").strip()
    if not value:
        raise ScheduledMissionError(f"{name}_required")
    if len(value) > limit:
        raise ScheduledMissionError(f"{name}_too_long")
    return value


def _validate_cron(expression: str) -> str:
    parts = expression.split()
    if len(parts) != 5 or any(not _CRON_FIELD.fullmatch(part) for part in parts):
        raise ScheduledMissionError("scheduled_cron_invalid")
    return " ".join(parts)


@dataclass(frozen=True)
class ScheduledMissionSpec:
    schedule_id: str
    workspace_id: str
    cron: str
    timezone_name: str
    objective: str
    approval_mode: str = "single"
    auto_admit_actions: tuple[str, ...] = ()
    max_runs: int = 30
    enabled: bool = True
    schema_version: str = SPEC_SCHEMA

    def __post_init__(self) -> None:
        _text(self.schedule_id, "schedule_id", limit=128)
        _text(self.workspace_id, "schedule_workspace_id", limit=128)
        _text(self.objective, "schedule_objective", limit=4000)
        object.__setattr__(self, "cron", _validate_cron(_text(self.cron, "schedule_cron", limit=64)))
        timezone_name = _text(self.timezone_name, "schedule_timezone", limit=64)
        try:
            ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ScheduledMissionError("schedule_timezone_invalid") from exc
        object.__setattr__(self, "timezone_name", timezone_name)
        if self.schema_version != SPEC_SCHEMA:
            raise ScheduledMissionError("unsupported_schedule_schema")
        if self.approval_mode not in APPROVAL_MODES:
            raise ScheduledMissionError("schedule_approval_mode_invalid")
        actions = tuple(
            dict.fromkeys(str(item).strip() for item in self.auto_admit_actions if str(item).strip())
        )
        if set(actions) & EXTERNAL_ACTIONS:
            raise ScheduledMissionError("schedule_external_action_cannot_auto_admit")
        if self.approval_mode == "none" and actions:
            raise ScheduledMissionError("schedule_auto_admit_requires_explicit_actions")
        object.__setattr__(self, "auto_admit_actions", actions)
        if isinstance(self.max_runs, bool) or not isinstance(self.max_runs, int) or not 1 <= self.max_runs <= 366:
            raise ScheduledMissionError("schedule_max_runs_invalid")
        if not isinstance(self.enabled, bool):
            raise ScheduledMissionError("schedule_enabled_invalid")

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["auto_admit_actions"] = list(self.auto_admit_actions)
        value["execution_authority_granted"] = False
        value["external_action_authority_granted"] = False
        return value


@dataclass(frozen=True)
class ScheduledMissionOccurrence:
    occurrence_id: str
    schedule_id: str
    workspace_id: str
    scheduled_for: str
    status: str = "planned"
    attempt: int = 1
    created_at: str = field(default_factory=_now)
    finished_at: str = ""
    reason: str = ""
    schema_version: str = OCCURRENCE_SCHEMA

    def __post_init__(self) -> None:
        _text(self.occurrence_id, "occurrence_id", limit=128)
        _text(self.schedule_id, "occurrence_schedule_id", limit=128)
        _text(self.workspace_id, "occurrence_workspace_id", limit=128)
        _text(self.scheduled_for, "occurrence_scheduled_for", limit=64)
        if self.schema_version != OCCURRENCE_SCHEMA:
            raise ScheduledMissionError("unsupported_occurrence_schema")
        if self.status not in {"planned", "running", "completed", "failed", "skipped"}:
            raise ScheduledMissionError("occurrence_status_invalid")
        if isinstance(self.attempt, bool) or self.attempt < 1:
            raise ScheduledMissionError("occurrence_attempt_invalid")

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["execution_authority_granted"] = False
        return value


@dataclass
class ScheduledMissionLedger:
    _occurrences: dict[tuple[str, str], ScheduledMissionOccurrence] = field(default_factory=dict)
    _runs: dict[str, int] = field(default_factory=dict)

    def claim(self, spec: ScheduledMissionSpec, *, scheduled_for: str) -> ScheduledMissionOccurrence:
        slot = _text(scheduled_for, "scheduled_for", limit=64)
        if not spec.enabled:
            raise ScheduledMissionError("scheduled_mission_disabled")
        key = (spec.schedule_id, slot)
        existing = self._occurrences.get(key)
        if existing is not None:
            return existing
        if self._runs.get(spec.schedule_id, 0) >= spec.max_runs:
            raise ScheduledMissionError("scheduled_mission_run_budget_exhausted")
        occurrence = ScheduledMissionOccurrence(
            occurrence_id="occurrence:" + hashlib.sha256(
                f"{spec.workspace_id}:{spec.schedule_id}:{slot}".encode()
            ).hexdigest()[:32],
            schedule_id=spec.schedule_id,
            workspace_id=spec.workspace_id,
            scheduled_for=slot,
        )
        self._occurrences[key] = occurrence
        self._runs[spec.schedule_id] = self._runs.get(spec.schedule_id, 0) + 1
        return occurrence

    def start(self, occurrence: ScheduledMissionOccurrence) -> ScheduledMissionOccurrence:
        if occurrence.status != "planned":
            raise ScheduledMissionError("scheduled_occurrence_not_startable")
        updated = replace(occurrence, status="running")
        self._occurrences[(occurrence.schedule_id, occurrence.scheduled_for)] = updated
        return updated

    def finish(
        self,
        occurrence: ScheduledMissionOccurrence,
        *,
        status: str,
        reason: str = "",
    ) -> ScheduledMissionOccurrence:
        if status not in {"completed", "failed", "skipped"}:
            raise ScheduledMissionError("scheduled_occurrence_finish_status_invalid")
        if occurrence.status != "running":
            raise ScheduledMissionError("scheduled_occurrence_not_running")
        updated = replace(
            occurrence,
            status=status,
            reason=str(reason or "")[:500],
            finished_at=_now(),
        )
        self._occurrences[(occurrence.schedule_id, occurrence.scheduled_for)] = updated
        return updated

    def get(self, schedule_id: str, scheduled_for: str) -> ScheduledMissionOccurrence | None:
        return self._occurrences.get((schedule_id, scheduled_for))

    def runs(self, schedule_id: str) -> int:
        return self._runs.get(schedule_id, 0)


__all__ = [
    "APPROVAL_MODES",
    "EXTERNAL_ACTIONS",
    "OCCURRENCE_SCHEMA",
    "SPEC_SCHEMA",
    "ScheduledMissionError",
    "ScheduledMissionLedger",
    "ScheduledMissionOccurrence",
    "ScheduledMissionSpec",
]
