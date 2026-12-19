"""Graded learning signals: cheap labels without verification authority.

The Director cannot learn while the only admissible label is a canonical
verification outcome, because canonical verification is structurally blocked
(no workspace/mission/task-scoped evidence producer is connected). Calibration
therefore never receives a sample and every confidence stays raw.

This module supplies the missing tier: a *graded* label derived from cheap,
deterministic signals - the artifact parses, the rubric is satisfied, sources
resolve, an independent check agrees. It is explicitly **not** verification:

* ``verification_status`` is always ``"not_verified"``;
* ``grants_publish_authority`` is always ``False``;
* a label may only feed calibration and selection, never a PASS.

The grade is deliberately conservative. Thin evidence cannot grade above
``weak``, a failed critical signal drops to ``unusable``, and nothing with fewer
than two executed signals is ever ``usable``.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

LEARNING_SIGNAL_SCHEMA = "kdo.director.learning-label.v1"

GRADE_UNUSABLE = "unusable"
GRADE_WEAK = "weak"
GRADE_USABLE = "usable"
GRADE_STRONG = "strong"

GRADES = (GRADE_UNUSABLE, GRADE_WEAK, GRADE_USABLE, GRADE_STRONG)

MIN_EXECUTED_FOR_USABLE = 2
MIN_EXECUTED_FOR_STRONG = 3
STRONG_SCORE = 0.9
USABLE_SCORE = 0.66
WEAK_SCORE = 0.33

VERIFICATION_NOT_PERFORMED = "not_verified"


class LearningSignalError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _text(value: Any, *, name: str, limit: int = 200) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw:
        raise LearningSignalError(f"{name}_required")
    if len(raw) > limit:
        raise LearningSignalError(f"{name}_too_long")
    return raw


@dataclass(frozen=True)
class Signal:
    """One cheap, deterministic check.

    ``passed is None`` means the check was unavailable or not run. An
    unavailable check is never counted as a pass.
    """

    name: str
    passed: bool | None
    critical: bool = False
    detail: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _text(self.name, name="signal_name", limit=64).lower())
        if self.passed is not None and not isinstance(self.passed, bool):
            raise LearningSignalError("signal_passed_invalid")
        if not isinstance(self.critical, bool):
            raise LearningSignalError("signal_critical_invalid")
        object.__setattr__(self, "detail", "" if self.detail is None else str(self.detail)[:300])

    def to_operator_view(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "critical": self.critical, "detail": self.detail}


@dataclass(frozen=True)
class LearningLabel:
    mission_id: str
    task_id: str
    grade: str
    score: float
    executed_signals: int
    success: bool
    signals: tuple[Signal, ...] = ()
    reason_codes: tuple[str, ...] = ()
    schema_version: str = LEARNING_SIGNAL_SCHEMA

    @property
    def grants_publish_authority(self) -> bool:
        return False

    @property
    def verification_status(self) -> str:
        return VERIFICATION_NOT_PERFORMED

    @property
    def usable_for_calibration(self) -> bool:
        return self.grade in (GRADE_USABLE, GRADE_STRONG)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "grade": self.grade,
            "score": round(float(self.score), 4),
            "executed_signals": self.executed_signals,
            "success": self.success,
            "usable_for_calibration": self.usable_for_calibration,
            "verification_status": self.verification_status,
            "grants_publish_authority": self.grants_publish_authority,
            "reason_codes": list(self.reason_codes),
            "signals": [signal.to_operator_view() for signal in self.signals],
        }


def signals_from_checks(
    checks: Mapping[str, bool | None], *, critical: Iterable[str] = ()
) -> tuple[Signal, ...]:
    critical_names = {str(name).strip().lower() for name in critical}
    return tuple(
        Signal(name=name, passed=value, critical=str(name).strip().lower() in critical_names)
        for name, value in checks.items()
    )


def grade_learning_signal(
    *,
    mission_id: str,
    task_id: str,
    signals: Iterable[Signal],
) -> LearningLabel:
    """Derive a conservative grade from executed signals."""

    mission = _text(mission_id, name="label_mission_id", limit=128)
    task = _text(task_id, name="label_task_id", limit=128)
    ordered = tuple(signals or ())
    if not ordered:
        return LearningLabel(
            mission_id=mission,
            task_id=task,
            grade=GRADE_UNUSABLE,
            score=0.0,
            executed_signals=0,
            success=False,
            reason_codes=("no_signals_supplied",),
        )

    executed = tuple(signal for signal in ordered if signal.passed is not None)
    reasons: list[str] = []

    if not executed:
        return LearningLabel(
            mission_id=mission,
            task_id=task,
            grade=GRADE_UNUSABLE,
            score=0.0,
            executed_signals=0,
            success=False,
            signals=ordered,
            reason_codes=("no_executed_signals",),
        )

    if any(signal.critical and signal.passed is False for signal in executed):
        return LearningLabel(
            mission_id=mission,
            task_id=task,
            grade=GRADE_UNUSABLE,
            score=0.0,
            executed_signals=len(executed),
            success=False,
            signals=ordered,
            reason_codes=("critical_signal_failed",),
        )

    score = sum(1 for signal in executed if signal.passed) / len(executed)

    if len(executed) < MIN_EXECUTED_FOR_USABLE:
        grade = GRADE_WEAK
        reasons.append("insufficient_executed_signals")
    elif score >= STRONG_SCORE and len(executed) >= MIN_EXECUTED_FOR_STRONG:
        grade = GRADE_STRONG
    elif score >= USABLE_SCORE:
        grade = GRADE_USABLE
    elif score >= WEAK_SCORE:
        grade = GRADE_WEAK
    else:
        grade = GRADE_UNUSABLE

    if any(signal.passed is None for signal in ordered):
        reasons.append("signal_unavailable")

    return LearningLabel(
        mission_id=mission,
        task_id=task,
        grade=grade,
        score=score,
        executed_signals=len(executed),
        success=grade in (GRADE_USABLE, GRADE_STRONG),
        signals=ordered,
        reason_codes=tuple(sorted(set(reasons))),
    )
