"""Read-only dispatch SLO projection for Director missions.

Director's platform health is sector-shaped: it reports the health of platform
sectors, not whether mission dispatch is making progress. A mission that stalls,
blocks, or loses its execution outcome therefore raises no alarm.

This module derives a bounded, workspace-scoped dispatch SLO view from already
fetched mission and worker-wave rows and surfaces an explicit
``ok`` / ``degraded`` / ``blocked`` status an operator can alert on.

It is advisory only. It reads persisted rows, never mutates state, never
redispatches work, and never grants execution, retry or publish authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from statistics import median
from typing import Any, Mapping, Sequence

OK = "ok"
DEGRADED = "degraded"
BLOCKED = "blocked"

# Mission lifecycle vocabulary (mirrors orchestration.state_machine).
ACTIVE_MISSION_STATUSES = frozenset({"admitted", "queued", "running", "awaiting_review"})
BLOCKED_MISSION_STATUSES = frozenset({"needs_reconciliation"})
PAUSED_MISSION_STATUSES = frozenset({"paused"})
TERMINAL_MISSION_STATUSES = frozenset({"completed", "partial", "failed", "cancelled"})

# Worker-wave vocabulary (mirrors migration 191 status constraints).
ACTIVE_WAVE_STATUSES = frozenset({"admitted", "running", "cancel_requested"})
TERMINAL_WAVE_STATUSES = frozenset({"completed", "partial", "failed"})
# A wave in needs_reconciliation may still have live adapter work; its execution
# outcome is unknown until an operator reconciles it. It is never retried here.
OUTCOME_UNKNOWN_WAVE_STATUSES = frozenset({"needs_reconciliation"})

REASON_BLOCKED_MISSION = "dispatch_blocked_mission"
REASON_OUTCOME_UNKNOWN = "dispatch_outcome_unknown"
REASON_STALE_MISSION = "dispatch_stale_mission"
REASON_SLOW_WAVE = "dispatch_slow_wave"
REASON_ACTIVE_BACKLOG = "dispatch_active_backlog"

WARNING_MISSIONS_TRUNCATED = "dispatch_mission_window_truncated"
WARNING_WAVES_TRUNCATED = "dispatch_wave_window_truncated"
WARNING_TIMESTAMPS_UNPARSEABLE = "dispatch_timestamps_unparseable"

DEFAULT_STALE_MISSION_SECONDS = 900.0
DEFAULT_SLOW_WAVE_SECONDS = 300.0
DEFAULT_MAX_ACTIVE_MISSIONS = 50


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _coerce_datetime(value: Any) -> datetime | None:
    """Return a timezone-aware UTC datetime, or None when it cannot be parsed."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _age_seconds(now: datetime, value: Any) -> float | None:
    moment = _coerce_datetime(value)
    if moment is None:
        return None
    return (now - moment).total_seconds()


def _duration_seconds(start: Any, end: Any) -> float | None:
    started = _coerce_datetime(start)
    ended = _coerce_datetime(end)
    if started is None or ended is None:
        return None
    return (ended - started).total_seconds()


def _summary(values: Sequence[float]) -> dict[str, float | None]:
    if not values:
        return {"max": None, "median": None, "count": 0}
    return {
        "max": round(max(values), 3),
        "median": round(median(values), 3),
        "count": len(values),
    }


@dataclass(frozen=True)
class DispatchSLOReport:
    """Immutable, read-only dispatch SLO projection for one workspace."""

    workspace_id: str
    status: str
    reason_codes: tuple[str, ...]
    warnings: tuple[str, ...]
    generated_at: str
    thresholds: Mapping[str, Any]
    missions: Mapping[str, Any]
    waves: Mapping[str, Any]
    read_only: bool = True
    execution_authority_granted: bool = False
    automatic_retry_permitted: bool = False
    publish_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "status": self.status,
            "degraded": self.status != OK,
            "blocked": self.status == BLOCKED,
            "reason_codes": list(self.reason_codes),
            "warnings": list(self.warnings),
            "generated_at": self.generated_at,
            "thresholds": dict(self.thresholds),
            "missions": dict(self.missions),
            "waves": dict(self.waves),
            "read_only": bool(self.read_only),
            "execution_authority_granted": bool(self.execution_authority_granted),
            "automatic_retry_permitted": bool(self.automatic_retry_permitted),
            "publish_authority_granted": bool(self.publish_authority_granted),
        }


