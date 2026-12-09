"""Tests for authenticated workspace cognition runtime integration."""

import pytest

from services.director.core import Director
from services.director.models import Health


@pytest.mark.asyncio
async def test_workspace_assessment_persists_only_workspace_scoped_trace():
    director = Director()
    result = await director.assess_workspace_cognition(
        workspace_id="workspace-a",
        actor="owner-a",
    )

    assert result["scope_type"] == "workspace"
    assert result["workspace_id"] == "workspace-a"
    assert result["advisory_only"] is True
    assert result["execution_authority"] is False
    assert result["task_count"] == 0

    workspace_traces = await director.store.list_decision_traces(
        scope_type="workspace", workspace_id="workspace-a",
    )
    platform_traces = await director.store.list_decision_traces(
        scope_type="platform",
    )
    assert len(workspace_traces) == 1
    assert workspace_traces[0]["workspace_id"] == "workspace-a"
    assert platform_traces == []


@pytest.mark.asyncio
async def test_workspace_assessment_does_not_mix_observations_between_workspaces():
    director = Director()
    director.store.observations.extend([
        {
            "source": "workspace-a-monitor",
            "sector": "content",
            "status": Health.NOMINAL.value,
            "metrics": {},
            "issues": [],
            "workspace_id": "workspace-a",
            "scope_type": "workspace",
        },
        {
            "source": "workspace-b-monitor",
            "sector": "content",
            "status": Health.DEGRADED.value,
            "metrics": {},
            "issues": [],
            "workspace_id": "workspace-b",
            "scope_type": "workspace",
        },
    ])

    result = await director.assess_workspace_cognition(workspace_id="workspace-a")

    assert result["observation_count"] == 1
    assert result["workspace_id"] == "workspace-a"


@pytest.mark.asyncio
async def test_workspace_assessment_rejects_reserved_workspace_identity():
    director = Director()
    for workspace_id in ("", "platform", "unbound", "legacy_unclassified"):
        with pytest.raises(ValueError, match="concrete authenticated workspace_id"):
            await director.assess_workspace_cognition(workspace_id=workspace_id)


@pytest.mark.asyncio
async def test_workspace_assessment_does_not_report_store_failure_as_empty_state():
    director = Director()
    director.store.last_error = RuntimeError("simulated persistence outage")

    with pytest.raises(RuntimeError, match="workspace_cognition_store_read_unavailable"):
        await director.assess_workspace_cognition(workspace_id="workspace-a")


def test_workspace_cognition_topologies_are_not_shared_with_platform_or_other_workspaces():
    director = Director()
    engine_a = director.workspace_cognition.get_or_create("workspace-a")
    engine_b = director.workspace_cognition.get_or_create("workspace-b")

    assert engine_a.topology is not director.topology
    assert engine_b.topology is not director.topology
    assert engine_a.topology is not engine_b.topology



@pytest.mark.asyncio
async def test_new_director_instance_hydrates_only_its_workspace_memory():
    from services.director.stores import InMemoryStore

    shared_store = InMemoryStore()
    assert await shared_store.save_memory_record({
        "record_id": "task:workspace-a:task-1",
        "task_id": "task-1",
        "trace_id": "trace-1",
        "cycle_id": "cycle-1",
        "capability": "content.generate",
        "sector": "content",
        "target": "brand-a",
        "description": "Prior workspace decision",
        "outcome": "pending",
        "verified": False,
        "raw_confidence": 0.7,
        "calibrated_confidence": None,
        "utility_score": None,
        "evidence_state": "unknown",
        "risk": "low",
        "authority": "suggest",
        "duration_ms": 0,
        "error_class": None,
        "goal_ids": [],
        "utility_features": {},
        "workspace_id": "workspace-a",
        "scope_type": "workspace",
    })

    restarted_director = Director()
    restarted_director.store = shared_store

    result_a = await restarted_director.assess_workspace_cognition(
        workspace_id="workspace-a",
    )
    result_b = await restarted_director.assess_workspace_cognition(
        workspace_id="workspace-b",
    )

    assert result_a["memory_records_loaded"] == 1
    assert result_b["memory_records_loaded"] == 0
    assert restarted_director.workspace_cognition.get("workspace-a").memory.records[0].workspace_id == "workspace-a"
    assert len(restarted_director.workspace_cognition.get("workspace-b").memory.records) == 0


