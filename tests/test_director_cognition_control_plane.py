"""Control-plane tests: world model, utility, memory, calibration and goals."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from services.director import Director
from services.director.cognition import (
    CALIBRATION_VERSION,
    MEMORY_VERSION,
    UTILITY_MODEL_VERSION,
    ConfidenceCalibrator,
    DecisionMemory,
    DirectorCognitionEngine,
    GoalGapDetector,
    OutcomeRecord,
    UtilityInput,
    UtilityModel,
    build_world_model,
)
from services.director.cognition.forecast import ForecastReport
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
from services.director.stores import InMemoryStore


def _observation(
    *,
    source: str = "content-engine",
    sector: Sector = Sector.CONTENT,
    status: Health = Health.NOMINAL,
    metrics: dict | None = None,
    issues: list | None = None,
    age_seconds: int = 0,
) -> Observation:
    return Observation(
        source=source,
        sector=sector,
        status=status,
        metrics=metrics or {},
        issues=issues or [],
        timestamp=datetime.now(timezone.utc) - timedelta(seconds=age_seconds),
    )


def _task(
    task_id: str,
    *,
    capability: str = "review_content_quality",
    impact: float = 90.0,
    mission: float = 90.0,
    confidence: float = 0.9,
    risk: Risk = Risk.LOW,
    status: Status = Status.PLANNED,
    sources: tuple[str, ...] = ("content-engine",),
    goal_ids: list[str] | None = None,
) -> Task:
    return Task(
        id=task_id,
        sector=Sector.CONTENT,
        description=f"Task {task_id}",
        capability=capability,
        authority=Authority.AUTO,
        risk=risk,
        status=status,
        confidence=confidence,
        impact_score=impact,
        mission_priority=mission,
        sources=list(sources),
        goal_ids=list(goal_ids or []),
    )


def test_cognition_migration_defines_durable_tables_and_indexes():
    migration = Path("migrations/199_director_decision_cognition.sql").read_text()

    assert "director_decision_traces" in migration
    assert "director_decision_memory" in migration
    assert "idx_director_decision_traces_timestamp" in migration
    assert "idx_director_decision_memory_capability" in migration
    assert migration.count("ENABLE ROW LEVEL SECURITY") == 2
    assert migration.count("TO service_role") == 2
    assert "FROM PUBLIC, anon, authenticated" in migration


def test_world_model_beliefs_conflicts_staleness_and_metrics():
    observations = {
        "content-engine": _observation(
            metrics={"content": {"quality": 60, "queue_depth": 4}},
        ),
        "brand-engine": _observation(
            source="brand-engine",
            status=Health.DEGRADED,
            age_seconds=10,
        ),
        "old-engine": _observation(
            source="old-engine",
            status=Health.CRITICAL,
            age_seconds=600,
        ),
        "unknown-engine": _observation(
            source="unknown-engine",
            status=Health.UNKNOWN,
        ),
    }

    world = build_world_model(
        observations,
        {"score": 72.0, "status": "degraded"},
    )

    assert world.global_status == "degraded"
    assert world.health_score == 72.0
    assert "content" in world.conflicts
    assert "old_engine" in world.stale_entities
    assert "unknown_engine" in world.unknown_entities
    assert world.entity("content-engine").sector == "content"
    assert world.entity("content-engine").freshness == "fresh"

    resolved = world.resolve_metric("content", "content.quality")
    assert resolved.value == 60.0
    assert resolved.conflict is False
    assert resolved.source == "content-engine"
    assert resolved.confidence > 0.9


def test_non_blocking_observers_remain_visible_without_affecting_readiness():
    observations = {
        "content-engine": _observation(metrics={"quality": 80}),
        "card_renderer": _observation(
            source="card_renderer",
            status=Health.UNKNOWN,
            metrics={"quality": 10},
        ),
        "event_bus": _observation(source="event_bus", sector=Sector.INFRA),
        "plugin_registry": _observation(
            source="plugin_registry",
            sector=Sector.INFRA,
            status=Health.UNKNOWN,
            metrics={"errors": 1000},
        ),
        "website_integration_events": _observation(
            source="website_integration_events",
            sector=Sector.BRANDS,
            status=Health.UNKNOWN,
        ),
    }
    health = {"score": 100.0, "status": "nominal"}

    active_only = build_world_model(
        {
            "content-engine": observations["content-engine"],
            "event_bus": observations["event_bus"],
        },
        health,
    )
    world = build_world_model(observations, health)

    assert world.confidence == active_only.confidence
    assert world.sectors["content"].confidence == active_only.sectors["content"].confidence
    assert world.sectors["content"].unknown_observers == 0
    assert "card_renderer" in world.sectors["content"].non_blocking_observer_ids
    assert "plugin_registry" in world.sectors["infra"].non_blocking_observer_ids
    assert "brands" not in world.sectors
    assert world.unknown_entities == ()
    assert set(world.non_blocking_unknown_entities) == {
        "card_renderer",
        "plugin_registry",
        "website_integration_events",
    }
    assert world.entity("card_renderer").readiness_scope == "non_blocking"
    assert world.resolve_metric("content", "quality").value == 80.0
    assert world.resolve_metric("infra", "errors").value is None
    assert world.evidence_quality_for_sources(("card_renderer",))[0] == 0.3
    summary = DirectorCognitionEngine._evidence_summary(
        world,
        engine_signals=None,
        evidence_state=DirectorCognitionEngine._evidence_state(world),
    )
    assert summary["observation_count"] == 2
    assert summary["non_blocking_observer_count"] == 3
    assert summary["non_blocking_unknown_observers"] == 3
    assert summary["fresh_observers"] == 2
    assert summary["evidence_state"] == "present"

    trace_cycle = DirectorCognitionEngine(mode="shadow").build_cycle(
        tasks=[],
        observations=observations,
        health=health,
    )
    trace_world_model = trace_cycle.trace.to_summary()["world_model"]
    assert trace_world_model["operational_entity_count"] == 2
    assert trace_world_model["non_blocking_entity_count"] == 3
    assert set(trace_world_model["non_blocking_unknown_entities"]) == {
        "card_renderer",
        "plugin_registry",
        "website_integration_events",
    }

    # An operator can explicitly put an optional observer back into the
    # operational evidence profile without changing the default policy.
    re_enabled = build_world_model(observations, health, non_blocking_sources=())
    assert "card_renderer" in re_enabled.unknown_entities
    assert "plugin_registry" in re_enabled.unknown_entities
    assert "website_integration_events" in re_enabled.unknown_entities
    assert re_enabled.confidence < world.confidence

    optional_only = build_world_model(
        {"card_renderer": observations["card_renderer"]},
        health,
    )
    assert optional_only.confidence == 0.0
    assert DirectorCognitionEngine._evidence_state(optional_only) == "unknown"
    optional_summary = DirectorCognitionEngine._evidence_summary(
        optional_only,
        engine_signals=None,
        evidence_state=DirectorCognitionEngine._evidence_state(optional_only),
    )
    assert optional_summary["observation_count"] == 0
    assert optional_summary["non_blocking_observer_count"] == 1
    assert optional_summary["evidence_state"] == "unknown"


def test_world_model_conflicting_metric_values_are_not_authoritative():
    world = build_world_model(
        {
            "a": _observation(source="a", metrics={"quality": 60}),
            "b": _observation(source="b", metrics={"quality": 40}),
        },
        {"score": 100.0, "status": "nominal"},
    )

    resolved = world.resolve_metric("content", "quality")

    assert resolved.value is None
    assert resolved.conflict is True
    assert resolved.confidence == 0.0


def test_utility_model_orders_high_value_low_risk_above_low_value():
    model = UtilityModel()
    high = model.score(UtilityInput(
        impact_score=90, mission_priority=90, calibrated_confidence=0.9,
        evidence_quality=1.0, reversibility=1.0, memory_success_rate=0.8,
        memory_sample_count=10, goal_alignment=0.8, risk="low",
        blast_radius=1, world_confidence=0.9,
    ))
    low = model.score(UtilityInput(
        impact_score=0, mission_priority=0, calibrated_confidence=0.1,
        evidence_quality=0.4, reversibility=0.75, memory_success_rate=None,
        memory_sample_count=0, goal_alignment=0.0, risk="high",
        blast_radius=8, world_confidence=0.4,
    ))

    assert high.score > low.score
    assert high.components["impact"] > low.components["impact"]
    assert high.penalties < low.penalties


def test_utility_model_rejects_low_utility_in_authoritative_mode():
    model = UtilityModel()
    low = model.score(UtilityInput(
        impact_score=0, mission_priority=0, calibrated_confidence=0.1,
        evidence_quality=1.0, reversibility=1.0, memory_success_rate=None,
        memory_sample_count=0, goal_alignment=0.0, risk="low",
        blast_radius=1, world_confidence=0.9,
    ), authoritative=True)
    high = model.score(UtilityInput(
        impact_score=90, mission_priority=90, calibrated_confidence=0.9,
        evidence_quality=1.0, reversibility=1.0, memory_success_rate=0.9,
        memory_sample_count=20, goal_alignment=0.9, risk="low",
        blast_radius=1, world_confidence=0.9,
    ), authoritative=True)

    assert low.admission == "rejected"
    assert low.admission_reason == "utility_below_threshold"
    assert high.admission == "admitted"


def _outcome(
    record_id: str,
    *,
    capability: str = "review_content_quality",
    sector: str = "content",
    target: str | None = None,
    outcome: str = "verified",
    verified: bool = True,
    raw_confidence: float = 0.8,
    utility: float = 70.0,
) -> OutcomeRecord:
    return OutcomeRecord(
        record_id=record_id,
        timestamp=datetime.now(timezone.utc),
        task_id=record_id,
        trace_id="trace_test",
        cycle_id="cycle_test",
        capability=capability,
        sector=sector,
        target=target,
        description="test",
        outcome=outcome,
        verified=verified,
        raw_confidence=raw_confidence,
        calibrated_confidence=raw_confidence,
        utility_score=utility,
        evidence_state="present",
        risk="low",
        authority="auto",
        duration_ms=10.0,
        error_class=None,
        goal_ids=(),
    )


def test_decision_memory_retrieves_similar_outcomes_and_success_rate():
    memory = DecisionMemory(max_records=10)
    memory.record_outcome(_outcome("task:ok", target="brand-7"))
    memory.record_outcome(_outcome("task:bad", target="brand-7", outcome="failed", verified=False))
    memory.record_outcome(_outcome("task:other", capability="run_health_scan", sector="health"))

    match = memory.retrieve(
        capability="review_content_quality",
        sector="content",
        target="brand-7",
    )

    assert match.sample_count == 2
    assert match.verified_count == 1
    assert match.success_rate == 0.5
    assert match.last_outcome in {"verified", "failed"}
    assert match.records[0].target == "brand-7"


def test_decision_memory_replaces_pending_decision_with_outcome():
    memory = DecisionMemory(max_records=10)
    candidate = SimpleNamespace(
        selected=True,
        kind="task",
        task_id="task-1",
        capability="review_content_quality",
        sector="content",
        target="brand-7",
        description="test",
        confidence=0.8,
        calibrated_confidence=0.78,
        utility_score=70.0,
        evidence_basis="fresh_healthy_observer",
        risk="low",
        authority="auto",
        goal_ids=(),
        scope_type="platform",
    )
    trace = SimpleNamespace(
        trace_id="trace-1",
        cycle_id="cycle-1",
        candidates=(candidate,),
    )

    created = memory.record_trace(trace)
    assert len(created) == 1
    assert len(memory) == 1
    assert memory.retrieve(
        capability="review_content_quality", sector="content",
    ).sample_count == 0

    memory.record_outcome(_outcome("task:task-1"))
    assert len(memory) == 1
    assert memory.retrieve(
        capability="review_content_quality", sector="content",
    ).sample_count == 1


def test_calibration_becomes_ready_only_when_confident_and_calibrated():
    calibrated = ConfidenceCalibrator()
    for index in range(60):
        calibrated.record(0.8, success=index % 5 != 0)
    report = calibrated.evaluate()

    assert report.sample_count == 60
    assert report.readiness == "ready"
    assert report.expected_calibration_error is not None
    assert report.expected_calibration_error < 0.12
    assert 0.75 <= calibrated.calibrate(0.8).value <= 0.85

    overconfident = ConfidenceCalibrator()
    for _ in range(60):
        overconfident.record(0.8, success=True)
    overconfident_report = overconfident.evaluate()

    assert overconfident_report.readiness == "shadow"
    assert overconfident_report.expected_calibration_error > 0.12


def test_calibration_rebuilds_only_from_verified_and_ineffective_records():
    calibrator = ConfidenceCalibrator()
    loaded = calibrator.rebuild_from_records([
        _outcome("task:verified", outcome="verified", verified=True).to_dict(),
        _outcome("task:ineffective", outcome="ineffective", verified=False).to_dict(),
        _outcome("task:completed", outcome="completed", verified=False).to_dict(),
    ])

    assert loaded == 2
    assert calibrator.evaluate().sample_count == 2


def test_goal_gap_detector_requires_metric_and_respects_direction():
    world = build_world_model(
        {"content-engine": _observation(metrics={"content": {"quality": 60, "latency": 5}})},
        {"score": 100.0, "status": "nominal"},
    )
    detector = GoalGapDetector()
    goals = {
        "quality": Goal(
            "quality", "Quality", "Quality", Sector.CONTENT, 80,
            metric_path="content.quality", target_value=90,
            direction="min", capability="review_content_quality",
            params={"brand_id": "brand-7"},
        ),
        "latency": Goal(
            "latency", "Latency", "Latency", Sector.CONTENT, 70,
            metric_path="content.latency", target_value=2,
            direction="max", capability="optimize_content_schedule",
            params={"brand_id": "brand-7"},
        ),
        "healthy": Goal(
            "healthy", "Healthy", "Healthy", Sector.CONTENT, 60,
            metric_path="content.quality", target_value=50,
            direction="min", capability="review_content_quality",
        ),
        "descriptive": Goal(
            "descriptive", "Descriptive", "Descriptive", Sector.CONTENT, 50,
        ),
    }

    gaps = detector.detect(goals, world)

    assert {gap.goal_id for gap in gaps} == {"quality", "latency"}
    quality = next(gap for gap in gaps if gap.goal_id == "quality")
    latency = next(gap for gap in gaps if gap.goal_id == "latency")
    assert quality.gap == 30.0
    assert quality.severity > 0
    assert latency.gap == 3.0
    assert latency.severity == 1.0


def test_goal_gap_detector_rejects_stale_metrics():
    world = build_world_model(
        {"content-engine": _observation(
            metrics={"content": {"quality": 10}},
            age_seconds=600,
        )},
        {"score": 100.0, "status": "nominal"},
    )
    goal = Goal(
        "quality", "Quality", "Quality", Sector.CONTENT, 80,
        metric_path="content.quality", target_value=90,
        direction="min", capability="review_content_quality",
    )

    assert GoalGapDetector().detect({"quality": goal}, world) == ()


def test_engine_shadow_mode_preserves_legacy_selection():
    engine = DirectorCognitionEngine(mode="shadow")
    high = _task("high")
    low = _task("low", impact=0.0, mission=0.0, confidence=0.1)
    observations = {"content-engine": _observation()}

    cycle = engine.build_cycle(
        tasks=[high, low],
        observations=observations,
        health={"score": 100.0, "status": "nominal"},
        base_priority_fn=lambda task: 100.0 if task.id == "high" else 1.0,
        target_resolver=lambda task: None,
    )

    assert cycle.authoritative is False
    assert cycle.trace.mode == "trace_only_legacy_priority"
    assert cycle.trace.suppressed_task_ids == ()
    assert set(cycle.trace.chosen_task_ids) == {"high", "low"}
    assert cycle.trace.utility_model_version == UTILITY_MODEL_VERSION
    assert cycle.trace.calibration_version == CALIBRATION_VERSION
    assert cycle.trace.memory_version == MEMORY_VERSION


def test_authoritative_cognition_does_not_admit_or_suppress_pending_approval():
    engine = DirectorCognitionEngine(mode="enforce")
    pending = _task("pending-approval", status=Status.APPROVAL)

    cycle = engine.build_cycle(
        tasks=[pending],
        observations={"content-engine": _observation()},
        health={"score": 100.0, "status": "nominal"},
    )

    candidate = next(item for item in cycle.trace.candidates if item.task_id == pending.id)
    assert cycle.authoritative is True
    assert candidate.eligible is False
    assert candidate.rejection_reason == "awaiting_explicit_approval"
    assert cycle.admitted_task_ids == ()
    assert cycle.suppressed_task_ids == ()


def test_engine_enforce_mode_suppresses_low_utility_and_orders_by_utility():
    engine = DirectorCognitionEngine(mode="enforce")
    high = _task("high", impact=95.0, mission=95.0, confidence=0.95)
    low = _task("low", impact=0.0, mission=0.0, confidence=0.1)
    observations = {"content-engine": _observation()}

    cycle = engine.build_cycle(
        tasks=[low, high],
        observations=observations,
        health={"score": 100.0, "status": "nominal"},
        base_priority_fn=lambda task: 100.0 if task.id == "high" else 1.0,
        target_resolver=lambda task: None,
    )

    assert cycle.authoritative is True
    assert cycle.trace.mode == "authoritative_utility"
    assert cycle.suppressed_task_ids == ("low",)
    assert cycle.trace.chosen_task_ids == ("high",)
    low_candidate = next(c for c in cycle.trace.candidates if c.task_id == "low")
    assert low_candidate.admission == "rejected"
    assert low_candidate.admission_reason == "utility_below_threshold"
    assert low_candidate.utility_score < 35.0


def test_director_creates_task_only_for_measured_goal_gap():
    director = Director(supabase_client=None)
    director.goals["content"] = Goal(
        "content", "Content consistency", "Content consistency",
        Sector.CONTENT, 80, metric_path="content.quality",
        target_value=90, direction="min",
        capability="review_content_quality", params={"brand_id": "brand-7"},
    )
    director.observations["content-engine"] = _observation(
        metrics={"content": {"quality": 60}},
    )

    tasks = director.decide()

    assert len(tasks) == 1
    assert tasks[0].capability == "review_content_quality"
    assert tasks[0].goal_ids == ["content"]
    assert len(director.last_cognition_cycle.goal_gaps) == 1
    assert director.last_cognition_cycle.goal_gaps[0].gap == 30.0
    context = director.decision_context()
    assert context["cognition"]["goal_gap_count"] == 1
    assert context["cognition"]["world_model"]["entity_count"] == 1


def test_director_enforce_mode_marks_low_utility_task_skipped():
    director = Director(supabase_client=None)
    director.cognition.set_mode("enforce")
    director.observations["content-engine"] = _observation(
        metrics={"director_signals": [{
            "capability": "optimize_content_schedule",
            "description": "Low value schedule change",
            "params": {"brand_id": "brand-8"},
            "confidence": 0.1,
            "impact_score": 0,
            "mission_priority": 0,
        }]},
    )

    tasks = director.decide()

    assert tasks == []
    assert director.last_cognition_cycle.authoritative is True
    skipped = [task for task in director.tasks.values() if task.status == Status.SKIPPED]
    assert len(skipped) == 1
    assert skipped[0].error.startswith("cognition_admission_rejected:")


def test_cognition_defaults_to_shadow_even_when_calibration_is_ready(monkeypatch):
    monkeypatch.delenv("KDO_DIRECTOR_CONTROL_PLANE_MODE", raising=False)
    engine = DirectorCognitionEngine()
    for index in range(60):
        engine.calibrator.record(0.8, success=index % 5 != 0)

    cycle = engine.build_cycle(
        tasks=[_task("default-shadow")],
        observations={},
        health={},
    )

    assert engine.mode == "shadow"
    assert cycle.authoritative is False
    assert cycle.suppressed_task_ids == ()


def test_director_adaptive_mode_becomes_authoritative_when_calibration_and_forecast_are_ready(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_ADAPTIVE_PROMOTION_CYCLES", "1")
    director = Director(supabase_client=None)
    director.cognition.set_mode("adaptive")
    for index in range(60):
        director.cognition.calibrator.record(0.8, success=index % 5 != 0)
    ready_forecast = ForecastReport(
        horizon=3,
        health_samples=5,
        current_health=80.0,
        predicted_health=80.0,
        trend=0.0,
        direction="stable",
        health_risk=0.1,
        confidence=0.8,
        health_last_observed_at=datetime.now(timezone.utc).isoformat(),
    )
    monkeypatch.setattr(
        director.cognition, "observe_forecast", lambda *args, **kwargs: ready_forecast,
    )
    director.observations["content-engine"] = _observation(
        metrics={"director_signals": [{
            "capability": "optimize_content_schedule",
            "description": "Measured schedule change",
            "params": {"brand_id": "brand-9"},
            "confidence": 0.9,
            "impact_score": 90,
            "mission_priority": 80,
        }]},
    )

    tasks = director.decide()

    assert tasks
    assert director.last_cognition_cycle.authoritative is True
    assert director.last_decision_trace.mode == "authoritative_utility"
    assert director.last_cognition_cycle.calibration.readiness == "ready"
    assert director.status()["intelligence"]["control_plane"]["authoritative"] is True


def test_director_persists_pending_outcome_and_preserves_origin_trace():
    async def scenario():
        director = Director(supabase_client=None)
        director.running = True
        director.cognition.set_mode("enforce")
        director.observations["content-engine"] = _observation(
            metrics={"director_signals": [{
                "capability": "optimize_content_schedule",
                "description": "Measured schedule change",
                "params": {"brand_id": "brand-10"},
                "confidence": 0.9,
                "impact_score": 90,
                "mission_priority": 80,
            }]},
        )

        tasks = director.decide()
        assert tasks
        original_trace = director.last_decision_trace
        # Let the trace and its pending outcome record reach the store first.
        await asyncio.gather(*tuple(director._cognition_persistence_tasks))
        pending = next(
            row for row in director.store.memory_records.values()
            if row["task_id"] == tasks[0].id
        )
        assert pending["outcome"] == "pending"
        assert pending["trace_id"] == original_trace.trace_id
        assert pending["cycle_id"] == original_trace.cycle_id

        # A later unrelated decision cycle must not steal this task's origin.
        intervening = _task("intervening-cycle-task")
        director.cognition.build_cycle(
            tasks=[intervening],
            observations={"content-engine": _observation()},
            health={"score": 100.0, "status": "nominal"},
        )
        tasks[0].status = Status.VERIFIED
        director._record_decision(
            "Verified: measured schedule change",
            "verification evidence accepted",
            tasks[0],
            outcome="verified",
            stage="verification",
        )
        await director.stop()

        assert len(director.store.decision_traces) == 1
        assert len(director.store.memory_records) == 1
        outcome = next(iter(director.store.memory_records.values()))
        assert outcome["outcome"] == "verified"
        assert outcome["verified"] is True
        assert outcome["trace_id"] == original_trace.trace_id
        assert outcome["cycle_id"] == original_trace.cycle_id

    asyncio.run(scenario())


def test_cognition_state_restores_from_durable_store():
    async def scenario():
        engine = DirectorCognitionEngine(mode="enforce")
        task = _task("persisted-task")
        task.status = Status.VERIFIED
        cycle = engine.build_cycle(
            tasks=[task],
            observations={"content-engine": _observation()},
            health={"score": 100.0, "status": "nominal"},
            target_resolver=lambda item: "brand-7",
        )
        record = engine.record_task_outcome(
            task, outcome="verified", evidence_state="present",
        )

        store = InMemoryStore()
        await store.save_decision_trace(cycle.trace.to_dict())
        await store.save_memory_record(record.to_dict())

        director = Director(supabase_client=None)
        director.store = store
        summary = await director._restore_cognition()

        assert summary["traces_restored"] == 1
        assert summary["memory_records_restored"] == 1
        assert summary["calibration_samples_restored"] == 1
        assert director.last_decision_trace.trace_id == cycle.trace.trace_id
        assert len(director.cognition.memory) == 1
        assert director.cognition.calibrator.evaluate().sample_count == 1

    asyncio.run(scenario())
