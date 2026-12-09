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
