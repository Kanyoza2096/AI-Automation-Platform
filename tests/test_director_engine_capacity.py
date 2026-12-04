"""Cross-process engine-capacity lease contract tests."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from services.director.orchestration.contracts import (
    AdapterCapacityUnavailable,
    AdapterRegistry,
    EngineContribution,
    MissionTaskContext,
)
from services.director.orchestration.runtime import MissionOrchestrationRuntime


class CapacityStore:
    def __init__(self, result: dict[str, Any] | None = None, error: Exception | None = None):
        self.result = result or {
            "acquired": True,
            "lease_id": "lease-test",
            "lease_token": "token-test",
        }
        self.error = error
        self.reservations: list[dict[str, Any]] = []
        self.releases: list[dict[str, str]] = []

    async def reserve_engine_capacity(self, **kwargs):
        self.reservations.append(kwargs)
        if self.error:
            raise self.error
        return dict(self.result)

    async def release_engine_capacity(self, **kwargs):
        self.releases.append(kwargs)
        return True


class Adapter:
    engine_id = "engine-test"
    capabilities = frozenset({"read-only-analysis"})
    max_concurrency = 2
    timeout_seconds = 5.0

    def __init__(self):
        self.calls = 0

    async def invoke(self, context: MissionTaskContext) -> EngineContribution:
        self.calls += 1
        now = datetime.now(timezone.utc)
        return EngineContribution(
            engine_id=self.engine_id,
            capability=context.capability,
            task_id=context.task_id,
            mission_id=context.mission_id,
            workspace_id=context.workspace_id,
            scope_type=context.scope_type,
            status="completed",
            summary="advisory result",
            correlation_id=context.correlation_id,
            started_at=now,
            finished_at=now,
        )


def context(*, attempt_id: str = "attempt-1") -> MissionTaskContext:
    return MissionTaskContext(
        task_id="task-1",
        mission_id="mission-1",
        workspace_id="workspace-1",
        capability="read-only-analysis",
        objective="Inspect the supplied evidence",
        correlation_id="correlation-1",
        attempt_id=attempt_id,
        timeout_seconds=5,
    )


@pytest.mark.asyncio
async def test_registry_reserves_and_releases_shared_capacity_around_invocation():
    store = CapacityStore()
    adapter = Adapter()
    registry = AdapterRegistry()
    registry.register(adapter)
    registry.set_capacity_store(store)

    result = await registry.invoke("engine-test", context())

    assert result.status == "completed"
    assert adapter.calls == 1
    assert len(store.reservations) == 1
    assert store.reservations[0]["engine_id"] == "engine-test"
    assert store.reservations[0]["max_concurrency"] == 2
    assert len(store.releases) == 1
    assert store.releases[0] == {"lease_id": "lease-test", "lease_token": "token-test"}


@pytest.mark.asyncio
async def test_capacity_denial_prevents_adapter_invocation():
    store = CapacityStore({"acquired": False, "reason": "capacity_exhausted"})
    adapter = Adapter()
    registry = AdapterRegistry()
    registry.register(adapter)
    registry.set_capacity_store(store)

    with pytest.raises(AdapterCapacityUnavailable, match="capacity_exhausted"):
        await registry.invoke("engine-test", context())

    assert adapter.calls == 0
    assert store.releases == []


@pytest.mark.asyncio
async def test_capacity_store_failure_prevents_adapter_invocation():
    store = CapacityStore(error=TimeoutError("database unavailable"))
    adapter = Adapter()
    registry = AdapterRegistry()
    registry.register(adapter)
    registry.set_capacity_store(store)

    with pytest.raises(AdapterCapacityUnavailable, match="coordination_unavailable"):
        await registry.invoke("engine-test", context())

    assert adapter.calls == 0
    assert store.releases == []


@pytest.mark.asyncio
async def test_runtime_attaches_mission_store_as_shared_capacity_coordinator():
    store = CapacityStore()
    registry = AdapterRegistry()
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    assert runtime.adapters is registry
    assert registry._capacity_store is store


@pytest.mark.asyncio
async def test_pre_reserved_lease_is_used_without_reserving_a_second_slot():
    store = CapacityStore()
    adapter = Adapter()
    registry = AdapterRegistry()
    registry.register(adapter)
    registry.set_capacity_store(store)
    lease = await registry.reserve_capacity(
        "engine-test", context(attempt_id="attempt-preclaimed")
    )

    result = await registry.invoke(
        "engine-test",
        context(attempt_id="attempt-preclaimed"),
        capacity_lease=lease,
    )

    assert result.status == "completed"
    assert len(store.reservations) == 1
    assert len(store.releases) == 1
