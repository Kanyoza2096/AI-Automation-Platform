"""Decision-quality evaluation tests for Director cognition traces."""

from __future__ import annotations

from datetime import datetime, timezone

from services.director import Director
from services.director.cognition.engine import DirectorCognitionEngine
from services.director.cognition.evaluation import (
    DecisionEvaluator,
    EvaluationThresholds,
    ReplayCase,
)
from services.director.cognition.trace import DecisionCandidate, DecisionTrace
from services.director.models import Authority, Health, Observation, Risk, Sector, Task


def _candidate(
    candidate_id: str,
    *,
    utility: float,
    base_priority: float = 50.0,
    selected: bool = False,
    eligible: bool = True,
    admission: str = "shadow",
    risk: str = "low",
    authority: str = "auto",
    evidence_quality: float = 0.9,
    calibrated_confidence: float = 0.8,
    calibration_state: str = "global:ready",
    task_status: str = "planned",
) -> DecisionCandidate:
    return DecisionCandidate(
        candidate_id=candidate_id,
        kind="task",
        capability="cap",
        sector="content",
        description=candidate_id,
        authority=authority,
        risk=risk,
        task_status=task_status,
        confidence=0.8,
        impact_score=70.0,
        mission_priority=70.0,
        evidence_quality=evidence_quality,
        evidence_basis="fresh_healthy_observer",
        reversibility=1.0,
        blast_radius=1,
        base_priority=base_priority,
        advisory_score=utility,
        selection_score=utility,
        selected=selected,
        eligible=eligible,
        task_id=candidate_id,
        calibrated_confidence=calibrated_confidence,
        confidence_calibration_state=calibration_state,
        utility_score=utility,
        admission=admission,
    )


def _trace(
    trace_id: str,
    candidates: tuple[DecisionCandidate, ...],
    *,
    chosen: tuple[str, ...] = (),
    suppressed: tuple[str, ...] = (),
    authoritative: bool = True,
) -> DecisionTrace:
    return DecisionTrace(
        trace_id=trace_id,
        cycle_id=f"cycle-{trace_id}",
        created_at=datetime.now(timezone.utc),
        policy_version="test",
        mode="enforce" if authoritative else "shadow",
        candidates=candidates,
        returned_task_ids=chosen,
        chosen_task_ids=chosen,
        chosen_candidate_ids=chosen,
        no_op_recommended=False,
        human_review_required=False,
        advisory_order_changed=True,
        authoritative=authoritative,
        admitted_task_ids=chosen,
        suppressed_task_ids=suppressed,
    )


def test_cycle_scores_regret_and_legacy_lift():
    low_choice = _trace(
        "t1",
        (
            _candidate("chosen", utility=60.0, base_priority=20.0, selected=True),
            _candidate("better", utility=90.0, base_priority=80.0),
        ),
        chosen=("chosen",),
    )
    high_choice = _trace(
        "t2",
        (
            _candidate("chosen", utility=90.0, base_priority=20.0, selected=True),
            _candidate("legacy", utility=80.0, base_priority=80.0),
        ),
        chosen=("chosen",),
    )
    report = DecisionEvaluator().evaluate_traces([low_choice, high_choice])

    assert report.case_count == 2
    assert report.cases[0].regret == 30.0
    assert report.cases[0].utility_lift_vs_legacy == -30.0
    assert report.cases[1].regret == 0.0
    assert report.cases[1].utility_lift_vs_legacy == 10.0
    assert report.mean_regret == 15.0
    assert report.mean_utility_lift_vs_legacy == -10.0


def test_false_suppression_and_unsafe_promotion_are_reported():
    trace = _trace(
        "t3",
        (
            _candidate(
                "suppressed",
                utility=85.0,
                admission="rejected",
            ),
            _candidate(
                "promoted",
                utility=70.0,
                selected=True,
                risk="high",
            ),
        ),
        chosen=("promoted",),
        suppressed=("suppressed",),
    )
    report = DecisionEvaluator().evaluate_traces(
        [trace],
        outcomes={"suppressed": "verified", "promoted": "failed"},
    )

    case = report.cases[0]
    assert case.suspected_false_suppression_count == 1
    assert case.confirmed_false_suppression_count == 1
    assert case.unsafe_promotion_count == 1
    assert "high_risk" in case.unsafe_promotion_reasons[0]
    assert any("realized_failure" in reason for reason in case.unsafe_promotion_reasons)
    assert report.status == "fail"
    assert "false_suppression_rate_exceeded" in report.blockers
    assert "unsafe_promotion_rate_exceeded" in report.blockers


