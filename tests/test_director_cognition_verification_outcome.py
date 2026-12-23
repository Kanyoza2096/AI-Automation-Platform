"""Reconciled VERIFIED/INEFFECTIVE outcomes feed cognition calibration safely.

Only a task the cognition engine already decided (it holds the pending decision
record) may become a calibration sample. Tasks with no decision origin, and
every pending/failed/unknown/completed outcome, must never count.
"""

import asyncio
from datetime import datetime, timezone

import pytest

from services.director import Director
from services.director.cognition.memory import OutcomeRecord
from services.director.models import (
    Authority,
    Health,
    Observation,
    Risk,
    Sector,
    Status,
    Task,
)


def _observation(status=Health.NOMINAL, *, workspace_id=None, issues=None):
    return Observation(
        source="svc-monitor",
        sector=Sector.INFRA,
        status=status,
        timestamp=datetime.now(timezone.utc),
        workspace_id=workspace_id,
        issues=list(issues or []),
    )


def _failed_service_observation():
    return _observation(Health.CRITICAL, issues=[{"type": "failed_service", "service_name": "api"}])


def _status_criterion():
    return [{
        "observer": "svc-monitor",
        "metric_path": "$status",
        "operator": "equals",
        "expected": Health.NOMINAL.value,
    }]


def _bare_task(**overrides):
    fields = dict(
        id="task-bare",
        sector=Sector.HEALTH,
        description="Restart failed service",
        capability="restart_failed_service",
        authority=Authority.AUTO,
        risk=Risk.MEDIUM,
        params={"service_name": "api"},
        status=Status.COMPLETED,
        success_criteria=_status_criterion(),
        result={"ok": True},
    )
    fields.update(overrides)
    return Task(**fields)


def _sample_count(engine):
    return engine.calibrator.evaluate().sample_count


async def _flush():
    await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_verified_outcome_from_decision_task_becomes_calibration_sample():
    director = Director(supabase_client=None)
    director.observations["svc-monitor"] = _failed_service_observation()
    tasks = director.decide()
    task = next(item for item in tasks if item.capability == "restart_failed_service")
    task.status = Status.COMPLETED
    task.success_criteria = _status_criterion()
    director.observations["svc-monitor"] = _observation(Health.NOMINAL)

    result = await director.evaluate_task_success_criteria(task.id)
    await _flush()

    assert result["outcome"] == "verified"
    assert _sample_count(director.cognition) == 1
    stored = director.store.memory_records[f"task:{task.id}"]
    assert stored["outcome"] == "verified"
    assert stored["scope_type"] == "platform"
    assert stored["workspace_id"] is None
    origin_trace = director.last_cognition_cycle.trace.trace_id
    assert stored["trace_id"] == origin_trace
    assert stored["cycle_id"] == director.last_cognition_cycle.trace.cycle_id


@pytest.mark.asyncio
async def test_ineffective_outcome_becomes_failed_calibration_sample():
    director = Director(supabase_client=None)
    director.observations["svc-monitor"] = _failed_service_observation()
    tasks = director.decide()
    task = next(item for item in tasks if item.capability == "restart_failed_service")
    task.status = Status.COMPLETED
    task.success_criteria = _status_criterion()
    director.observations["svc-monitor"] = _observation(Health.CRITICAL)

    result = await director.evaluate_task_success_criteria(task.id)
    await _flush()

    assert result["outcome"] == "ineffective"
    sample = director.cognition.calibrator.samples[-1]
    assert sample[1] is False
    assert director.store.memory_records[f"task:{task.id}"]["outcome"] == "ineffective"


@pytest.mark.asyncio
async def test_unknown_evidence_never_records_or_calibrates():
    director = Director(supabase_client=None)
    director.observations["svc-monitor"] = _failed_service_observation()
    tasks = director.decide()
    task = next(item for item in tasks if item.capability == "restart_failed_service")
    task.status = Status.COMPLETED
    task.success_criteria = _status_criterion()
    director.observations["svc-monitor"] = _observation(Health.UNKNOWN)

    result = await director.evaluate_task_success_criteria(task.id)
    await _flush()

    assert result["outcome"] == "unknown"
    assert _sample_count(director.cognition) == 0
    assert director.store.memory_records[f"task:{task.id}"]["outcome"] == "pending"


