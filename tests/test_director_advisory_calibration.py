"""Advisory (graded) calibration series and its use in candidate ranking."""

from __future__ import annotations

from datetime import datetime, timezone

from services.director.cognition import (
    ADVISORY_CALIBRATION_VERSION,
    AdvisoryCalibrationSeries,
    DirectorCognitionEngine,
)
from services.director.cognition.learning_signals import (
    GRADE_STRONG,
    GRADE_UNUSABLE,
    LearningLabel,
    Signal,
)
from services.director.models import Authority, Health, Observation, Risk, Sector, Status, Task


def _label(*, mission_id: str, task_id: str, score: float, success: bool) -> LearningLabel:
    return LearningLabel(
        mission_id=mission_id,
        task_id=task_id,
        grade=GRADE_STRONG if success else GRADE_UNUSABLE,
        score=score,
        executed_signals=3,
        success=success,
    )


def _task(task_id: str, *, capability: str, confidence: float = 0.8) -> Task:
    return Task(
        id=task_id,
        sector=Sector.CONTENT,
        description=f"Task {task_id}",
        capability=capability,
        authority=Authority.AUTO,
        risk=Risk.LOW,
        status=Status.PLANNED,
        confidence=confidence,
        impact_score=50.0,
        mission_priority=50.0,
        sources=["content-engine"],
        goal_ids=[],
    )


def _observation() -> Observation:
    return Observation(
        source="content-engine",
        sector=Sector.CONTENT,
        status=Health.NOMINAL,
        metrics={},
        issues=[],
        timestamp=datetime.now(timezone.utc),
    )


def test_series_records_labels_and_reports_advisory_only_summary():
    series = AdvisoryCalibrationSeries(min_scope_samples=3)
    assert series.record_label(
        _label(mission_id="m1", task_id="t1", score=0.8, success=True),
        capability="content.write",
        sector="content",
        risk="low",
    )
    summary = series.summary()
    assert summary["version"] == ADVISORY_CALIBRATION_VERSION
    assert summary["authority"] == "advisory_only"
    assert summary["counts_as_verification"] is False
    assert summary["grants_publish_authority"] is False
    assert summary["verification_status"] == "not_verified"
    assert summary["ingested"] == 1
    assert summary["sample_count"] == 1


def test_series_rejects_unexecuted_and_duplicate_labels():
    series = AdvisoryCalibrationSeries(min_scope_samples=3)
    unexecuted = LearningLabel(
        mission_id="m1",
        task_id="t1",
        grade=GRADE_UNUSABLE,
        score=0.0,
        executed_signals=0,
        success=False,
    )
    assert series.record_label(unexecuted) is False
    label = _label(mission_id="m1", task_id="t2", score=0.7, success=True)
    assert series.record_label(label) is True
    assert series.record_label(label) is False
    summary = series.summary()
    assert summary["ingested"] == 1
    assert summary["skipped"] == 2


def test_series_calibrates_only_after_scope_threshold():
    series = AdvisoryCalibrationSeries(min_scope_samples=3)
    first = series.calibrate(0.8, capability="content.write", sector="content", risk="low")
    assert first.applied is False
    for index in range(3):
        series.record_label(
            _label(mission_id="m1", task_id=f"t{index}", score=0.8, success=True),
            capability="content.write",
            sector="content",
            risk="low",
        )
    result = series.calibrate(0.8, capability="content.write", sector="content", risk="low")
    assert result.applied is True
    assert result.state.startswith("scoped_")
    assert result.value >= 0.8
    assert result.grants_publish_authority is False
    assert result.verification_status == "not_verified"


def test_engine_ranking_consults_advisory_series_without_touching_verified():
    engine = DirectorCognitionEngine(mode="shadow")
    verified_before = engine.scoped_calibrator.summary()

    strong_task = _task("strong", capability="content.write")
    weak_task = _task("weak", capability="content.review")
    for index in range(8):
        engine.record_task_advisory_label(
            strong_task,
            _label(mission_id="m1", task_id=f"strong-{index}", score=0.8, success=True),
        )
        engine.record_task_advisory_label(
            weak_task,
            _label(mission_id="m1", task_id=f"weak-{index}", score=0.8, success=False),
        )

    cycle = engine.build_cycle(
        tasks=[weak_task, strong_task],
        observations={"content-engine": _observation()},
        health={"score": 95, "status": "nominal"},
        goals={},
        # Equal base priority: only the advisory tie-break may reorder.
        base_priority_fn=lambda task: 50.0,
    )

    by_id = {candidate.candidate_id: candidate for candidate in cycle.trace.candidates}
    assert by_id["strong"].advisory_calibration_applied is True
    assert by_id["weak"].advisory_calibration_applied is True
    assert (
        by_id["strong"].advisory_calibrated_confidence
        > by_id["weak"].advisory_calibrated_confidence
    )
    # Advisory confidence re-orders the tie: the strong capability goes first.
    assert cycle.trace.chosen_task_ids == ("strong", "weak")

    # Verified calibration is a different series and must be untouched.
    assert engine.scoped_calibrator.summary() == verified_before
    assert cycle.advisory_calibration["series"] == "advisory_graded"


def test_engine_without_advisory_labels_keeps_default_order():
    engine = DirectorCognitionEngine(mode="shadow")
    tasks = [_task("low", capability="content.write"), _task("high", capability="content.review")]
    cycle = engine.build_cycle(
        tasks=tasks,
        observations={"content-engine": _observation()},
        health={"score": 95, "status": "nominal"},
        goals={},
        base_priority_fn=lambda task: 10.0 if task.id == "low" else 90.0,
    )
    assert cycle.trace.chosen_task_ids == ("high", "low")
    assert all(
        candidate.advisory_calibration_applied is False
        for candidate in cycle.trace.candidates
        if candidate.kind == "task"
    )
    assert cycle.advisory_calibration["ingested"] == 0


def test_record_graded_signals_joins_grading_and_advisory_series():
    engine = DirectorCognitionEngine(mode="shadow")
    task = _task("t1", capability="content.write")
    signals = [
        Signal("summary_present", True),
        Signal("sources_resolve", True),
        Signal("rubric_satisfied", True),
    ]
    assert engine.record_graded_signals(task, signals, mission_id="m1") is True
    summary = engine.advisory_calibration.summary()
    assert summary["ingested"] == 1
    # One label is below the threshold, so it cannot move a ranking yet.
    result = engine.advisory_calibration.calibrate(
        0.8, capability="content.write", sector="content", risk="low"
    )
    assert result.applied is False


def test_task_scoped_advisory_label_respects_engine_workspace_scope():
    engine = DirectorCognitionEngine(mode="shadow", workspace_id="ws-1")
    other_task = _task("other", capability="content.write")
    other_task.workspace_id = "ws-2"
    label = _label(mission_id="m1", task_id="t1", score=0.8, success=True)
    assert engine.record_task_advisory_label(other_task, label) is False
    assert engine.advisory_calibration.summary()["ingested"] == 0