@pytest.mark.asyncio
async def test_recurring_workspace_cognition_is_off_by_default(monkeypatch):
    monkeypatch.delenv("KDO_DIRECTOR_WORKSPACE_COGNITION_ENABLED", raising=False)
    director = Director()
    called = []

    async def assess(**kwargs):
        called.append(kwargs)

    monkeypatch.setattr(director, "assess_workspace_cognition", assess)

    assert await director._run_workspace_cognition_if_enabled() is None
    assert called == []


@pytest.mark.asyncio
async def test_recurring_workspace_cognition_requires_durable_store(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKSPACE_COGNITION_ENABLED", "true")
    director = Director()
    called = []

    async def assess(**kwargs):
        called.append(kwargs)

    monkeypatch.setattr(director, "assess_workspace_cognition", assess)

    assert await director._run_workspace_cognition_if_enabled() is None
    assert called == []


@pytest.mark.asyncio
async def test_recurring_workspace_cognition_uses_bounded_round_robin_batches(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKSPACE_COGNITION_ENABLED", "true")
    director = Director()
    director.store = type("DurableStore", (), {
        "durable": True,
        "supabase": object(),
        "_execute_with_retry": lambda self, *_args, **_kwargs: None,
    })()
    director.WORKSPACE_COGNITION_BATCH_SIZE = 2
    monkeypatch.setattr(
        director,
        "_read_active_workspace_ids_for_supervision",
        lambda: ["ws-a", "ws-b", "ws-c", "ws-d"],
    )
    clock = {"now": 100.0}
    monkeypatch.setattr("services.director.core.time.monotonic", lambda: clock["now"])
    assessed = []

    async def assess(*, workspace_id, actor):
        assessed.append((workspace_id, actor))
        return {
            "scope_type": "workspace",
            "workspace_id": workspace_id,
            "advisory_only": True,
            "execution_authority": False,
            "prior_trace_count": 0,
            "observation_count": 0,
        }

    monkeypatch.setattr(director, "assess_workspace_cognition", assess)

    first = await director._run_workspace_cognition_if_enabled()
    assert await director._run_workspace_cognition_if_enabled() is None
    clock["now"] += director.WORKSPACE_COGNITION_CYCLE_WINDOW_SECONDS
    second = await director._run_workspace_cognition_if_enabled()

    assert first["assessments_attempted"] == 2
    assert first["assessments_completed"] == 2
    assert second["assessments_attempted"] == 2
    assert [item[0] for item in assessed] == ["ws-a", "ws-b", "ws-c", "ws-d"]
    assert all(item[1] == "director-workspace-cognition-loop" for item in assessed)


@pytest.mark.asyncio
async def test_recurring_workspace_cognition_keeps_processing_after_one_workspace_failure(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKSPACE_COGNITION_ENABLED", "true")
    director = Director()
    director.store = type("DurableStore", (), {
        "durable": True,
        "supabase": object(),
        "_execute_with_retry": lambda self, *_args, **_kwargs: None,
    })()
    director.WORKSPACE_COGNITION_BATCH_SIZE = 2
    monkeypatch.setattr(
        director,
        "_read_active_workspace_ids_for_supervision",
        lambda: ["ws-a", "ws-b"],
    )

    async def assess(*, workspace_id, actor):
        if workspace_id == "ws-a":
            raise RuntimeError("simulated scoped read failure")
        return {
            "scope_type": "workspace",
            "workspace_id": workspace_id,
            "advisory_only": True,
            "execution_authority": False,
            "prior_trace_count": 0,
            "observation_count": 0,
        }

    monkeypatch.setattr(director, "assess_workspace_cognition", assess)

    result = await director._run_workspace_cognition_if_enabled()

    assert result["status"] == "partial"
    assert result["assessments_attempted"] == 2
    assert result["assessments_completed"] == 1
    assert result["failed_workspace_count"] == 1
