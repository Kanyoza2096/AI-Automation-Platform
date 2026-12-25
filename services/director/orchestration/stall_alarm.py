"""Explicit, per-mission progress alarms for Director missions.

The dispatch SLO projection answers "is anything old" from mission creation
age, and only when someone polls it. It cannot answer "did this mission stop
moving": a mission that progresses for an hour looks stalled, and a mission
whose durable writes stopped looks healthy until it crosses the age line.

This module derives one explicit, machine-readable alarm per mission whose
durable progress has stopped, with a stable ``alarm_id`` so an alert pipeline
can dedupe, escalate and clear it. Progress is the newest durable write the
mission owns: its own ``updated_at``/``created_at`` or any wave bound to it.

It is pure and advisory. It never dispatches, retries, resolves
``needs_reconciliation``, or grants execution or publish authority.
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .dispatch_slo import ACTIVE_MISSION_STATUSES, BLOCKED_MISSION_STATUSES

ALARM_PROGRESS_STALLED = "mission_progress_stalled"
ALARM_PROGRESS_UNREADABLE = "mission_progress_unreadable"
ALARM_NEEDS_RECONCILIATION = "mission_blocked_needs_reconciliation"

SEVERITY_WARNING = "warning"
SEVERITY_CRITICAL = "critical"

PROGRESS_SOURCE_MISSION = "mission"
PROGRESS_SOURCE_WAVE = "wave"
PROGRESS_SOURCE_NONE = "none"

ALARM_EVENT_RAISED = "director.mission.stall_alarm.raised"
ALARM_EVENT_ESCALATED = "director.mission.stall_alarm.escalated"
ALARM_EVENT_CLEARED = "director.mission.stall_alarm.cleared"

_SEVERITY_RANK = {SEVERITY_WARNING: 1, SEVERITY_CRITICAL: 2}
_MISSION_ID_MAX = 160


class StallAlarmContractError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _positive(value: Any, *, name: str) -> float:
    if isinstance(value, bool):
        raise StallAlarmContractError(f"{name}_invalid")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise StallAlarmContractError(f"{name}_invalid") from None
    if number <= 0:
        raise StallAlarmContractError(f"{name}_must_be_positive")
    return number


@dataclass(frozen=True)
class StallAlarmThresholds:
    """Operator-tunable progress thresholds; a mission ages, it does not drift."""

    progress_stall_seconds: float = 1800.0
    progress_critical_seconds: float = 7200.0
    max_alarms: int = 50

    def __post_init__(self) -> None:
        stall = _positive(self.progress_stall_seconds, name="progress_stall_seconds")
        critical = _positive(
            self.progress_critical_seconds, name="progress_critical_seconds"
        )
        if stall > critical:
            raise StallAlarmContractError("progress_stall_exceeds_critical")
        limit = self.max_alarms
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise StallAlarmContractError("max_alarms_invalid")
        object.__setattr__(self, "progress_stall_seconds", stall)
        object.__setattr__(self, "progress_critical_seconds", critical)

    def to_dict(self) -> dict[str, float | int]:
        return {
            "progress_stall_seconds": self.progress_stall_seconds,
            "progress_critical_seconds": self.progress_critical_seconds,
            "max_alarms": self.max_alarms,
        }


@dataclass(frozen=True)
class MissionStallAlarm:
    alarm_id: str
    alarm_code: str
    severity: str
    scope_type: str
    workspace_id: str | None
    mission_id: str
    mission_status: str
    stalled_for_seconds: float | None
    last_progress_at: str | None
    progress_source: str
    reason: str
    requires_operator_action: bool = True
    read_only: bool = True
    automatic_retry_permitted: bool = False
    execution_authority_granted: bool = False
    publish_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "alarm_id": self.alarm_id,
            "alarm_code": self.alarm_code,
            "severity": self.severity,
            "scope_type": self.scope_type,
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "mission_status": self.mission_status,
            "stalled_for_seconds": self.stalled_for_seconds,
            "last_progress_at": self.last_progress_at,
            "progress_source": self.progress_source,
            "reason": self.reason,
            "requires_operator_action": bool(self.requires_operator_action),
            "read_only": bool(self.read_only),
            "automatic_retry_permitted": bool(self.automatic_retry_permitted),
            "execution_authority_granted": bool(self.execution_authority_granted),
            "publish_authority_granted": bool(self.publish_authority_granted),
        }


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _coerce_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _wave_index(
    waves: Sequence[Mapping[str, Any]] | None,
) -> dict[str, list[Mapping[str, Any]]]:
    index: dict[str, list[Mapping[str, Any]]] = {}
    for wave in waves or ():
        row = _mapping(wave)
        mission_id = _text(row.get("mission_id"))
        if mission_id:
            index.setdefault(mission_id, []).append(row)
    return index


def _latest_progress(
    row: Mapping[str, Any], bound_waves: Sequence[Mapping[str, Any]]
) -> tuple[datetime | None, str]:
    """Newest durable write this mission owns, and which surface produced it."""
    newest: datetime | None = None
    source = PROGRESS_SOURCE_NONE
    for moment in (_coerce_datetime(row.get("updated_at")), _coerce_datetime(row.get("created_at"))):
        if moment is not None and (newest is None or moment > newest):
            newest = moment
            source = PROGRESS_SOURCE_MISSION
    for wave in bound_waves:
        for moment in (
            _coerce_datetime(wave.get("updated_at")),
            _coerce_datetime(wave.get("created_at")),
        ):
            if moment is not None and (newest is None or moment > newest):
                newest = moment
                source = PROGRESS_SOURCE_WAVE
    return newest, source


def _alarm(
    *,
    code: str,
    severity: str,
    reason: str,
    scope_type: str,
    workspace_id: str | None,
    mission_id: str,
    mission_status: str,
    stalled_for_seconds: float | None,
    last_progress_at: str | None,
    progress_source: str,
) -> MissionStallAlarm:
    return MissionStallAlarm(
        alarm_id=f"{code}:{mission_id}",
        alarm_code=code,
        severity=severity,
        scope_type=scope_type,
        workspace_id=workspace_id,
        mission_id=mission_id,
        mission_status=mission_status,
        stalled_for_seconds=(
            round(stalled_for_seconds, 3) if stalled_for_seconds is not None else None
        ),
        last_progress_at=last_progress_at,
        progress_source=progress_source,
        reason=reason,
    )


def derive_mission_stall_alarms(
    *,
    missions: Sequence[Mapping[str, Any]] | None = None,
    waves: Sequence[Mapping[str, Any]] | None = None,
    workspace_id: str | None = None,
    scope_type: str = "workspace",
    now: datetime | str | None = None,
    thresholds: StallAlarmThresholds | None = None,
) -> tuple[MissionStallAlarm, ...]:
    """Derive one explicit alarm per active mission that stopped progressing."""

    threshold_set = thresholds or StallAlarmThresholds()
    now_dt = _coerce_datetime(now) or datetime.now(timezone.utc)
    wave_index = _wave_index(waves)
    alarms: list[MissionStallAlarm] = []

    for mission in missions or ():
        row = _mapping(mission)
        status = _text(row.get("status"))
        if status not in ACTIVE_MISSION_STATUSES:
            continue
        mission_id = _text(row.get("mission_id"))
        if not mission_id or len(mission_id) > _MISSION_ID_MAX:
            # An alarm that cannot name its mission cannot be routed or cleared.
            raise StallAlarmContractError("mission_row_identity_missing")
        row_workspace = _text(row.get("workspace_id")) or workspace_id or None
        last_progress, source = _latest_progress(row, wave_index.get(mission_id, ()))
        last_progress_at = last_progress.isoformat() if last_progress is not None else None
        stalled_for = (
            max(0.0, (now_dt - last_progress).total_seconds())
            if last_progress is not None
            else None
        )

        if status in BLOCKED_MISSION_STATUSES:
            # The durable uncertain state cannot close itself. Report it on
            # every sweep instead of waiting for an age threshold.
            alarms.append(
                _alarm(
                    code=ALARM_NEEDS_RECONCILIATION,
                    severity=SEVERITY_CRITICAL,
                    reason="mission_requires_operator_reconciliation",
                    scope_type=scope_type,
                    workspace_id=row_workspace,
                    mission_id=mission_id,
                    mission_status=status,
                    stalled_for_seconds=stalled_for,
                    last_progress_at=last_progress_at,
                    progress_source=source,
                )
            )
            continue

        if last_progress is None:
            # No readable progress timestamp is a monitoring blind spot, not
            # silence: fail closed and let an operator look.
            alarms.append(
                _alarm(
                    code=ALARM_PROGRESS_UNREADABLE,
                    severity=SEVERITY_CRITICAL,
                    reason="progress_timestamp_unreadable",
                    scope_type=scope_type,
                    workspace_id=row_workspace,
                    mission_id=mission_id,
                    mission_status=status,
                    stalled_for_seconds=None,
                    last_progress_at=None,
                    progress_source=PROGRESS_SOURCE_NONE,
                )
            )
            continue

        if stalled_for >= threshold_set.progress_critical_seconds:
            alarms.append(
                _alarm(
                    code=ALARM_PROGRESS_STALLED,
                    severity=SEVERITY_CRITICAL,
                    reason="progress_stalled_beyond_critical",
                    scope_type=scope_type,
                    workspace_id=row_workspace,
                    mission_id=mission_id,
                    mission_status=status,
                    stalled_for_seconds=stalled_for,
                    last_progress_at=last_progress_at,
                    progress_source=source,
                )
            )
        elif stalled_for >= threshold_set.progress_stall_seconds:
            alarms.append(
                _alarm(
                    code=ALARM_PROGRESS_STALLED,
                    severity=SEVERITY_WARNING,
                    reason="progress_stalled",
                    scope_type=scope_type,
                    workspace_id=row_workspace,
                    mission_id=mission_id,
                    mission_status=status,
                    stalled_for_seconds=stalled_for,
                    last_progress_at=last_progress_at,
                    progress_source=source,
                )
            )

    alarms.sort(
        key=lambda item: (
            -_SEVERITY_RANK[item.severity],
            -(item.stalled_for_seconds or 0.0),
            item.mission_id,
        )
    )
    return tuple(alarms[: threshold_set.max_alarms])


@dataclass(frozen=True)
class StallAlarmDelta:
    """What changed for one observed scope between two sweeps."""

    newly_raised: tuple[str, ...] = ()
    escalated: tuple[str, ...] = ()
    still_active: tuple[str, ...] = ()
    cleared: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "newly_raised": list(self.newly_raised),
            "escalated": list(self.escalated),
            "still_active": list(self.still_active),
            "cleared": list(self.cleared),
        }


class StallAlarmLedger:
    """In-memory dedupe state so a recurring sweep raises each alarm once.

    One ledger belongs to one scope. Observing a different scope's alarms
    through the same ledger would clear alarms that were simply not read this
    cycle, so callers keep one ledger per workspace.
    """

    def __init__(self) -> None:
        self._active: dict[str, str] = {}

    @property
    def active_alarm_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._active))

    def reset(self) -> None:
        self._active.clear()

    def observe(
        self, alarms: Sequence[MissionStallAlarm], *, allow_clear: bool = True
    ) -> StallAlarmDelta:
        """Compare a sweep result with the last one for this scope.

        ``allow_clear=False`` is for a truncated read: an alarm missing from a
        partial page is not evidence that it resolved.
        """

        current = {alarm.alarm_id: alarm.severity for alarm in alarms}
        newly_raised = tuple(sorted(aid for aid in current if aid not in self._active))
        escalated = tuple(
            sorted(
                aid
                for aid, severity in current.items()
                if aid in self._active
                and _SEVERITY_RANK[severity] > _SEVERITY_RANK[self._active[aid]]
            )
        )
        still_active = tuple(
            sorted(
                aid
                for aid in current
                if aid in self._active and aid not in escalated
            )
        )
        cleared = (
            tuple(sorted(aid for aid in self._active if aid not in current))
            if allow_clear
            else ()
        )
        if allow_clear:
            self._active = dict(current)
        else:
            merged = dict(self._active)
            merged.update(current)
            self._active = merged
        return StallAlarmDelta(
            newly_raised=newly_raised,
            escalated=escalated,
            still_active=still_active,
            cleared=cleared,
        )


def build_alarm_summary(
    alarms: Sequence[MissionStallAlarm], *, truncated: bool = False
) -> dict[str, Any]:
    """Machine-readable summary an operator alert rule can key on."""

    critical = sum(1 for alarm in alarms if alarm.severity == SEVERITY_CRITICAL)
    warning = sum(1 for alarm in alarms if alarm.severity == SEVERITY_WARNING)
    highest = (
        SEVERITY_CRITICAL
        if critical
        else SEVERITY_WARNING if warning else None
    )
    return {
        "active_alarm_count": len(alarms),
        "critical_count": critical,
        "warning_count": warning,
        "highest_severity": highest,
        "alarm_raised": bool(alarms),
        "alarm_codes": sorted({alarm.alarm_code for alarm in alarms}),
        "truncated": bool(truncated),
    }


def workspace_digest(workspace_id: str) -> str:
    return hashlib.sha256(str(workspace_id).encode("utf-8")).hexdigest()[:24]


def alarm_event_record(
    alarm: MissionStallAlarm, *, event: str, generated_at: str | None = None
) -> dict[str, Any]:
    """Structured log record; the workspace is identified by digest only."""

    record = {
        "event": event,
        "alarm_id": alarm.alarm_id,
        "alarm_code": alarm.alarm_code,
        "severity": alarm.severity,
        "scope_type": alarm.scope_type,
        "workspace_digest": (
            workspace_digest(alarm.workspace_id) if alarm.workspace_id else None
        ),
        "mission_id": alarm.mission_id,
        "mission_status": alarm.mission_status,
        "stalled_for_seconds": alarm.stalled_for_seconds,
        "last_progress_at": alarm.last_progress_at,
        "progress_source": alarm.progress_source,
        "reason": alarm.reason,
        "requires_operator_action": bool(alarm.requires_operator_action),
        "read_only": True,
        "automatic_retry_permitted": False,
        "execution_authority_granted": False,
        "publish_authority_granted": False,
    }
    if generated_at:
        record["generated_at"] = generated_at
    return record
