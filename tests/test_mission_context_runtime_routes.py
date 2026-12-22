"""Runtime mission context must reject partially routable selected waves."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.director.orchestration.runtime import (
    MissionOrchestrationRuntime,
    ROUTE_BLOCKER_AGENT_UNAVAILABLE,
)


@pytest.mark.asyncio
async def test_selected_wave_with_one_unresolvable_agent_is_blocked():
    runtime = object.__new__(MissionOrchestrationRuntime)
    runtime.load_snapshot = AsyncMock(
        return_value=SimpleNamespace(
            state_snapshot={
                "agents": {
                    "worker-a": {
                        "engine_id": "registered-engine",
                        "capability": "",
                    },
                    "worker-b": {
                        "engine_id": "missing-engine",
                        "capability": "",
                    },
                }
            }
        )
    )
    runtime._adapter_route_seconds = lambda engine_id: (
        30.0 if engine_id == "registered-engine" else None
    )
    runtime._verification_available = lambda: True
    runtime.default_timeout_seconds = 120.0

    context = await runtime.mission_context(
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["worker-a", "worker-b"],
        wave_budget_seconds=120.0,
        brief="Validate partial adapter route handling.",
    )

    assert context is not None
    assert context.dispatch_permitted is False
    assert ROUTE_BLOCKER_AGENT_UNAVAILABLE in context.dispatch_blockers
    assert f"{ROUTE_BLOCKER_AGENT_UNAVAILABLE}:worker-b" in context.dispatch_blockers
    assert context.publish_permitted is False
    runtime.load_snapshot.assert_awaited_once()
