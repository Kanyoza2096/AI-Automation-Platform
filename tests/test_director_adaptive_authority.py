"""Adaptive authority promotion, demotion and trace evidence."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from services.director import Director
from services.director.cognition import (
    AUTHORITY_VERSION,
    AuthorityGovernor,
    CalibrationReport,
    DecisionTrace,
    DirectorCognitionEngine,
)
from services.director.models import Authority, Risk, Sector, Status, Task
from services.director.stores import InMemoryStore


def _ready_calibration(samples: int = 60) -> CalibrationReport:
    return CalibrationReport(
        sample_count=samples,
        brier_score=0.08,
        expected_calibration_error=0.05,
        readiness="ready",
    )


def _ready_forecast(
    *, samples: int = 8, confidence: float = 1.0, risk: float = 0.0,
    observed_at: str | None = None,
):
    return SimpleNamespace(
        health_samples=samples,
        confidence=confidence,
        health_risk=risk,
        current_health=98.0,
        predicted_health=98.0,
        health_last_observed_at=(observed_at if observed_at is not None else datetime.now(timezone.utc).isoformat()),
    )


def _task(task_id: str) -> Task:
    return Task(
        id=task_id,
        sector=Sector.CONTENT,
        description=f"Task {task_id}",
        capability="review_content_quality",
        authority=Authority.AUTO,
        risk=Risk.LOW,
        status=Status.PLANNED,
        confidence=0.9,
        impact_score=95.0,
        mission_priority=95.0,
        sources=["content-engine"],
    )


def _ready_engine(*, promotion_cycles: int = 1) -> DirectorCognitionEngine:
    engine = DirectorCognitionEngine(mode="adaptive")
    engine.authority_governor = AuthorityGovernor(
        required_promotion_cycles=promotion_cycles,
    )
    forecast_stamp = datetime.now(timezone.utc)
    engine.forecaster.health_history.extend((
        (forecast_stamp, 98.0, {}),
        (forecast_stamp, 98.0, {}),
    ))
    for index in range(60):
        engine.calibrator.record(0.8, success=index % 5 != 0)
    return engine


def test_adaptive_authority_default_requires_three_ready_cycles():
    governor = AuthorityGovernor()
    calibration = _ready_calibration()

    forecast = _ready_forecast()
    first = governor.decide("adaptive", calibration, forecast=forecast)
    second = governor.decide("adaptive", calibration, forecast=forecast)
    third = governor.decide("adaptive", calibration, forecast=forecast)

    assert governor.required_promotion_cycles == 3
    assert first.version == AUTHORITY_VERSION
    assert first.authoritative is False
    assert first.effective_mode == "advise"
    assert first.promotion_streak == 1
    assert first.demotion_reason == "promotion_hysteresis"
    assert second.authoritative is False
    assert second.promotion_streak == 2
    assert second.demotion_reason == "promotion_hysteresis"
    assert third.authoritative is True
    assert third.effective_mode == "enforce"
    assert third.promotion_streak == 3
    assert third.demotion_reason is None
    assert third.operator_override is False


def test_adaptive_authority_resets_default_streak_after_failed_readiness():
    governor = AuthorityGovernor()
    ready = _ready_calibration()
    not_ready = CalibrationReport(
        sample_count=20,
        brier_score=None,
        expected_calibration_error=None,
        readiness="insufficient_data",
    )

    forecast = _ready_forecast()
    assert governor.decide("adaptive", ready, forecast=forecast).promotion_streak == 1
    failed = governor.decide("adaptive", not_ready, forecast=forecast)
    assert failed.authoritative is False
    assert failed.promotion_streak == 0
    assert failed.demotion_reason == "calibration_insufficient_data"

    restarted = governor.decide("adaptive", ready, forecast=forecast)
    assert restarted.authoritative is False
    assert restarted.promotion_streak == 1
    assert restarted.demotion_reason == "promotion_hysteresis"


def test_adaptive_authority_requires_consecutive_ready_cycles():
    governor = AuthorityGovernor(required_promotion_cycles=2)
    calibration = _ready_calibration()

    forecast = _ready_forecast()
    first = governor.decide("adaptive", calibration, forecast=forecast)
    second = governor.decide("adaptive", calibration, forecast=forecast)

    assert first.authoritative is False
    assert first.demotion_reason == "promotion_hysteresis"
    assert first.promotion_streak == 1
    assert second.authoritative is True
    assert second.promotion_streak == 2


def test_adaptive_authority_demotes_on_low_prior_decision_confidence():
    governor = AuthorityGovernor(min_decision_confidence=0.50)
    decision = governor.decide(
        "adaptive",
        _ready_calibration(),
        prior_meta=SimpleNamespace(decision_confidence=0.20),
        forecast=_ready_forecast(),
    )

    assert decision.authoritative is False
    assert decision.effective_mode == "advise"
    assert decision.demotion_reason == "prior_decision_confidence_below_floor"
    assert decision.promotion_streak == 0


def test_adaptive_authority_demotes_on_high_forecast_risk():
    governor = AuthorityGovernor(max_forecast_risk=0.80)
    decision = governor.decide(
        "adaptive",
        _ready_calibration(),
        forecast=_ready_forecast(risk=0.95),
    )

    assert decision.authoritative is False
    assert decision.demotion_reason == "forecast_risk_above_ceiling"





def test_adaptive_authority_requires_usable_forecast_evidence(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_ADAPTIVE_MIN_FORECAST_CONFIDENCE", "0")
    governor = AuthorityGovernor(required_promotion_cycles=1)
    calibration = _ready_calibration()

    missing = governor.decide("adaptive", calibration, forecast=None)
    empty = governor.decide("adaptive", calibration, forecast=_ready_forecast(samples=0))
    one_sample = governor.decide("adaptive", calibration, forecast=_ready_forecast(samples=1))
    zero_confidence = governor.decide(
        "adaptive", calibration, forecast=_ready_forecast(confidence=0.0)
    )
    missing_prediction = governor.decide(
        "adaptive",
        calibration,
        forecast=SimpleNamespace(
            health_samples=8,
            confidence=1.0,
            health_risk=0.0,
            current_health=98.0,
            predicted_health=None,
            health_last_observed_at=datetime.now(timezone.utc).isoformat(),
        ),
    )
    stale = governor.decide(
        "adaptive",
        calibration,
        forecast=_ready_forecast(
            observed_at="2020-01-01T00:00:00+00:00"
        ),
    )

    for decision in (
        missing, empty, one_sample, zero_confidence, missing_prediction, stale
    ):
        assert decision.authoritative is False
        assert decision.demotion_reason == "forecast_not_ready"
        assert decision.forecast_ready is False
        assert decision.forecast_risk is None

def test_enforce_mode_is_an_unconditional_operator_ceiling():
    governor = AuthorityGovernor()
    decision = governor.decide(
        "enforce",
        CalibrationReport(
            sample_count=0,
            brier_score=None,
            expected_calibration_error=None,
            readiness="insufficient_data",
        ),
        prior_meta=SimpleNamespace(decision_confidence=0.0),
        forecast=SimpleNamespace(health_risk=1.0),
    )

    assert decision.authoritative is True
    assert decision.effective_mode == "enforce"
    assert decision.operator_override is True
    assert decision.demotion_reason is None


def test_shadow_and_off_modes_remain_non_authoritative():
    governor = AuthorityGovernor()

    shadow = governor.decide("shadow", _ready_calibration())
    off = governor.decide("off", _ready_calibration())

    assert shadow.authoritative is False
    assert shadow.effective_mode == "advise"
    assert shadow.demotion_reason == "operator_shadow"
    assert off.authoritative is False
    assert off.effective_mode == "observe"
    assert off.demotion_reason == "control_plane_off"


def test_adaptive_authority_demotes_after_low_quality_prior_cycle():
    engine = _ready_engine()
    first = engine.build_cycle(
        tasks=[_task("first")],
        observations={},
        health={"score": 100.0, "status": "nominal"},
    )
    assert first.authoritative is True

    engine.last_meta = SimpleNamespace(decision_confidence=0.10)
    second = engine.build_cycle(
        tasks=[_task("second")],
        observations={},
        health={"score": 100.0, "status": "nominal"},
    )

    assert second.authoritative is False
    assert second.authority.demotion_reason == "prior_decision_confidence_below_floor"
    assert second.trace.authority["demotion_reason"] == "prior_decision_confidence_below_floor"


def test_authority_decision_is_persisted_and_exposed_in_summary():
    engine = _ready_engine()
    cycle = engine.build_cycle(
        tasks=[_task("persisted-authority")],
        observations={},
        health={"score": 100.0, "status": "nominal"},
    )

    assert cycle.authority is not None
    assert cycle.authority.authoritative is True
    restored = DecisionTrace.from_dict(cycle.trace.to_dict())
    assert restored.authority == cycle.trace.authority
    assert restored.authority["version"] == AUTHORITY_VERSION
    assert engine.summary()["authority"]["effective_mode"] == "enforce"


def test_authority_governor_restores_bounded_promotion_streak():
    governor = AuthorityGovernor(required_promotion_cycles=2)

    assert governor.restore({"promotion_streak": 1}) == 1
    promoted = governor.decide("adaptive", _ready_calibration(), forecast=_ready_forecast())
    assert promoted.authoritative is True
    assert promoted.promotion_streak == 2

    assert governor.restore({"promotion_streak": 999}) == 2
    assert governor.restore({"promotion_streak": "invalid"}) == 0


def test_restored_prior_meta_demotes_next_adaptive_cycle():
    source = _ready_engine()
    cycle = source.build_cycle(
        tasks=[_task("source-cycle")],
        observations={},
        health={"score": 100.0, "status": "nominal"},
    )
    low_meta = dict(cycle.trace.meta)
    low_meta["decision_confidence"] = 0.10
    low_trace = replace(cycle.trace, meta=low_meta)

    restored = _ready_engine()
    state = restored.restore_authority_state(low_trace)
    next_cycle = restored.build_cycle(
        tasks=[_task("after-restore")],
        observations={},
        health={"score": 100.0, "status": "nominal"},
    )

    assert state["restored"] is True
    assert state["prior_decision_confidence"] == 0.10
    assert next_cycle.authoritative is False
    assert next_cycle.authority.demotion_reason == "prior_decision_confidence_below_floor"


def test_director_restore_seeds_authority_state_from_latest_trace():
    async def scenario():
        engine = _ready_engine()
        cycle = engine.build_cycle(
            tasks=[_task("restart-authority")],
            observations={},
            health={"score": 100.0, "status": "nominal"},
        )
        store = InMemoryStore()
        await store.save_decision_trace(cycle.trace.to_dict())

        director = Director(supabase_client=None)
        director.store = store
        summary = await director._restore_cognition()

        assert summary["traces_restored"] == 1
        assert summary["authority_state_restored"] is True
        assert summary["authority_promotion_streak"] == 1
        assert director.cognition.last_meta is not None
        assert (
            director.cognition.last_meta.decision_confidence
            == cycle.trace.meta["decision_confidence"]
        )

    asyncio.run(scenario())


def test_director_restore_rehydrates_deduplicated_forecast_history_from_traces():
    async def scenario():
        engine = DirectorCognitionEngine(mode="adaptive")
        store = InMemoryStore()
        base = datetime(2026, 12, 4, 19, 0, tzinfo=timezone.utc)
        latest_trace = None

        for index, score in enumerate((90.0, 91.0, 92.0)):
            stamp = base + timedelta(minutes=index)
            cycle = engine.build_cycle(
                tasks=[_task(f"forecast-restore-{index}")],
                observations={},
                health={"score": score, "status": "nominal"},
                now=stamp,
            )
            latest_trace = cycle.trace
            assert await store.save_decision_trace(cycle.trace.to_dict()) is True

        # A manual assessment can persist another trace for the same latest
        # observation. It must not increase the restored health sample count.
        duplicate = latest_trace.to_dict()
        duplicate["trace_id"] = "trace_manual_forecast_duplicate"
        duplicate["created_at"] = (base + timedelta(minutes=4)).isoformat()
        duplicate["assessment_metadata"] = {
            "trigger": "manual_platform_operator",
            "execution_authority": False,
        }
        assert await store.save_decision_trace(duplicate) is True

        director = Director(supabase_client=None)
        director.store = store
        summary = await director._restore_cognition()

        report = director.cognition.forecaster.forecast()

        assert summary["traces_restored"] == 4
        assert summary["forecast_samples_restored"] == 3
        assert report.health_samples == 3
        assert report.current_health == 92.0
        assert report.health_last_observed_at == (
            base + timedelta(minutes=2)
        ).isoformat()
        assert [point[1] for point in director.cognition.forecaster.health_history] == [
            90.0, 91.0, 92.0,
        ]

    asyncio.run(scenario())