def _counts(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        status = _text(row.get("status")) or "unknown"
        counts[status] = counts.get(status, 0) + 1
    return dict(sorted(counts.items()))


def project_dispatch_slo(
    missions: Sequence[Mapping[str, Any]],
    waves: Sequence[Mapping[str, Any]],
    *,
    workspace_id: str,
    now: datetime,
    stale_mission_seconds: float = DEFAULT_STALE_MISSION_SECONDS,
    slow_wave_seconds: float = DEFAULT_SLOW_WAVE_SECONDS,
    max_active_missions: int = DEFAULT_MAX_ACTIVE_MISSIONS,
    missions_truncated: bool = False,
    waves_truncated: bool = False,
) -> DispatchSLOReport:
    """Project dispatch SLOs from already-fetched, bounded mission and wave rows.

    ``missions`` and ``waves`` are the only inputs. Callers fetch them with a
    hard limit so the read stays bounded; ``*_truncated`` records that the
    window was cut, which makes every count a lower bound rather than a lie.
    """
    moment = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)

    warnings: list[str] = []
    if missions_truncated:
        warnings.append(WARNING_MISSIONS_TRUNCATED)
    if waves_truncated:
        warnings.append(WARNING_WAVES_TRUNCATED)
    unparseable = 0

    mission_statuses = [_text(row.get("status")) for row in missions]
    active_missions = [
        row for row, status in zip(missions, mission_statuses)
        if status in ACTIVE_MISSION_STATUSES
    ]
    blocked_missions = [
        row for row, status in zip(missions, mission_statuses)
        if status in BLOCKED_MISSION_STATUSES
    ]
    paused_missions = [
        row for row, status in zip(missions, mission_statuses)
        if status in PAUSED_MISSION_STATUSES
    ]
    terminal_missions = [
        row for row, status in zip(missions, mission_statuses)
        if status in TERMINAL_MISSION_STATUSES
    ]

    unresolved_ages: list[float] = []
    oldest_mission: Mapping[str, Any] | None = None
    oldest_age: float | None = None
    stale_missions: list[Mapping[str, Any]] = []
    for row in active_missions + blocked_missions:
        age = _age_seconds(moment, row.get("created_at"))
        if age is None:
            unparseable += 1
        else:
            unresolved_ages.append(age)
            if oldest_age is None or age > oldest_age:
                oldest_age, oldest_mission = age, row
        if row.get("status") in ACTIVE_MISSION_STATUSES:
            idle = _age_seconds(moment, row.get("updated_at"))
            if idle is None:
                unparseable += 1
            elif idle > stale_mission_seconds:
                stale_missions.append(row)

    wave_statuses = [_text(row.get("status")) for row in waves]
    active_waves = [
        row for row, status in zip(waves, wave_statuses)
        if status in ACTIVE_WAVE_STATUSES
    ]
    terminal_waves = [
        row for row, status in zip(waves, wave_statuses)
        if status in TERMINAL_WAVE_STATUSES
    ]
    outcome_unknown_waves = [
        row for row, status in zip(waves, wave_statuses)
        if status in OUTCOME_UNKNOWN_WAVE_STATUSES
    ]

    completed_durations: list[float] = []
    slow_wave_count = 0
    for row in terminal_waves:
        duration = _duration_seconds(row.get("created_at"), row.get("updated_at"))
        if duration is None:
            unparseable += 1
            continue
        completed_durations.append(duration)
        if duration > slow_wave_seconds:
            slow_wave_count += 1
    active_wave_ages: list[float] = []
    for row in active_waves:
        age = _age_seconds(moment, row.get("created_at"))
        if age is None:
            unparseable += 1
            continue
        active_wave_ages.append(age)
        if age > slow_wave_seconds:
            slow_wave_count += 1

    if unparseable:
        warnings.append(WARNING_TIMESTAMPS_UNPARSEABLE)

    reason_codes: list[str] = []
    if blocked_missions:
        reason_codes.append(REASON_BLOCKED_MISSION)
    if outcome_unknown_waves:
        reason_codes.append(REASON_OUTCOME_UNKNOWN)
    if stale_missions:
        reason_codes.append(REASON_STALE_MISSION)
    if slow_wave_count:
        reason_codes.append(REASON_SLOW_WAVE)
    if len(active_missions) > max_active_missions:
        reason_codes.append(REASON_ACTIVE_BACKLOG)

    if blocked_missions or outcome_unknown_waves:
        status = BLOCKED
    elif reason_codes:
        status = DEGRADED
    else:
        status = OK

    oldest_mission_id = None
    oldest_mission_status = None
    if oldest_mission is not None:
        oldest_mission_id = _text(oldest_mission.get("mission_id")) or None
        oldest_mission_status = _text(oldest_mission.get("status")) or None

    missions_block = {
        "sampled": len(missions),
        "truncated": bool(missions_truncated),
        "counts_by_status": _counts(missions),
        "active": len(active_missions),
        "blocked": len(blocked_missions),
        "paused": len(paused_missions),
        "terminal": len(terminal_missions),
        "stale": len(stale_missions),
        "age_seconds": _summary(unresolved_ages),
        "oldest_mission_id": oldest_mission_id,
        "oldest_mission_status": oldest_mission_status,
    }
    waves_block = {
        "sampled": len(waves),
        "truncated": bool(waves_truncated),
        "counts_by_status": _counts(waves),
        "active": len(active_waves),
        "terminal": len(terminal_waves),
        "outcome_unknown": len(outcome_unknown_waves),
        "slow": slow_wave_count,
        "duration_seconds": _summary(completed_durations),
        "active_age_seconds": _summary(active_wave_ages),
    }
    thresholds_block = {
        "stale_mission_seconds": float(stale_mission_seconds),
        "slow_wave_seconds": float(slow_wave_seconds),
        "max_active_missions": int(max_active_missions),
    }
    return DispatchSLOReport(
        workspace_id=workspace_id,
        status=status,
        reason_codes=tuple(reason_codes),
        warnings=tuple(warnings),
        generated_at=moment.isoformat(),
        thresholds=thresholds_block,
        missions=missions_block,
        waves=waves_block,
    )
