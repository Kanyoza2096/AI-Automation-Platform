"""Regression tests for tenant isolation in Director cognition state."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.director.cognition.engine import DirectorCognitionEngine
from services.director.cognition.memory import DecisionMemory, OutcomeRecord
from services.director.models import Authority, Decision, Risk, Sector, Status, Task
from services.director.stores import InMemoryStore


def _record(
    record_id: str,
    *,
    scope_type: str = "platform",
    workspace_id: str | None = None,
    outcome: str = "verified",
) -> dict:
    return OutcomeRecord(
        record_id=record_id,
        timestamp=datetime.now(timezone.utc),
        task_id=record_id,
        trace_id=None,
        cycle_id=None,
        capability="publish_content",
        sector="content",
        target=None,
        description="scope fixture",
        outcome=outcome,
        verified=outcome == "verified",
        raw_confidence=0.9,
        calibrated_confidence=0.9,
        utility_score=80.0,
        evidence_state="present",
        risk="low",
        authority="auto",
        duration_ms=1.0,
        error_class=None,
        utility_features={
            "impact": 0.9,
            "mission": 0.9,
            "confidence": 0.9,
            "evidence": 0.9,
            "reversibility": 1.0,
            "memory": 0.8,
            "goal_alignment": 0.8,
            "reliability": 0.9,
            "risk": 0.0,
            "blast_radius": 0.0,
            "uncertainty": 0.1,
            "cost": 0.0,
            "forecast_risk": 0.0,
        },
        workspace_id=workspace_id,
        scope_type=scope_type,
    ).to_dict()


def test_workspace_observations_do_not_enter_platform_health_or_signals():
    from services.director.core import Director
    from services.director.models import Health, Observation

    director = Director(supabase_client=None)
    now = datetime.now(timezone.utc)
    director.observations["platform-monitor"] = Observation(
        source="platform-monitor",
        sector=Sector.INFRA,
        status=Health.NOMINAL,
        timestamp=now,
    )
    director.observations["workspace-monitor"] = Observation(
        source="workspace-monitor",
        sector=Sector.CONTENT,
        status=Health.CRITICAL,
        timestamp=now,
        workspace_id="workspace-a",
        issues=[{"type": "failed_service"}],
        metrics={
            "director_signal_contract": "metrics.director_signals/v1",
            "director_signals": [{
                "capability": "optimize_content_schedule",
                "description": "Workspace-only recommendation",
                "params": {},
                "confidence": 0.9,
            }],
        },
    )

    platform_observations = director._platform_observations()
    health = director.health()
    signals = director._engine_decision_signals()
    trusted, evidence_gate = director._trusted_diagnosis_observations(director.observations)

    assert list(platform_observations) == ["platform-monitor"]
    assert health["score"] == 100.0
    assert health["issue_count"] == 0
    assert signals["accepted"] == []
    assert list(trusted) == ["platform-monitor"]
    assert evidence_gate["input_count"] == 1


def test_platform_decision_evidence_must_match_exact_observation_scope():
    from services.director.core import Director
    from services.director.models import Health, Observation

    director = Director(supabase_client=None)
    platform_task = Task(
        id="platform-task",
        sector=Sector.CONTENT,
        description="Platform task",
        capability="publish_content",
        authority=Authority.AUTO,
        risk=Risk.LOW,
    )
    workspace_a_task = Task(
        id="workspace-a-task",
        sector=Sector.CONTENT,
        description="Workspace A task",
        capability="publish_content",
        authority=Authority.AUTO,
        risk=Risk.LOW,
        workspace_id="workspace-a",
    )
    platform_observation = Observation(
        source="platform-monitor", sector=Sector.CONTENT, status=Health.NOMINAL,
    )
    workspace_a_observation = Observation(
        source="workspace-monitor", sector=Sector.CONTENT, status=Health.NOMINAL,
        workspace_id="workspace-a",
    )
    workspace_b_observation = Observation(
        source="workspace-monitor", sector=Sector.CONTENT, status=Health.NOMINAL,
        workspace_id="workspace-b",
    )

    assert director._task_observation_scope_matches(platform_task, platform_observation)
    assert not director._task_observation_scope_matches(platform_task, workspace_a_observation)
    assert director._task_observation_scope_matches(workspace_a_task, workspace_a_observation)
    assert not director._task_observation_scope_matches(workspace_a_task, workspace_b_observation)
    assert not director._task_observation_scope_matches(workspace_a_task, platform_observation)


def test_workspace_task_deduplication_does_not_return_another_workspaces_task():
    from services.director.core import Director

    director = Director(supabase_client=None)
    capability = next(iter(director.capabilities.values()))
    existing = Task(
        id="workspace-b-existing",
        sector=capability.sector,
        description="Same intent",
        capability=capability.name,
        authority=Authority.SUGGEST,
        risk=Risk.LOW,
        params={},
        workspace_id="workspace-b",
    )
    director.tasks[existing.id] = existing

    created = director._create_task(
        capability.sector,
        "Same intent",
        capability.name,
        "Workspace A request",
        params={},
        workspace_id="workspace-a",
    )

    assert created.id != existing.id
    assert created.workspace_id == "workspace-a"


def test_decision_audit_restore_requires_explicit_platform_ownership():
    from services.director.core import Director

    assert Director._is_process_global_decision_record({
        "record_scope": "platform",
        "workspace_id": None,
    })
    assert not Director._is_process_global_decision_record({
        "record_scope": "workspace",
        "workspace_id": "workspace-a",
    })
    assert not Director._is_process_global_decision_record({
        "record_scope": "legacy_unclassified",
        "workspace_id": None,
    })
    assert not Director._is_process_global_decision_record({
        "id": "legacy-without-scope",
    })


def test_legacy_records_without_scope_are_not_assumed_to_be_platform():
    raw = _record("legacy").copy()
    raw.pop("scope_type")
    raw.pop("workspace_id")

    parsed = OutcomeRecord.from_dict(raw)

    assert parsed.scope_type == "legacy_unclassified"
    assert parsed.workspace_id is None


def test_shared_engine_restores_only_explicit_platform_records():
    engine = DirectorCognitionEngine(mode="shadow")
    loaded = engine.load_memory([
        _record("platform"),
        _record("workspace-a", scope_type="workspace", workspace_id="workspace-a"),
        _record("workspace-b", scope_type="workspace", workspace_id="workspace-b"),
        _record("legacy", scope_type="legacy_unclassified"),
    ])

    assert loaded["memory_records"] == 1
    assert loaded["calibration_samples"] == 1
    assert loaded["learned_weight_samples"] == 1
    assert [record.record_id for record in engine.memory.records] == ["platform"]


def test_shared_cognition_engine_rejects_workspace_inputs():
    engine = DirectorCognitionEngine(mode="shadow")
    workspace_task = Task(
        id="workspace-a-task",
        sector=Sector.CONTENT,
        description="Workspace A task",
        capability="publish_content",
        authority=Authority.AUTO,
        risk=Risk.LOW,
        workspace_id="workspace-a",
    )

    with pytest.raises(ValueError, match="workspace cognition requires an isolated workspace engine"):
        engine.build_cycle(tasks=[workspace_task], observations={}, health={})


def test_shared_cognition_engine_rejects_workspace_observations():
    from services.director.models import Health, Observation

    engine = DirectorCognitionEngine(mode="shadow")
    observation = Observation(
        source="workspace-monitor",
        sector=Sector.CONTENT,
        status=Health.NOMINAL,
        workspace_id="workspace-a",
    )

    with pytest.raises(ValueError, match="workspace cognition requires an isolated workspace engine"):
        engine.build_cycle(
            tasks=[],
            observations={"workspace-monitor": observation},
            health={},
        )


def test_workspace_outcome_is_recorded_but_does_not_update_shared_learning():
    engine = DirectorCognitionEngine(mode="shadow")
    task = Task(
        id="workspace-a-task",
        sector=Sector.CONTENT,
        description="Workspace A outcome",
        capability="publish_content",
        authority=Authority.AUTO,
        risk=Risk.LOW,
        status=Status.VERIFIED,
        confidence=0.9,
        workspace_id="workspace-a",
    )

    record = engine.record_task_outcome(task, outcome="verified")

    assert record.scope_type == "workspace"
    assert record.workspace_id == "workspace-a"
    assert record.calibrated_confidence is None
    assert len(engine.memory) == 0
    assert engine.weight_learner.snapshot().sample_count == 0
    assert engine.scoped_calibrator.evaluate().sample_count == 0


def test_workspace_pending_candidates_never_enter_process_global_memory():
    candidate = SimpleNamespace(
        selected=True,
        kind="task",
        scope_type="workspace",
        workspace_id="workspace-a",
        task_id="workspace-a-task",
    )
    trace = SimpleNamespace(trace_id="trace-a", cycle_id="cycle-a", candidates=[candidate])
    memory = DecisionMemory()

    created = memory.record_trace(trace)

    assert created == ()
    assert len(memory) == 0


@pytest.mark.asyncio
async def test_workspace_learning_loop_outcomes_are_not_applied_or_persisted():
    from services.director.core import Director

    director = Director(supabase_client=None)
    task = Task(
        id="workspace-a-verified-task",
        sector=Sector.CONTENT,
        description="Workspace A verified task",
        capability="publish_content",
        authority=Authority.AUTO,
        risk=Risk.LOW,
        status=Status.VERIFIED,
        confidence=0.9,
        workspace_id="workspace-a",
    )

    persisted = await director._record_verified_learning(task)

    assert persisted is False
    assert list(director.learning_loop.signals) == []
    assert director.learning_loop.capability_stats == {}
    assert len(director.store.learnings) == 0


@pytest.mark.asyncio
async def test_in_memory_store_filters_cognition_records_by_scope():
    store = InMemoryStore()
    await store.save_memory_record(_record("platform"))
    await store.save_memory_record(
        _record("workspace-a", scope_type="workspace", workspace_id="workspace-a")
    )
    await store.save_memory_record(
        _record("workspace-b", scope_type="workspace", workspace_id="workspace-b")
    )
    legacy = _record("legacy")
    legacy.pop("scope_type")
    legacy.pop("workspace_id")
    await store.save_memory_record(legacy)

    platform = await store.list_memory_records(scope_type="platform")
    workspace_a = await store.list_memory_records(
        scope_type="workspace", workspace_id="workspace-a"
    )
    workspace_b = await store.list_memory_records(
        scope_type="workspace", workspace_id="workspace-b"
    )
    unclassified = await store.list_memory_records(scope_type="legacy_unclassified")

    assert [row["record_id"] for row in platform] == ["platform"]
    assert [row["record_id"] for row in workspace_a] == ["workspace-a"]
    assert [row["record_id"] for row in workspace_b] == ["workspace-b"]
    assert [row["record_id"] for row in unclassified] == ["legacy"]


def _decision(
    decision_id: str,
    *,
    record_scope: str = "platform",
    workspace_id: str | None = None,
) -> Decision:
    return Decision(
        id=decision_id,
        timestamp=datetime.now(timezone.utc),
        decision="test decision",
        reason="scope fixture",
        confidence=None,
        sector=Sector.CONTENT,
        authority=Authority.SUGGEST,
        risk=Risk.LOW,
        record_scope=record_scope,
        workspace_id=workspace_id,
    )


@pytest.mark.asyncio
async def test_inmemory_decision_retention_is_bounded_per_workspace():
    store = InMemoryStore()
    store.MAX_DECISIONS = 1

    await store.save_decision(_decision("platform-1"))
    await store.save_decision(_decision(
        "workspace-a-1", record_scope="workspace", workspace_id="workspace-a",
    ))
    await store.save_decision(_decision(
        "workspace-b-1", record_scope="workspace", workspace_id="workspace-b",
    ))
    await store.save_decision(_decision("platform-2"))

    platform = await store.list_decisions(scope_type="platform")
    workspace_a = await store.list_decisions(
        scope_type="workspace", workspace_id="workspace-a",
    )
    workspace_b = await store.list_decisions(
        scope_type="workspace", workspace_id="workspace-b",
    )

    assert [row["id"] for row in platform] == ["platform-2"]
    assert [row["id"] for row in workspace_a] == ["workspace-a-1"]
    assert [row["id"] for row in workspace_b] == ["workspace-b-1"]


@pytest.mark.asyncio
async def test_inmemory_trace_and_memory_retention_is_bounded_per_scope():
    store = InMemoryStore()
    store.MAX_DECISION_TRACES = 1
    store.MAX_MEMORY_RECORDS = 1

    await store.save_decision_trace({
        "trace_id": "platform-trace-1", "scope_type": "platform", "workspace_id": None,
    })
    await store.save_decision_trace({
        "trace_id": "workspace-a-trace-1", "scope_type": "workspace", "workspace_id": "workspace-a",
    })
    await store.save_decision_trace({
        "trace_id": "platform-trace-2", "scope_type": "platform", "workspace_id": None,
    })
    await store.save_decision_trace({
        "trace_id": "workspace-a-trace-2", "scope_type": "workspace", "workspace_id": "workspace-a",
    })

    await store.save_memory_record(_record("platform-memory-1"))
    await store.save_memory_record(_record(
        "workspace-a-memory-1", scope_type="workspace", workspace_id="workspace-a",
    ))
    await store.save_memory_record(_record("platform-memory-2"))
    await store.save_memory_record(_record(
        "workspace-a-memory-2", scope_type="workspace", workspace_id="workspace-a",
    ))

    platform_traces = await store.list_decision_traces(scope_type="platform")
    workspace_traces = await store.list_decision_traces(
        scope_type="workspace", workspace_id="workspace-a",
    )
    platform_memory = await store.list_memory_records(scope_type="platform")
    workspace_memory = await store.list_memory_records(
        scope_type="workspace", workspace_id="workspace-a",
    )

    assert [row["trace_id"] for row in platform_traces] == ["platform-trace-2"]
    assert [row["trace_id"] for row in workspace_traces] == ["workspace-a-trace-2"]
    assert [row["record_id"] for row in platform_memory] == ["platform-memory-2"]
    assert [row["record_id"] for row in workspace_memory] == ["workspace-a-memory-2"]


@pytest.mark.asyncio
async def test_in_memory_store_filters_decision_traces_by_scope():
    store = InMemoryStore()
    await store.save_decision_trace({
        "trace_id": "platform-trace",
        "scope_type": "platform",
        "workspace_id": None,
    })
    await store.save_decision_trace({
        "trace_id": "workspace-a-trace",
        "scope_type": "workspace",
        "workspace_id": "workspace-a",
    })

    platform = await store.list_decision_traces(scope_type="platform")
    workspace_a = await store.list_decision_traces(
        scope_type="workspace", workspace_id="workspace-a"
    )

    assert [row["trace_id"] for row in platform] == ["platform-trace"]
    assert [row["trace_id"] for row in workspace_a] == ["workspace-a-trace"]


@pytest.mark.asyncio
async def test_workspace_scope_reads_require_workspace_identity():
    store = InMemoryStore()

    with pytest.raises(ValueError, match="workspace_id is required"):
        await store.list_memory_records(scope_type="workspace")
    with pytest.raises(ValueError, match="workspace_id is required"):
        await store.list_decision_traces(scope_type="workspace")



def test_unknown_outcomes_are_unresolved_not_failures_or_rate_denominator():
    memory = DecisionMemory()
    loaded = memory.load_records(
        [
            _record("known-success", outcome="verified"),
            _record("known-failure", outcome="failed"),
            _record("unresolved", outcome="unknown"),
        ],
        scope_type="platform",
    )
    assert loaded == 3

    match = memory.retrieve(capability="publish_content", sector="content")

    assert match.sample_count == 3
    assert match.success_count == 1
    assert match.failure_count == 1
    assert match.unknown_count == 1
    assert match.to_dict()["known_outcome_count"] == 2
    assert match.success_rate == 0.5
