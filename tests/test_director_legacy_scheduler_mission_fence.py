import pytest

from services.director import Director
from services.director.core import (
    CANONICAL_MISSION_SOURCE_PREFIX,
    is_canonical_mission_task,
)
from services.director.models import Authority, Risk, Sector, Status, Task


def _mission_task(task_id, *, status=Status.APPROVED, depends_on=None, sources=None):
    return Task(
        id=task_id,
        sector=Sector.SELF,
        description=task_id,
        capability="self_diagnostic",
        authority=Authority.SUGGEST,
        risk=Risk.LOW,
        status=status,
        workspace_id="ws-a",
        mission_id="mission-a",
        depends_on=list(depends_on or []),
        sources=list(sources or []),
    )


def _legacy_task(task_id, *, status=Status.PLANNED, mission_id=None):
    return Task(
        id=task_id,
        sector=Sector.SELF,
        description=task_id,
        capability="self_diagnostic",
        authority=Authority.SUGGEST,
        risk=Risk.LOW,
        status=status,
        mission_id=mission_id,
    )


def test_canonical_mission_task_detection_uses_marker_and_staging_prefix():
    assert is_canonical_mission_task(_mission_task("dir_mis_abc")) is True
    assert is_canonical_mission_task(
        _mission_task("operator-task", sources=[CANONICAL_MISSION_SOURCE_PREFIX + "mission-a"])
    ) is True
    # A synthetic mission id from the legacy dependency API is not a canonical
    # mission; those tasks stay on the legacy scheduling path.
    assert is_canonical_mission_task(_legacy_task("a", mission_id="mission_deadbeefcafe")) is False
    assert is_canonical_mission_task(_legacy_task("dir_mis_abc")) is False


@pytest.mark.asyncio
async def test_legacy_scheduler_does_not_block_canonical_mission_task(monkeypatch):
    director = Director(supabase_client=None)
    task = _mission_task("dir_mis_dependency", depends_on=["dir_mis_prerequisite"])
    await director.store.save_task(task)
    director.tasks = {task.id: task}
    published = []
    monkeypatch.setattr(
        "services.director.core._publish_event",
        lambda *args, **kwargs: published.append(args),
    )

    await director._execute_due_async()

    assert task.status == Status.APPROVED
    assert task.error is None
    assert director.store.tasks[task.id]["status"] == Status.APPROVED
    assert published == []


@pytest.mark.asyncio
async def test_legacy_scheduler_does_not_execute_canonical_mission_task(monkeypatch):
    director = Director(supabase_client=None)
    task = _mission_task("dir_mis_ready")
    await director.store.save_task(task)
    director.tasks = {task.id: task}
    executed = []

    async def record(task_id):
        executed.append(task_id)

    monkeypatch.setattr(director, "_execute_with_semaphore", record)

    await director._execute_due_async()

    assert executed == []
    assert task.status == Status.APPROVED
    assert director.store.tasks[task.id]["status"] == Status.APPROVED


@pytest.mark.asyncio
async def test_direct_legacy_execution_refuses_canonical_mission_task():
    director = Director(supabase_client=None)
    task = _mission_task("dir_mis_direct")
    await director.store.save_task(task)
    director.tasks = {task.id: task}

    result = await director._execute_async(task.id)

    assert result is task
    assert task.status == Status.APPROVED
    assert task.result is None
    assert task.error is None
    assert director.store.tasks[task.id]["status"] == Status.APPROVED


@pytest.mark.asyncio
async def test_legacy_task_with_synthetic_mission_id_is_still_scheduled(monkeypatch):
    director = Director(supabase_client=None)
    task = _legacy_task("legacy-task", mission_id="mission_deadbeefcafe")
    director.tasks = {task.id: task}
    executed = []

    async def record(task_id):
        executed.append(task_id)

    monkeypatch.setattr(director, "_execute_with_semaphore", record)

    await director._execute_due_async()

    assert executed == ["legacy-task"]
