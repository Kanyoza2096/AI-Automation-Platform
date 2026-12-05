"""Tests for the atomic, workspace-scoped Director dependency writer."""
from __future__ import annotations

import pytest

from services.director import Director
from services.director.models import Authority, Risk, Sector, Status, Task


class AtomicDependencyStore:
    def __init__(self, *, error: Exception | None = None):
        self.error = error
        self.calls = []
        self.legacy_saves = 0

    async def add_task_dependency_atomic(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        task_id = kwargs["task_id"]
        dependency_id = kwargs["dependency_id"]
        mission_id = "mission-db"
        return {
            "changed": True,
            "mission_id": mission_id,
            "task": {
                "id": task_id,
                "payload": {"depends_on": [dependency_id], "mission_id": mission_id},
            },
            "dependency": {
                "id": dependency_id,
                "payload": {"depends_on": [], "mission_id": mission_id},
            },
        }

    async def save_task(self, task):
        self.legacy_saves += 1
        return True


def make_task(task_id: str, *, workspace_id: str | None = "workspace-a", mission_id=None):
    return Task(
        id=task_id,
        sector=Sector.SELF,
        description=task_id,
        capability="self_diagnostic",
        authority=Authority.SUGGEST,
        risk=Risk.LOW,
        status=Status.PLANNED,
        workspace_id=workspace_id,
        mission_id=mission_id,
    )


@pytest.mark.asyncio
async def test_durable_dependency_uses_one_atomic_scoped_store_operation():
    director = Director(supabase_client=None)
    dependent = make_task("dependent")
    prerequisite = make_task("prerequisite")
    director.tasks = {dependent.id: dependent, prerequisite.id: prerequisite}
    store = AtomicDependencyStore()
    director.store = store

    result = await director.add_task_dependency("dependent", "prerequisite")

    assert result == {
        "task_id": "dependent",
        "depends_on": ["prerequisite"],
        "mission_id": "mission-db",
        "changed": True,
    }
    assert len(store.calls) == 1
    assert store.calls[0]["task_id"] == "dependent"
    assert store.calls[0]["dependency_id"] == "prerequisite"
    assert store.calls[0]["scope_type"] == "workspace"
    assert store.calls[0]["workspace_id"] == "workspace-a"
    assert store.calls[0]["new_mission_id"].startswith("mission_")
    assert dependent.depends_on == ["prerequisite"]
    assert dependent.mission_id == prerequisite.mission_id == "mission-db"
    assert store.legacy_saves == 0


@pytest.mark.asyncio
async def test_durable_dependency_rejects_cross_workspace_edge_before_rpc():
    director = Director(supabase_client=None)
    dependent = make_task("dependent", workspace_id="workspace-a")
    prerequisite = make_task("prerequisite", workspace_id="workspace-b")
    director.tasks = {dependent.id: dependent, prerequisite.id: prerequisite}
    store = AtomicDependencyStore()
    director.store = store

    with pytest.raises(ValueError, match="same ownership scope"):
        await director.add_task_dependency("dependent", "prerequisite")

    assert store.calls == []
    assert dependent.depends_on == []
    assert dependent.mission_id is None
    assert prerequisite.mission_id is None


@pytest.mark.asyncio
async def test_durable_dependency_maps_database_cycle_error_without_memory_mutation():
    director = Director(supabase_client=None)
    dependent = make_task("dependent")
    prerequisite = make_task("prerequisite")
    director.tasks = {dependent.id: dependent, prerequisite.id: prerequisite}
    director.store = AtomicDependencyStore(
        error=RuntimeError("task_dependency_would_create_cycle")
    )

    with pytest.raises(ValueError, match="cycle"):
        await director.add_task_dependency("dependent", "prerequisite")

    assert dependent.depends_on == []
    assert dependent.mission_id is None
    assert prerequisite.mission_id is None


@pytest.mark.asyncio
async def test_durable_dependency_uncertain_rpc_leaves_memory_unchanged():
    director = Director(supabase_client=None)
    dependent = make_task("dependent")
    prerequisite = make_task("prerequisite")
    director.tasks = {dependent.id: dependent, prerequisite.id: prerequisite}
    director.store = AtomicDependencyStore(error=TimeoutError("request outcome unknown"))

    with pytest.raises(RuntimeError, match="persistence_uncertain"):
        await director.add_task_dependency("dependent", "prerequisite")

    assert dependent.depends_on == []
    assert dependent.mission_id is None
    assert prerequisite.mission_id is None


@pytest.mark.asyncio
async def test_platform_tasks_can_link_only_inside_platform_scope():
    director = Director(supabase_client=None)
    dependent = make_task("dependent", workspace_id=None)
    prerequisite = make_task("prerequisite", workspace_id=None)
    dependent.scope_type = "platform"
    prerequisite.scope_type = "platform"
    director.tasks = {dependent.id: dependent, prerequisite.id: prerequisite}
    store = AtomicDependencyStore()
    director.store = store

    await director.add_task_dependency("dependent", "prerequisite")

    assert store.calls[0]["scope_type"] == "platform"
    assert store.calls[0]["workspace_id"] is None