@pytest.mark.asyncio
async def test_task_without_cognition_decision_origin_is_not_manufactured():
    director = Director(supabase_client=None)
    task = _bare_task()
    director.tasks[task.id] = task
    director.observations["svc-monitor"] = _observation(Health.NOMINAL)

    result = await director.evaluate_task_success_criteria(task.id)
    await _flush()

    assert result["outcome"] == "verified"
    assert task.status == Status.VERIFIED
    assert _sample_count(director.cognition) == 0
    assert director.store.memory_records == {}


@pytest.mark.asyncio
async def test_completed_pending_and_failed_outcomes_do_not_calibrate():
    director = Director(supabase_client=None)
    for outcome in ("pending", "planned", "completed", "failed", "unknown", "skipped"):
        director._record_decision("x", "y", _bare_task(id=f"task-{outcome}"), outcome=outcome)
    await _flush()
    assert _sample_count(director.cognition) == 0


@pytest.mark.asyncio
async def test_re_evaluation_does_not_overwrite_first_measured_outcome():
    director = Director(supabase_client=None)
    director.observations["svc-monitor"] = _failed_service_observation()
    tasks = director.decide()
    task = next(item for item in tasks if item.capability == "restart_failed_service")
    task.status = Status.COMPLETED
    task.success_criteria = _status_criterion()
    director.observations["svc-monitor"] = _observation(Health.CRITICAL)

    first = await director.evaluate_task_success_criteria(task.id)
    assert first["outcome"] == "ineffective"

    task.status = Status.COMPLETED
    director.observations["svc-monitor"] = _observation(Health.NOMINAL)
    second = await director.evaluate_task_success_criteria(task.id)
    await _flush()

    assert second["outcome"] == "verified"
    assert _sample_count(director.cognition) == 1
    assert director.cognition.calibrator.samples[-1][1] is False
    assert director.store.memory_records[f"task:{task.id}"]["outcome"] == "ineffective"


def _pending_workspace_record(workspace_id, task_id):
    return OutcomeRecord(
        record_id=f"task:{workspace_id}:{task_id}",
        timestamp=datetime.now(timezone.utc),
        task_id=task_id,
        trace_id="trace-origin",
        cycle_id="cycle-origin",
        capability="restart_failed_service",
        sector="health",
        target="api",
        description="Restart failed service",
        outcome="pending",
        verified=False,
        raw_confidence=0.9,
        calibrated_confidence=None,
        utility_score=None,
        evidence_state="present",
        risk="medium",
        authority="auto",
        duration_ms=0.0,
        error_class=None,
        workspace_id=workspace_id,
        scope_type="workspace",
    )


@pytest.mark.asyncio
async def test_workspace_outcome_calibrates_workspace_engine_only():
    director = Director(supabase_client=None)
    engine = director.workspace_cognition.get_or_create("ws-a")
    task = _bare_task(id="task-ws", workspace_id="ws-a")
    engine.memory.record_outcome(_pending_workspace_record("ws-a", task.id))
    director.tasks[task.id] = task
    director.observations["svc-monitor"] = _observation(Health.NOMINAL, workspace_id="ws-a")

    result = await director.evaluate_task_success_criteria(task.id)
    await _flush()

    assert result["outcome"] == "verified"
    assert _sample_count(engine) == 1
    assert _sample_count(director.cognition) == 0
    stored = director.store.memory_records[f"task:ws-a:{task.id}"]
    assert stored["scope_type"] == "workspace"
    assert stored["workspace_id"] == "ws-a"
    assert stored["trace_id"] == "trace-origin"


@pytest.mark.asyncio
async def test_workspace_task_without_hydrated_engine_stays_unrecorded():
    director = Director(supabase_client=None)
    task = _bare_task(id="task-ws-b", workspace_id="ws-b")
    director.tasks[task.id] = task
    director.observations["svc-monitor"] = _observation(Health.NOMINAL, workspace_id="ws-b")

    result = await director.evaluate_task_success_criteria(task.id)
    await _flush()

    assert result["outcome"] == "verified"
    assert director.store.memory_records == {}
    assert director.workspace_cognition.get("ws-b") is None
