"""Capacity-lease release contract: success, failure, cancellation, no double release."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from services.director.orchestration.contracts import (
    AdapterRegistry,
    EngineContribution,
    MissionTaskContext,
)
from services.director.orchestration.runtime import MissionOrchestrationRuntime
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore

ENGINE = "engine-test"
CAPABILITY = "read-only-analysis"


class CapacityStore:
    def __init__(self) -> None:
        self.reservations: list[dict] = []
        self.releases: list[dict] = []

    async def reserve_engine_capacity(self, **kwargs):
        self.reservations.append(kwargs)
        return {
            "acquired": True,
            "lease_id": f"lease-{len(self.reservations)}",
            "lease_token": "token",
        }

    async def release_engine_capacity(self, **kwargs):
        self.releases.append(kwargs)
        return True


def _contribution(context: MissionTaskContext) -> EngineContribution:
    ts = datetime.now(timezone.utc)
    return EngineContribution(
        engine_id=ENGINE,
        capability=context.capability,
        task_id=context.task_id,
        mission_id=context.mission_id,
        workspace_id=context.workspace_id,
        scope_type=context.scope_type,
        status="completed",
        summary="ok",
        correlation_id=context.correlation_id,
        started_at=ts,
        finished_at=ts,
    )


class InstantAdapter:
    engine_id = ENGINE
    capabilities = frozenset({CAPABILITY})
    max_concurrency = 2
    timeout_seconds = 5.0

    def __init__(self) -> None:
        self.calls = 0

    async def invoke(self, context):
        self.calls += 1
        return _contribution(context)


class FailingAdapter(InstantAdapter):
    async def invoke(self, context):
        self.calls += 1
        raise RuntimeError("adapter boom")


class BlockingAdapter(InstantAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def invoke(self, context):
        self.calls += 1
        self.started.set()
        await asyncio.sleep(3600)
        return _contribution(context)


def _context() -> MissionTaskContext:
    return MissionTaskContext(
        task_id="task-1",
        mission_id="mission-1",
        workspace_id="workspace-1",
        capability=CAPABILITY,
        objective="do work",
        correlation_id="corr-1",
        attempt_id="attempt-1",
        timeout_seconds=5,
    )


def _registry(adapter, store) -> AdapterRegistry:
    registry = AdapterRegistry()
    registry.register(adapter)
    registry.set_capacity_store(store)
    return registry


@pytest.mark.asyncio
async def test_self_reserved_lease_released_once_on_success():
    store = CapacityStore()
    registry = _registry(InstantAdapter(), store)

    await registry.invoke(ENGINE, _context())

    assert len(store.reservations) == 1
    assert len(store.releases) == 1


@pytest.mark.asyncio
async def test_self_reserved_lease_released_once_on_adapter_failure():
    store = CapacityStore()
    registry = _registry(FailingAdapter(), store)

    with pytest.raises(RuntimeError, match="adapter boom"):
        await registry.invoke(ENGINE, _context())

    assert len(store.reservations) == 1
    assert len(store.releases) == 1


@pytest.mark.asyncio
async def test_pre_reserved_lease_released_once_on_success():
    store = CapacityStore()
    registry = _registry(InstantAdapter(), store)
    lease = await registry.reserve_capacity(ENGINE, _context())

    await registry.invoke(ENGINE, _context(), capacity_lease=lease)

    assert len(store.reservations) == 1
    assert len(store.releases) == 1


@pytest.mark.asyncio
async def test_authority_guard_failure_releases_pre_reserved_lease():
    """A pre-reserved lease must not leak when an authority guard rejects."""
    store = CapacityStore()
    registry = _registry(InstantAdapter(), store)

    async def deny(_context):
        raise PermissionError("authority denied")

    registry.set_execution_guard(deny)
    lease = await registry.reserve_capacity(ENGINE, _context())

    with pytest.raises(PermissionError, match="authority denied"):
        await registry.invoke(ENGINE, _context(), capacity_lease=lease)

    assert len(store.releases) == 1


@pytest.mark.asyncio
async def test_cancellation_during_adapter_releases_pre_reserved_lease():
    store = CapacityStore()
    adapter = BlockingAdapter()
    registry = _registry(adapter, store)
    lease = await registry.reserve_capacity(ENGINE, _context())

    task = asyncio.create_task(
        registry.invoke(ENGINE, _context(), capacity_lease=lease)
    )
    await adapter.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(store.releases) == 1


@pytest.mark.asyncio
async def test_cancellation_while_waiting_for_semaphore_releases_pre_reserved_lease():
    store = CapacityStore()
    adapter = BlockingAdapter()
    registry = _registry(adapter, store)
    # Occupy the only process-local slot so invoke blocks on the semaphore.
    await registry._semaphores[ENGINE].acquire()
    lease = await registry.reserve_capacity(ENGINE, _context())

    task = asyncio.create_task(
        registry.invoke(ENGINE, _context(), capacity_lease=lease)
    )
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    registry._semaphores[ENGINE].release()

    assert len(store.releases) == 1


async def _approve(runtime: MissionOrchestrationRuntime, store: MemoryMissionStore) -> None:
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-1",
        correlation_id="corr-1",
    )
    approved_at = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-1",
    )


@pytest.mark.asyncio
async def test_execute_approved_task_releases_capacity_when_cancelled_before_start_commit():
    """Cancellation between capacity reservation and the started claim must release."""
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "ok"))
    capacity = CapacityStore()
    runtime = MissionOrchestrationRuntime(
        store=store, adapters=registry, task_state_callback=lambda *a: None
    )
    # The runtime attaches its mission store as the capacity coordinator; swap
    # in an observable capacity store so reservations/releases are recorded.
    registry.set_capacity_store(capacity)
    await _approve(runtime, store)

    async def cancel_commit(*_args, **_kwargs):
        raise asyncio.CancelledError()

    runtime._commit = cancel_commit

    with pytest.raises(asyncio.CancelledError):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            objective="Execute the approved task.",
            inputs={},
            operator_id="operator-1",
            idempotency_prefix="execute-1",
            correlation_id="corr-1",
        )

    assert len(capacity.reservations) == 1
    assert len(capacity.releases) == 1
    adapter = runtime.adapters.get("content_intelligence")
    assert adapter.calls == []
