"""Director decision traces are explanatory, deterministic and authority-neutral."""

from datetime import datetime, timezone

from services.director import Director
from services.director.cognition import (
    COGNITION_POLICY_VERSION,
    DECISION_TRACE_SCHEMA,
)
from services.director.models import (
    Authority,
    Health,
    Observation,
    Risk,
    Sector,
    Status,
    Task,
)


def _observation(signals):
    return Observation(
        source="content-engine",
        sector=Sector.CONTENT,
        status=Health.NOMINAL,
        metrics={"director_signals": signals},
        timestamp=datetime.now(timezone.utc),
    )


def _task(task_id, *, risk=Risk.LOW, status=Status.PLANNED, impact=50.0):
    return Task(
        id=task_id,
        sector=Sector.CONTENT,
        description=f"Task {task_id}",
        capability="optimize_content_schedule",
        authority=Authority.AUTO,
        risk=risk,
        status=status,
        confidence=0.8,
        impact_score=impact,
        mission_priority=50.0,
    )


def test_decide_records_trace_with_candidates_and_evidence():
    director = Director(supabase_client=None)
    director.observations["content-engine"] = _observation([{
        "capability": "optimize_content_schedule",
        "description": "Review schedule gap",
        "params": {"brand_id": "brand-7"},
        "confidence": 0.82,
        "impact_score": 90,
        "mission_priority": 80,
    }])

    tasks = director.decide()
    trace = director.last_decision_trace

    assert trace is not None
    assert trace.schema_version == DECISION_TRACE_SCHEMA
    assert trace.policy_version == COGNITION_POLICY_VERSION
    assert trace.mode == "trace_only_legacy_priority"
    assert trace.returned_task_ids == tuple(task.id for task in tasks)
    assert trace.chosen_task_ids == tuple(task.id for task in tasks)
    assert trace.evidence_summary["fresh_observers"] == 1
    assert trace.evidence_summary["engine_signals_accepted"] == 1
    assert trace.evidence_summary["evidence_state"] == "present"
    assert trace.no_op_recommended is False
    assert {candidate.kind for candidate in trace.candidates} >= {"task", "no_op"}
    assert any(candidate.selected for candidate in trace.candidates if candidate.kind == "task")
    assert director.decision_context()["decision_trace"]["trace_id"] == trace.trace_id
    assert director.status()["intelligence"]["decision_trace"]["trace_id"] == trace.trace_id


def test_no_observations_selects_evidence_collection_instead_of_crashing():
    director = Director(supabase_client=None)

    assert director.decide() == []
    trace = director.last_decision_trace

    assert trace is not None
    assert trace.no_op_recommended is False
    assert trace.chosen_candidate_ids == ("collect_evidence",)
    assert trace.evidence_summary["evidence_state"] == "unknown"
    assert "evidence collection" in trace.explanation


def test_healthy_quiet_cycle_selects_no_op():
    director = Director(supabase_client=None)
    director.observations["content-monitor"] = Observation(
        source="content-monitor",
        sector=Sector.CONTENT,
        status=Health.NOMINAL,
        timestamp=datetime.now(timezone.utc),
    )

    assert director.decide() == []
    trace = director.last_decision_trace

    assert trace.no_op_recommended is True
    assert trace.chosen_candidate_ids == ("no_op",)
    assert trace.evidence_summary["evidence_state"] == "present"


def test_trace_preserves_legacy_task_order():
    director = Director(supabase_client=None)
    director.observations["content-engine"] = _observation([
        {
            "capability": "optimize_content_schedule",
            "description": "Low impact",
            "params": {"brand_id": "brand-1"},
            "confidence": 0.6,
            "impact_score": 10,
            "mission_priority": 10,
        },
        {
            "capability": "optimize_content_schedule",
            "description": "High impact",
            "params": {"brand_id": "brand-2"},
            "confidence": 0.9,
            "impact_score": 95,
            "mission_priority": 90,
        },
    ])

    tasks = director.decide()
    trace = director.last_decision_trace

    assert [task.description for task in tasks] == ["High impact", "Low impact"]
    assert trace.chosen_task_ids == tuple(task.id for task in tasks)
    assert trace.advisory_order_changed is False


def test_advisory_score_penalizes_irreversible_actions():
    director = Director(supabase_client=None)
    low_risk = _task("low", risk=Risk.LOW)
    critical_risk = _task("critical", risk=Risk.CRITICAL)

    trace = director.decision_policy.build_trace(
        tasks=[low_risk, critical_risk],
        observations={},
        health={"score": 100, "status": "nominal"},
        base_priority_fn=director._priority,
    )
    scores = {candidate.candidate_id: candidate.advisory_score for candidate in trace.candidates}

    assert scores["low"] > scores["critical"]


def test_skipped_task_is_ineligible_but_still_visible_in_trace():
    director = Director(supabase_client=None)
    skipped = _task("skipped", status=Status.SKIPPED)

    trace = director.decision_policy.build_trace(
        tasks=[skipped],
        observations={},
        health={"score": 100, "status": "nominal"},
        base_priority_fn=director._priority,
    )
    candidate = next(item for item in trace.candidates if item.candidate_id == "skipped")

    assert candidate.eligible is False
    assert candidate.rejection_reason == "skipped_by_learning_policy"
    assert trace.chosen_task_ids == ()


def test_trace_does_not_change_task_authority_or_status():
    director = Director(supabase_client=None)
    director.observations["content-engine"] = _observation([{
        "capability": "optimize_content_schedule",
        "description": "Review schedule gap",
        "params": {"brand_id": "brand-7"},
        "confidence": 0.82,
    }])

    tasks = director.decide()
    before = [(task.id, task.authority, task.status) for task in tasks]
    director.decide()
    after = [(task.id, task.authority, task.status) for task in tasks]

    assert before == after
