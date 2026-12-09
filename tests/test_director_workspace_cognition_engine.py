"""Tests for isolated workspace cognition engines."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.director.cognition.engine import DirectorCognitionEngine
from services.director.cognition.memory import DecisionMemory, OutcomeRecord
from services.director.models import Authority, Health, Observation, Risk, Sector, Status, Task


def _task(task_id: str, workspace_id: str) -> Task:
    return Task(
        id=task_id,
        sector=Sector.CONTENT,
        description="workspace-scoped cognition task",
        capability="review_content_quality",
        authority=Authority.SUGGEST,
        risk=Risk.LOW,
        workspace_id=workspace_id,
    )


def _observation(workspace_id: str) -> Observation:
    return Observation(
        source="workspace-monitor",
        sector=Sector.CONTENT,
        status=Health.NOMINAL,
        workspace_id=workspace_id,
    )


def _memory_record(record_id: str, workspace_id: str) -> dict:
    return OutcomeRecord(
        record_id=record_id,
        timestamp=datetime.now(timezone.utc),
        task_id=record_id,
        trace_id=None,
        cycle_id=None,
        capability="review_content_quality",
        sector="content",
        target=None,
        description="isolated workspace memory",
        outcome="verified",
        verified=True,
        raw_confidence=0.9,
        calibrated_confidence=0.9,
        utility_score=0.8,
        evidence_state="verified",
        risk="low",
        authority="suggest",
        duration_ms=1.0,
        error_class=None,
        workspace_id=workspace_id,
        scope_type="workspace",
    ).to_dict()


def test_workspace_engine_accepts_only_its_exact_workspace_inputs():
    engine_a = DirectorCognitionEngine(workspace_id="workspace-a", mode="shadow")
    cycle = engine_a.build_cycle(
        tasks=[_task("task-a", "workspace-a")],
        observations={"monitor-a": _observation("workspace-a")},
        health={},
    )
    assert cycle.trace.scope_type == "workspace"
    assert cycle.trace.workspace_id == "workspace-a"

    from services.director.cognition.trace import DecisionTrace
    restored = DecisionTrace.from_dict(cycle.trace.to_dict())
    assert restored.scope_type == "workspace"
    assert restored.workspace_id == "workspace-a"

    with pytest.raises(ValueError, match="scope mismatch"):
        engine_a.build_cycle(
            tasks=[_task("task-b", "workspace-b")],
            observations={"monitor-b": _observation("workspace-b")},
            health={},
        )


def test_workspace_engines_keep_memory_separate():
    engine_a = DirectorCognitionEngine(workspace_id="workspace-a", mode="shadow")
    engine_b = DirectorCognitionEngine(workspace_id="workspace-b", mode="shadow")

    loaded_a = engine_a.load_memory([
        _memory_record("record-a", "workspace-a"),
        _memory_record("record-b", "workspace-b"),
    ])
    loaded_b = engine_b.load_memory([
        _memory_record("record-a", "workspace-a"),
        _memory_record("record-b", "workspace-b"),
    ])

    assert loaded_a["memory_records"] == 1
    assert loaded_b["memory_records"] == 1
    assert [r.record_id for r in engine_a.memory.records] == ["record-a"]
    assert [r.record_id for r in engine_b.memory.records] == ["record-b"]


def test_workspace_pending_decisions_are_recorded_only_in_matching_memory():
    candidate_a = SimpleNamespace(
        selected=True, kind="task", scope_type="workspace",
        workspace_id="workspace-a", task_id="task-a",
        capability="review_content_quality",
    )
    candidate_b = SimpleNamespace(
        selected=True, kind="task", scope_type="workspace",
        workspace_id="workspace-b", task_id="task-b",
        capability="review_content_quality",
    )
    trace = SimpleNamespace(trace_id="trace-a", cycle_id="cycle-a", candidates=[candidate_a, candidate_b])
    memory_a = DecisionMemory()
    memory_b = DecisionMemory()

    created_a = memory_a.record_trace(
        trace, scope_type="workspace", workspace_id="workspace-a",
    )
    created_b = memory_b.record_trace(
        trace, scope_type="workspace", workspace_id="workspace-b",
    )

    assert [record.task_id for record in created_a] == ["task-a"]
    assert [record.task_id for record in created_b] == ["task-b"]
    assert created_a[0].record_id == "task:workspace-a:task-a"
    assert created_b[0].record_id == "task:workspace-b:task-b"


def test_workspace_verified_outcome_updates_only_its_isolated_engine():
    engine_a = DirectorCognitionEngine(workspace_id="workspace-a", mode="shadow")
    engine_b = DirectorCognitionEngine(workspace_id="workspace-b", mode="shadow")
    task = _task("task-a", "workspace-a")
    task.status = Status.VERIFIED

    record = engine_a.record_task_outcome(task, outcome="verified")

    assert record.scope_type == "workspace"
    assert record.workspace_id == "workspace-a"
    assert len(engine_a.memory) == 1
    assert len(engine_b.memory) == 0
    assert engine_a.scoped_calibrator.evaluate().sample_count == 1
    assert engine_b.scoped_calibrator.evaluate().sample_count == 0


def test_workspace_engine_requires_a_concrete_workspace_identifier():
    for reserved in ("platform", "unbound", "legacy_unclassified"):
        with pytest.raises(ValueError, match="concrete workspace_id"):
            DirectorCognitionEngine(workspace_id=reserved)


def test_workspace_memory_rejects_reserved_scope_sentinels():
    memory = DecisionMemory()
    trace = SimpleNamespace(candidates=[])
    for reserved in ("platform", "unbound", "legacy_unclassified"):
        with pytest.raises(ValueError, match="concrete workspace_id"):
            memory.record_trace(trace, scope_type="workspace", workspace_id=reserved)
