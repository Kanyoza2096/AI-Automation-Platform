"""Bounded, read-only dispatch SLO projection for Director missions.

The existing health surfaces are capability/sector shaped: they describe whether
an engine *could* run, not whether admitted missions are actually moving. A
stalled or blocked mission therefore raises no alarm. This module derives a
fleet-level dispatch view from bounded rows the caller already read.

It is pure and advisory. It does not read stores, dispatch work, retry a wave,
or grant execution or publish authority. A blocked/outcome_unknown signal is
never relabelled success and never authorises an automatic retry.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

SLO_HEALTHY = "healthy"
SLO_DEGRADED = "degraded"
SLO_BLOCKED = "blocked"

REASON_MISSION_STALLED = "mission_stalled"
REASON_MISSION_STUCK = "mission_stuck"
REASON_MISSIONS_BLOCKED = "missions_blocked"
REASON_WAVE_SLOW = "wave_slow"
REASON_WAVE_STUCK = "wave_stuck"
REASON_OUTCOME_UNKNOWN = "outcome_unknown_present"

ACTIVE_MISSION_STATUSES = frozenset(
    {"admitted", "queued", "running", "awaiting_review", "paused", "needs_reconciliation"}
)
# ``needs_reconciliation`` is the durable uncertain state. It can never close
# itself and only an operator route resolves it, so it counts as blocked.
BLOCKED_MISSION_STATUSES = frozenset({"needs_reconciliation"})
ACTIVE_WAVE_STATUSES = frozenset({"admitted", "running", "cancel_requested"})

_SEVERITY_HEALTHY = 0
_SEVERITY_DEGRADED = 1
_SEVERITY_BLOCKED = 2
_MAX_IDS = 10


class DispatchSLOContractError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _positive(value: Any, *, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise DispatchSLOContractError(f"{name}_invalid") from None
    if number <= 0:
        raise DispatchSLOContractError(f"{name}_must_be_positive")
    return number


@dataclass(frozen=True)
class DispatchSLOThresholds:
    """Operator-tunable alert thresholds; stricter than a single fixed constant."""

    stalled_mission_age_seconds: float = 1800.0
    stuck_mission_age_seconds: float = 7200.0
    slow_wave_seconds: float = 120.0
    stuck_wave_seconds: float = 300.0
    blocked_mission_count_blocked: int = 1

    def __post_init__(self) -> None:
        stalled = _positive(self.stalled_mission_age_seconds, name="stalled_mission_age_seconds")
        stuck = _positive(self.stuck_mission_age_seconds, name="stuck_mission_age_seconds")
        slow = _positive(self.slow_wave_seconds, name="slow_wave_seconds")
        stuck_wave = _positive(self.stuck_wave_seconds, name="stuck_wave_seconds")
        if stalled > stuck:
            raise DispatchSLOContractError("stalled_mission_age_exceeds_stuck_age")
        if slow > stuck_wave:
            raise DispatchSLOContractError("slow_wave_exceeds_stuck_wave")
        count = self.blocked_mission_count_blocked
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise DispatchSLOContractError("blocked_mission_count_blocked_invalid")
        object.__setattr__(self, "stalled_mission_age_seconds", stalled)
        object.__setattr__(self, "stuck_mission_age_seconds", stuck)
        object.__setattr__(self, "slow_wave_seconds", slow)
        object.__setattr__(self, "stuck_wave_seconds", stuck_wave)

    def to_dict(self) -> dict[str, float | int]:
        return {
            "stalled_mission_age_seconds": self.stalled_mission_age_seconds,
            "stuck_mission_age_seconds": self.stuck_mission_age_seconds,
            "slow_wave_seconds": self.slow_wave_seconds,
            "stuck_wave_seconds": self.stuck_wave_seconds,
            "blocked_mission_count_blocked": self.blocked_mission_count_blocked,
        }


@dataclass(frozen=True)
class DispatchSLOReport:
    status: str
    degraded: bool
    blocked: bool
    reason_codes: tuple[str, ...]
    generated_at: str
    missions_scanned: int
    waves_scanned: int
    missions_truncated: bool
    waves_truncated: bool
    active_mission_count: int
    blocked_mission_count: int
    blocked_mission_ids: tuple[str, ...]
    stalled_mission_count: int
    stuck_mission_count: int
    oldest_active_mission_age_seconds: float | None
    outcome_unknown_count: int
    outcome_unknown_wave_ids: tuple[str, ...]
    max_wave_duration_seconds: float | None
    slow_wave_count: int
    stuck_wave_count: int
    thresholds: DispatchSLOThresholds
    read_only: bool = True
    automatic_retry_permitted: bool = False
    execution_authority_granted: bool = False
    publish_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "degraded": bool(self.degraded),
            "blocked": bool(self.blocked),
            "reason_codes": list(self.reason_codes),
            "generated_at": self.generated_at,
            "missions_scanned": int(self.missions_scanned),
            "waves_scanned": int(self.waves_scanned),
            "missions_truncated": bool(self.missions_truncated),
            "waves_truncated": bool(self.waves_truncated),
            "active_mission_count": int(self.active_mission_count),
            "blocked_mission_count": int(self.blocked_mission_count),
            "blocked_mission_ids": list(self.blocked_mission_ids),
            "stalled_mission_count": int(self.stalled_mission_count),
            "stuck_mission_count": int(self.stuck_mission_count),
            "oldest_active_mission_age_seconds": self.oldest_active_mission_age_seconds,
            "outcome_unknown_count": int(self.outcome_unknown_count),
            "outcome_unknown_wave_ids": list(self.outcome_unknown_wave_ids),
            "max_wave_duration_seconds": self.max_wave_duration_seconds,
            "slow_wave_count": int(self.slow_wave_count),
            "stuck_wave_count": int(self.stuck_wave_count),
            "thresholds": self.thresholds.to_dict(),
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


def _wave_is_outcome_unknown(wave: Mapping[str, Any]) -> bool:
    if _text(wave.get("status")) == "needs_reconciliation":
        return True
    if _text(wave.get("recovery_classification")) == "outcome_unknown":
        return True
    summary = _mapping(wave.get("result_summary"))
    for result in summary.get("results") or ():
        if _text(_mapping(result).get("status")) == "outcome_unknown":
            return True
    for agent in wave.get("agents") or ():
        if _text(_mapping(agent).get("status")) == "outcome_unknown":
            return True
    return False


def _append_max(items: list[str], value: str) -> None:
    if value and len(items) < _MAX_IDS:
        items.append(value)


def build_dispatch_slo_report(
    *,
    missions: Sequence[Mapping[str, Any]] | None = None,
    waves: Sequence[Mapping[str, Any]] | None = None,
    now: datetime | str | None = None,
    thresholds: DispatchSLOThresholds | None = None,
    missions_truncated: bool = False,
    waves_truncated: bool = False,
) -> DispatchSLOReport:
    """Derive a bounded dispatch SLO view from already-read mission/wave rows."""

    threshold_set = thresholds or DispatchSLOThresholds()
    now_dt = _coerce_datetime(now) or datetime.now(timezone.utc)
    mission_rows = list(missions or ())
    wave_rows = list(waves or ())

    active_count = 0
    blocked_count = 0
    blocked_ids: list[str] = []
    stalled_count = 0
    stuck_count = 0
    ages: list[float] = []

    for mission in mission_rows:
        row = _mapping(mission)
        status = _text(row.get("status"))
        if status not in ACTIVE_MISSION_STATUSES:
            continue
        active_count += 1
        if status in BLOCKED_MISSION_STATUSES:
            blocked_count += 1
            _append_max(blocked_ids, _text(row.get("mission_id")))
        started = _coerce_datetime(row.get("created_at"))
        if started is None:
            continue
        age = max(0.0, (now_dt - started).total_seconds())
        ages.append(age)
        if age >= threshold_set.stuck_mission_age_seconds:
            stuck_count += 1
        elif age >= threshold_set.stalled_mission_age_seconds:
            stalled_count += 1

    slow_wave_count = 0
    stuck_wave_count = 0
    outcome_unknown_count = 0
    outcome_unknown_ids: list[str] = []
    durations: list[float] = []

    for wave in wave_rows:
        row = _mapping(wave)
        status = _text(row.get("status"))
        started = _coerce_datetime(row.get("created_at"))
        if started is not None:
            if status in ACTIVE_WAVE_STATUSES:
                ended = now_dt
            else:
                ended = _coerce_datetime(row.get("updated_at")) or now_dt
            duration = max(0.0, (ended - started).total_seconds())
            durations.append(duration)
            if duration >= threshold_set.stuck_wave_seconds:
                stuck_wave_count += 1
            elif duration >= threshold_set.slow_wave_seconds:
                slow_wave_count += 1
        if _wave_is_outcome_unknown(row):
            outcome_unknown_count += 1
            _append_max(outcome_unknown_ids, _text(row.get("wave_id")))

    reason_codes: list[str] = []
    severity = _SEVERITY_HEALTHY
    if stalled_count:
        reason_codes.append(REASON_MISSION_STALLED)
        severity = max(severity, _SEVERITY_DEGRADED)
    if stuck_count:
        reason_codes.append(REASON_MISSION_STUCK)
        severity = max(severity, _SEVERITY_BLOCKED)
    if blocked_count:
        reason_codes.append(REASON_MISSIONS_BLOCKED)
        blocked_level = (
            _SEVERITY_BLOCKED
            if blocked_count >= threshold_set.blocked_mission_count_blocked
            else _SEVERITY_DEGRADED
        )
        severity = max(severity, blocked_level)
    if slow_wave_count:
        reason_codes.append(REASON_WAVE_SLOW)
        severity = max(severity, _SEVERITY_DEGRADED)
    if stuck_wave_count:
        reason_codes.append(REASON_WAVE_STUCK)
        severity = max(severity, _SEVERITY_BLOCKED)
    if outcome_unknown_count:
        reason_codes.append(REASON_OUTCOME_UNKNOWN)
        severity = max(severity, _SEVERITY_BLOCKED)

    status = {
        _SEVERITY_HEALTHY: SLO_HEALTHY,
        _SEVERITY_DEGRADED: SLO_DEGRADED,
        _SEVERITY_BLOCKED: SLO_BLOCKED,
    }[severity]

    return DispatchSLOReport(
        status=status,
        degraded=status != SLO_HEALTHY,
        blocked=status == SLO_BLOCKED,
        reason_codes=tuple(reason_codes),
        generated_at=now_dt.isoformat(),
        missions_scanned=len(mission_rows),
        waves_scanned=len(wave_rows),
        missions_truncated=bool(missions_truncated),
        waves_truncated=bool(waves_truncated),
        active_mission_count=active_count,
        blocked_mission_count=blocked_count,
        blocked_mission_ids=tuple(blocked_ids),
        stalled_mission_count=stalled_count,
        stuck_mission_count=stuck_count,
        oldest_active_mission_age_seconds=max(ages) if ages else None,
        outcome_unknown_count=outcome_unknown_count,
        outcome_unknown_wave_ids=tuple(outcome_unknown_ids),
        max_wave_duration_seconds=max(durations) if durations else None,
        slow_wave_count=slow_wave_count,
        stuck_wave_count=stuck_wave_count,
        thresholds=threshold_set,
    )