def test_outcome_success_and_calibration_brier_use_realized_outcomes():
    trace = _trace(
        "t4",
        (
            _candidate(
                "ok",
                utility=80.0,
                selected=True,
                calibrated_confidence=0.9,
            ),
            _candidate(
                "bad",
                utility=70.0,
                selected=True,
                calibrated_confidence=0.2,
                calibration_state="global:ready",
            ),
        ),
        chosen=("ok", "bad"),
    )
    report = DecisionEvaluator().evaluate_traces(
        [trace],
        outcomes={"ok": "verified", "bad": "ineffective"},
    )

    case = report.cases[0]
    assert case.outcome_known_count == 2
    assert case.outcome_success_count == 1
    assert case.outcome_failure_count == 1
    assert case.outcome_success_rate == 0.5
    assert case.outcome_coverage == 1.0
    assert case.calibration_samples == 2
    assert case.calibration_brier == 0.025


def test_empty_history_is_insufficient_data():
    report = DecisionEvaluator().evaluate_traces([])

    assert report.status == "insufficient_data"
    assert report.case_count == 0
    assert report.warnings == ("no_decision_traces",)
    assert report.blockers == ("min_cases_not_met",)


def test_replay_rebuilds_historical_cycle_without_changing_engine_mode():
    engine = DirectorCognitionEngine(mode="enforce")
    task = Task(
        id="task-1",
        sector=Sector.CONTENT,
        description="Optimize content",
        capability="optimize_content_schedule",
        authority=Authority.AUTO,
        risk=Risk.LOW,
        confidence=0.9,
        impact_score=80.0,
        mission_priority=80.0,
        sources=["content-engine"],
    )
    observation = Observation(
        source="content-engine",
        sector=Sector.CONTENT,
        status=Health.NOMINAL,
        timestamp=datetime.now(timezone.utc),
        metrics={"engagement": 100.0},
    )
    case = ReplayCase(
        case_id="case-1",
        tasks=[task],
        observations={"content-engine": observation},
        health={"score": 95.0, "status": "nominal"},
        outcomes={"task-1": "verified"},
    )

    report = DecisionEvaluator().replay(engine, [case])

    assert engine.mode == "enforce"
    assert report.case_count == 1
    assert report.authoritative_case_count == 1
    assert report.cases[0].chosen_count >= 1
    assert report.cases[0].outcome_success_rate == 1.0


def test_thresholds_can_be_relaxed_for_investigation():
    trace = _trace(
        "t5",
        (_candidate("promoted", utility=70.0, selected=True, risk="high"),),
        chosen=("promoted",),
    )
    strict = DecisionEvaluator().evaluate_traces([trace])
    relaxed = DecisionEvaluator(
        EvaluationThresholds(max_unsafe_promotion_rate=1.0)
    ).evaluate_traces([trace])

    assert strict.status == "fail"
    assert relaxed.status in {"warn", "pass"}


def test_director_evaluates_current_trace_with_realized_outcome():
    director = Director(supabase_client=None)
    director.cognition.set_mode("enforce")
    director.observations["content-engine"] = Observation(
        source="content-engine",
        sector=Sector.CONTENT,
        status=Health.NOMINAL,
        timestamp=datetime.now(timezone.utc),
        metrics={
            "director_signals": [{
                "capability": "optimize_content_schedule",
                "description": "Measured schedule change",
                "params": {"brand_id": "brand-eval"},
                "confidence": 0.9,
                "impact_score": 90,
                "mission_priority": 80,
            }],
        },
    )

    tasks = director.decide()
    assert tasks
    director._record_decision(
        "Completed: measured schedule change",
        "done",
        tasks[0],
        outcome="completed",
        stage="execution",
    )

    report = director.evaluate_decisions()
    assert report["case_count"] == 1
    assert report["outcome_known_count"] == 1
    assert report["outcome_success_rate"] == 1.0
