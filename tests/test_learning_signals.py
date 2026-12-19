"""Graded learning signals never become verification authority."""
from __future__ import annotations

import pytest

from services.director.cognition.learning_signals import (
    GRADE_STRONG,
    GRADE_UNUSABLE,
    GRADE_USABLE,
    GRADE_WEAK,
    LearningSignalError,
    Signal,
    grade_learning_signal,
    signals_from_checks,
)


def _label(*signals: Signal):
    return grade_learning_signal(mission_id="mission-1", task_id="task-1", signals=signals)


def test_no_signals_is_unusable():
    label = _label()

    assert label.grade == GRADE_UNUSABLE
    assert label.success is False
    assert "no_signals_supplied" in label.reason_codes


def test_all_unavailable_signals_are_unusable():
    label = _label(Signal("artifact_parses", None), Signal("rubric_satisfied", None))

    assert label.grade == GRADE_UNUSABLE
    assert label.executed_signals == 0
    assert "no_executed_signals" in label.reason_codes


def test_three_passes_grade_strong():
    label = _label(
        Signal("artifact_parses", True),
        Signal("rubric_satisfied", True),
        Signal("independent_agreement", True),
    )

    assert label.grade == GRADE_STRONG
    assert label.score == 1.0
    assert label.success is True


def test_single_pass_cannot_exceed_weak():
    label = _label(Signal("artifact_parses", True))

    assert label.grade == GRADE_WEAK
    assert label.success is False
    assert "insufficient_executed_signals" in label.reason_codes


def test_two_of_three_passes_is_usable():
    label = _label(
        Signal("artifact_parses", True),
        Signal("rubric_satisfied", True),
        Signal("sources_resolve", False),
    )

    assert label.grade == GRADE_USABLE
    assert label.success is True


def test_one_of_three_passes_is_weak():
    label = _label(
        Signal("artifact_parses", True),
        Signal("rubric_satisfied", False),
        Signal("sources_resolve", False),
    )

    assert label.grade == GRADE_WEAK
    assert label.success is False


def test_zero_passes_is_unusable():
    label = _label(Signal("a", False), Signal("b", False), Signal("c", False))

    assert label.grade == GRADE_UNUSABLE
    assert label.success is False


def test_failed_critical_signal_forces_unusable():
    label = _label(
        Signal("artifact_parses", True),
        Signal("rubric_satisfied", True),
        Signal("safety_violation", False, critical=True),
    )

    assert label.grade == GRADE_UNUSABLE
    assert label.success is False
    assert "critical_signal_failed" in label.reason_codes


def test_unavailable_signal_is_recorded_but_not_counted_as_pass():
    label = _label(
        Signal("artifact_parses", True),
        Signal("rubric_satisfied", True),
        Signal("independent_agreement", None),
    )

    assert label.executed_signals == 2
    assert label.score == 1.0
    assert "signal_unavailable" in label.reason_codes


def test_label_never_grants_publish_authority_or_claims_verification():
    label = _label(Signal("a", True), Signal("b", True), Signal("c", True))

    assert label.grants_publish_authority is False
    assert label.verification_status == "not_verified"
    view = label.to_operator_view()
    assert view["grants_publish_authority"] is False
    assert view["verification_status"] == "not_verified"


def test_signals_from_checks_marks_critical_names():
    signals = signals_from_checks({"a": True, "b": None}, critical=["b"])

    assert [signal.critical for signal in signals] == [False, True]
    assert signals[1].passed is None


def test_mission_identity_is_required():
    with pytest.raises(LearningSignalError):
        grade_learning_signal(mission_id="", task_id="task-1", signals=[Signal("a", True)])


def test_usable_for_calibration_tracks_grade():
    usable = _label(Signal("a", True), Signal("b", True))
    weak = _label(Signal("a", True))

    assert usable.usable_for_calibration is True
    assert weak.usable_for_calibration is False
