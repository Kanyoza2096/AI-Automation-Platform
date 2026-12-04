"""Advanced Director cognition tests: scoped calibration, learning, attribution,
forecasting, planning, meta-cognition and engine integration."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.director.cognition.calibration import ScopedConfidenceCalibrator
from services.director.cognition.causality import OutcomeAttributor
from services.director.cognition.engine import DirectorCognitionEngine
from services.director.cognition.forecast import ForecastModel
from services.director.cognition.learning import UtilityWeightLearner
from services.director.cognition.memory import OutcomeRecord
from services.director.cognition.planning import PlanEvaluator
from services.director.cognition.trace import DecisionCandidate
from services.director.cognition.utility import UtilityWeights
from services.director.models import (
    Authority,
    Goal,
    Health,
    Observation,
    Risk,
    Sector,
    Status,
    Task,
)


def _task(
    task_id: str,
    *,
    capability: str = "optimize_content_schedule",
    sector: Sector = Sector.CONTENT,
    impact: float = 85.0,
    mission: float = 80.0,
    confidence: float = 0.9,
    risk: Risk = Risk.LOW,
    authority: Authority = Authority.AUTO,
    status: Status = Status.PLANNED,
    depends_on: tuple[str, ...] = (),
    sources: tuple[str, ...] = ("content-engine",),
) -> Task:
    return Task(
        id=task_id,
        sector=sector,
        description=f"Task {task_id}",
        capability=capability,
        authority=authority,
        risk=risk,
        status=status,
        confidence=confidence,
        impact_score=impact,
        mission_priority=mission,
        depends_on=list(depends_on),
        sources=list(sources),
    )


def _observation(value: float = 100.0, *, status: Health = Health.NOMINAL) -> Observation:
    return Observation(
        source="content-engine",
        sector=Sector.CONTENT,
        status=status,
        timestamp=datetime.now(timezone.utc),
        metrics={"engagement": value},
    )


def _record(
    record_id: str,
    *,
    outcome: str,
    capability: str = "cap",
    evidence_state: str = "present",
    risk: str = "low",
    confidence: float = 0.8,
    features: dict | None = None,
) -> OutcomeRecord:
    return OutcomeRecord(
        record_id=record_id,
        timestamp=datetime.now(timezone.utc),
        task_id=record_id,
        trace_id=None,
        cycle_id=None,
        capability=capability,
        sector="content",
        target=None,
        description="",
        outcome=outcome,
        verified=outcome == "verified",
        raw_confidence=confidence,
        calibrated_confidence=confidence,
        utility_score=70.0,
        evidence_state=evidence_state,
        risk=risk,
        authority="auto",
        duration_ms=0.0,
        error_class=None,
        utility_features=features or {},
    )


def _candidate(task_id: str, utility: float, **overrides) -> DecisionCandidate:
    values = {
        "candidate_id": task_id,
        "kind": "task",
        "capability": "cap",
        "sector": "content",
        "description": task_id,
        "authority": "auto",
        "risk": "low",
        "task_status": "planned",
        "confidence": 0.9,
        "impact_score": 80.0,
        "mission_priority": 80.0,
        "evidence_quality": 0.8,
        "evidence_basis": "fresh_healthy_observer",
        "reversibility": 1.0,
        "blast_radius": 1,
        "base_priority": utility,
        "advisory_score": utility,
        "selection_score": utility,
        "task_id": task_id,
        "calibrated_confidence": 0.9,
        "utility_score": utility,
    }
    values.update(overrides)
    return DecisionCandidate(**values)


def test_scoped_calibration_prefers_capability_scope_when_ready():
    calibrator = ScopedConfidenceCalibrator(min_scope_samples=3)
    for _ in range(6):
        calibrator.record(0.8, True, capability="cap-a", sector="content", risk="low")
    result = calibrator.calibrate(0.8, capability="cap-a", sector="content", risk="low")
    assert result.state.startswith("scoped_capability_sector_risk:")
    assert result.value > 0.7
    sector_result = calibrator.calibrate(0.8, capability="cap-b", sector="content", risk="low")
    assert sector_result.state.startswith("scoped_sector:")
    global_result = calibrator.calibrate(0.8, capability="cap-c", sector="security", risk="low")
    assert global_result.state.startswith("global:")


def test_scoped_calibration_rebuilds_from_records():
    records = [
        _record(f"r{i}", outcome="verified" if i % 2 == 0 else "ineffective")
        for i in range(8)
    ]
    calibrator = ScopedConfidenceCalibrator(min_scope_samples=3)
    loaded = calibrator.rebuild_from_records([record.to_dict() for record in records])
    summary = calibrator.summary()
    assert loaded == 8
    assert summary["global"]["sample_count"] == 8
    assert summary["scope_count"] > 0


def test_utility_weight_learner_adapts_positive_and_penalty_weights():
    learner = UtilityWeightLearner(min_total_samples=2, min_feature_samples=2)
    high = {
        "impact": 0.95, "mission": 0.9, "confidence": 0.9, "evidence": 0.9,
        "reversibility": 1.0, "memory": 0.8, "goal_alignment": 0.8,
        "reliability": 0.9, "risk": 0.0, "blast_radius": 0.0,
        "uncertainty": 0.1, "cost": 0.0, "forecast_risk": 0.0,
    }
    low = {
        "impact": 0.2, "mission": 0.2, "confidence": 0.2, "evidence": 0.2,
        "reversibility": 0.2, "memory": 0.2, "goal_alignment": 0.2,
        "reliability": 0.2, "risk": 1.0, "blast_radius": 0.8,
        "uncertainty": 0.9, "cost": 0.8, "forecast_risk": 0.9,
    }
    for i in range(3):
        learner.observe(_record(f"s{i}", outcome="verified", features=high))
        learner.observe(_record(f"f{i}", outcome="failed", features=low))
    snapshot = learner.snapshot()
    weights = learner.weights()
    assert snapshot.updated is True
    assert weights.impact > UtilityWeights().impact
    assert weights.risk > UtilityWeights().risk
    assert weights.impact <= 0.40
    assert weights.risk <= 0.40


def test_outcome_attribution_identifies_capability_and_evidence_lift():
    records = []
    for i in range(4):
        records.append(_record(f"good{i}", outcome="verified", capability="good"))
        records.append(_record(f"bad{i}", outcome="failed", capability="bad", evidence_state="stale"))
    report = OutcomeAttributor().analyze(records)
    good = next(group for group in report.capabilities if group.key == "good")
    bad = next(group for group in report.capabilities if group.key == "bad")
    assert good.lift > 0
    assert bad.lift < 0
    assert report.top_drivers
    assert report.capability_reliability("good") > report.capability_reliability("bad")


def test_forecast_model_predicts_health_and_metric_decline():
    model = ForecastModel()
    world = type("World", (), {
        "sectors": {},
        "metric_samples": (),
    })()
    for index, score in enumerate((100.0, 90.0, 80.0)):
        world.metric_samples = (
            type("Sample", (), {"sector": "content", "path": "engagement", "value": 100.0 - index * 10})()
        ,)
        model.observe(world, {"score": score}, now=datetime.now(timezone.utc))
    report = model.forecast(horizon=3)
    metric = model.forecast_metric("content", "engagement", 3)
    assert report.direction == "declining"
    assert report.predicted_health is not None and report.predicted_health < 80.0
    assert metric is not None and metric.predicted < 80.0


def test_goal_gap_detector_preempts_forecast_crossing():
    engine = DirectorCognitionEngine()
    now = datetime.now(timezone.utc)
    for index, value in enumerate((120.0, 110.0, 100.0, 90.0)):
        observation = _observation(value)
        observation.timestamp = now
        world = engine.build_world_model({"content-engine": observation}, {"score": 95, "status": "nominal"})
        engine.observe_forecast(world, {"score": 95, "status": "nominal"}, now=now)
    goal = Goal(
        "g1", "Engagement", "engagement target", Sector.CONTENT,
        metric_path="engagement", target_value=80.0, direction="min",
        capability="optimize_content_schedule",
    )
    gaps = engine.detect_goal_gaps({"g1": goal}, world, forecast_model=engine.forecaster)
    assert len(gaps) == 1
    assert gaps[0].forecasted is True
    assert gaps[0].forecast_value is not None
    assert gaps[0].forecast_value < 80.0


def test_plan_evaluator_promotes_prerequisite_and_blocks_failed_dependency():
    evaluator = PlanEvaluator()
    dependency = _task("dep", impact=10, mission=10, confidence=0.2, sources=("unknown",))
    root = _task("root", depends_on=("dep",))
    candidates = [_candidate("dep", 10.0), _candidate("root", 90.0)]
    report = evaluator.build(
        candidates,
        {"dep": dependency, "root": root},
        root_candidates=[candidates[1]],
        max_actions=5,
    )
    assert report.promoted_task_ids == ("dep",)
    assert report.chosen_task_ids == ("dep", "root")

    failed = _task("dep", status=Status.FAILED)
    blocked = evaluator.build(
        candidates,
        {"dep": failed, "root": root},
        root_candidates=[candidates[1]],
        max_actions=5,
    )
    assert "root" in blocked.blocked_task_ids
    assert blocked.chosen_task_ids == ()


def test_plan_evaluator_applies_capacity():
    evaluator = PlanEvaluator()
    tasks = {f"t{i}": _task(f"t{i}") for i in range(3)}
    candidates = [_candidate(f"t{i}", 90.0 - i) for i in range(3)]
    report = evaluator.build(
        candidates, tasks, root_candidates=candidates, max_actions=2,
    )
    assert len(report.chosen_task_ids) == 2
    assert len(report.capacity_suppressed_ids) == 1


def test_engine_enforce_promotes_dependency_and_exposes_advanced_trace():
    engine = DirectorCognitionEngine(mode="enforce")
    dependency = _task("dep", impact=10, mission=10, confidence=0.2, sources=("unknown",))
    root = _task("root", depends_on=("dep",))
    cycle = engine.build_cycle(
        tasks=[dependency, root],
        observations={"content-engine": _observation()},
        health={"score": 95, "status": "nominal"},
        goals={},
    )
    assert cycle.authoritative is True
    assert cycle.plan.promoted_task_ids == ("dep",)
    assert cycle.trace.chosen_task_ids == ("dep", "root")
    assert cycle.trace.forecast
    assert cycle.trace.plan_candidates
    assert cycle.trace.meta
    assert cycle.trace.learned_weights
    assert cycle.trace.attribution
    assert cycle.trace.scoped_calibration
    dep_candidate = next(c for c in cycle.trace.candidates if c.task_id == "dep")
    assert dep_candidate.admission_reason == "dependency_prerequisite"


def test_engine_records_outcome_features_and_rebuilds_learning_state():
    engine = DirectorCognitionEngine(mode="enforce")
    task = _task("task-1")
    engine.build_cycle(
        tasks=[task],
        observations={"content-engine": _observation()},
        health={"score": 95, "status": "nominal"},
        goals={},
    )
    task.status = Status.VERIFIED
    record = engine.record_task_outcome(task, outcome="verified")
    assert record.utility_features
    assert engine.weight_learner.snapshot().sample_count == 1

    rebuilt = DirectorCognitionEngine(mode="enforce")
    loaded = rebuilt.load_memory([record.to_dict()])
    assert loaded["memory_records"] == 1
    assert loaded["calibration_samples"] == 1
    assert loaded["learned_weight_samples"] == 1
    assert rebuilt.weight_learner.snapshot().sample_count == 1


def test_engine_shadow_mode_keeps_legacy_order_with_advanced_trace():
    engine = DirectorCognitionEngine(mode="shadow")
    tasks = [_task("low", impact=20, mission=20), _task("high", impact=95, mission=95)]
    cycle = engine.build_cycle(
        tasks=tasks,
        observations={"content-engine": _observation()},
        health={"score": 95, "status": "nominal"},
        goals={},
        base_priority_fn=lambda task: task.impact_score,
    )
    assert cycle.authoritative is False
    assert cycle.trace.chosen_task_ids == ("high", "low")
    assert cycle.trace.forecast
    assert cycle.trace.plan_candidates


def test_director_status_exposes_advanced_control_plane():
    from services.director.core import Director

    director = Director(supabase_client=None)
    director.cognition.set_mode("enforce")
    observation = _observation()
    observation.issues = [{"type": "content_gap"}]
    director.observations["content-engine"] = observation
    tasks = director.decide()
    assert tasks
    control_plane = director.status()["intelligence"]["control_plane"]
    assert control_plane["forecast"]
    assert control_plane["plan"]
    assert control_plane["meta"]
    assert control_plane["learned_weights"]
    assert control_plane["scoped_calibration"]
