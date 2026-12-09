"""Outcome-derived awaiting-review mission coverage.

The mission state machine handles ``mission.awaiting_review`` and both
``task.verified`` and ``task.advisory.verified`` accept a mission in that
status, but before this change nothing emitted the transition. A workspace
mission whose tasks had all stopped executing but still awaited verification
stayed ``running`` forever, so its persisted status did not reflect the
persisted outcomes.

These tests exercise the real ``MissionOrchestrationRuntime`` over an
in-memory durable store modelled on the production contract. They prove that
awaiting-review is derived only from truthful persisted outcomes and that the
transition grants no verification or execution authority.
"""

from __future__ import annotations

import pytest

from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.state_machine import MissionTransitionRejected
from services.director.orchestration.runtime import MissionTaskNotReady
from tests.test_director_mission_runtime import MemoryMissionStore


def _multi_task_store(statuses: dict[str, str]) -> MemoryMissionStore:
    """Build a workspace mission whose canonical rows and journal agree."""
    store = MemoryMissionStore()
    task_ids = list(statuses)
    store.row["task_ids"] = task_ids
    store.row["state_snapshot"]["task_ids"] = task_ids
    store.row["state_snapshot"]["task_status"] = dict(statuses)

    first_id = task_ids[0]
    store.task_id = first_id
    store.task["id"] = first_id
    store.task["payload"]["id"] = first_id
    store.task["status"] = statuses[first_id]
    store.task["payload"]["status"] = statuses[first_id]
    for task_id in task_ids[1:]:
        store.extra_tasks[task_id] = {
            "id": task_id,
            "scope_type": "workspace",
            "workspace_id": store.workspace_id,
            "status": statuses[task_id],
            "payload": {
                "id": task_id,
                "scope_type": "workspace",
                "workspace_id": store.workspace_id,
                "mission_id": store.mission_id,
                "status": statuses[task_id],
            },
        }
    return store


def _event_types(store: MemoryMissionStore) -> list[str]:
    return [event["event_type"] for event in store.events]


async def _runtime(store: MemoryMissionStore) -> MissionOrchestrationRuntime:
    return MissionOrchestrationRuntime(store=store, adapters=AdapterRegistry())


@pytest.mark.asyncio
async def test_awaiting_review_commits_from_completed_and_verified_tasks():
    store = _multi_task_store({"task-a": "completed", "task-b": "verified"})
    runtime = await _runtime(store)

    snapshot = await runtime.awaiting_review_mission(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        idempotency_key="awaiting-review-key-001",
        correlation_id="awaiting-review-corr-001",
        reason="Engine work is done; waiting on the operator.",
    )

    assert snapshot.status == "awaiting_review"
    assert snapshot.phase == "review"
    assert store.row["status"] == "awaiting_review"
    assert _event_types(store)[-1] == "mission.awaiting_review"
    event = store.events[-1]
    assert event["actor_type"] == "director"
    assert event["actor_id"] == "director"
    assert "1 of 2 tasks pending" in event["payload"]["reason"]
    assert "waiting on the operator" in event["payload"]["reason"]


@pytest.mark.asyncio
async def test_awaiting_review_commits_when_every_task_is_completed():
    store = _multi_task_store({"task-a": "completed", "task-b": "completed"})
    runtime = await _runtime(store)

    snapshot = await runtime.awaiting_review_mission(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        idempotency_key="awaiting-review-key-002",
        correlation_id="awaiting-review-corr-002",
    )

    assert snapshot.status == "awaiting_review"
    assert "2 of 2 tasks pending" in store.events[-1]["payload"]["reason"]


@pytest.mark.asyncio
async def test_awaiting_review_refuses_a_fully_verified_mission():
    store = _multi_task_store({"task-a": "verified", "task-b": "verified"})
    runtime = await _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="mission_has_no_task_awaiting_verification"):
        await runtime.awaiting_review_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="awaiting-review-key-003",
            correlation_id="awaiting-review-corr-003",
        )

    assert "mission.awaiting_review" not in _event_types(store)


@pytest.mark.asyncio
async def test_awaiting_review_refuses_a_failed_task():
    store = _multi_task_store({"task-a": "completed", "task-b": "failed"})
    runtime = await _runtime(store)

    with pytest.raises(
        MissionTransitionRejected, match="mission_has_pending_or_failed_task_outcomes"
    ):
        await runtime.awaiting_review_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="awaiting-review-key-004",
            correlation_id="awaiting-review-corr-004",
        )

    assert "mission.awaiting_review" not in _event_types(store)


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_status", ["approval_required", "approved", "executing", "blocked"])
async def test_awaiting_review_refuses_while_work_remains(pending_status):
    store = _multi_task_store({"task-a": "completed", "task-b": pending_status})
    runtime = await _runtime(store)

    with pytest.raises(
        MissionTransitionRejected, match="mission_has_pending_or_failed_task_outcomes"
    ):
        await runtime.awaiting_review_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="awaiting-review-key-005",
            correlation_id="awaiting-review-corr-005",
        )

    assert "mission.awaiting_review" not in _event_types(store)


@pytest.mark.asyncio
async def test_awaiting_review_refuses_an_active_agent():
    store = _multi_task_store({"task-a": "completed", "task-b": "verified"})
    store.row["state_snapshot"]["agents"] = {"agent-1": {"status": "running"}}
    runtime = await _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="mission_has_active_agents"):
        await runtime.awaiting_review_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="awaiting-review-key-006",
            correlation_id="awaiting-review-corr-006",
        )

    assert "mission.awaiting_review" not in _event_types(store)


@pytest.mark.asyncio
async def test_awaiting_review_refuses_unresolved_collaboration():
    store = _multi_task_store({"task-a": "completed", "task-b": "verified"})
    store.row["state_snapshot"]["pending_questions"] = {
        "question-1": {"task_id": "task-a", "from_engine": "content_intelligence"}
    }
    runtime = await _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="mission_has_unresolved_collaboration"):
        await runtime.awaiting_review_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="awaiting-review-key-007",
            correlation_id="awaiting-review-corr-007",
        )

    assert "mission.awaiting_review" not in _event_types(store)


@pytest.mark.asyncio
async def test_awaiting_review_refuses_a_journal_canonical_disagreement():
    store = _multi_task_store({"task-a": "completed", "task-b": "verified"})
    store.row["state_snapshot"]["task_status"]["task-a"] = "executing"
    runtime = await _runtime(store)

    with pytest.raises(MissionTaskNotReady, match="mission_task_state_not_reconciled"):
        await runtime.awaiting_review_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="awaiting-review-key-008",
            correlation_id="awaiting-review-corr-008",
        )

    assert "mission.awaiting_review" not in _event_types(store)


@pytest.mark.asyncio
async def test_awaiting_review_refuses_a_missing_task_row():
    store = _multi_task_store({"task-a": "completed", "task-b": "verified"})
    store.extra_tasks.pop("task-b")
    runtime = await _runtime(store)

    with pytest.raises(MissionTaskNotReady, match="mission_task_not_found"):
        await runtime.awaiting_review_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="awaiting-review-key-009",
            correlation_id="awaiting-review-corr-009",
        )


@pytest.mark.asyncio
async def test_awaiting_review_is_idempotent_and_writes_no_second_event():
    store = _multi_task_store({"task-a": "completed", "task-b": "verified"})
    runtime = await _runtime(store)

    first = await runtime.awaiting_review_mission(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        idempotency_key="awaiting-review-key-010",
        correlation_id="awaiting-review-corr-010",
    )
    event_count = len(store.events)
    second = await runtime.awaiting_review_mission(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        idempotency_key="awaiting-review-key-011",
        correlation_id="awaiting-review-corr-011",
    )

    assert first.status == "awaiting_review"
    assert second.status == "awaiting_review"
    assert second.version == first.version
    assert len(store.events) == event_count


@pytest.mark.asyncio
async def test_awaiting_review_refuses_a_terminal_mission():
    store = _multi_task_store({"task-a": "completed", "task-b": "verified"})
    store.row["status"] = "completed"
    runtime = await _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="mission_is_terminal"):
        await runtime.awaiting_review_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="awaiting-review-key-012",
            correlation_id="awaiting-review-corr-012",
        )


@pytest.mark.asyncio
async def test_awaiting_review_requires_a_workspace_scope():
    store = _multi_task_store({"task-a": "completed", "task-b": "verified"})
    runtime = await _runtime(store)

    with pytest.raises(
        MissionTransitionRejected, match="mission_awaiting_review_requires_workspace_scope"
    ):
        await runtime.awaiting_review_mission(
            mission_id=store.mission_id,
            workspace_id="",
            idempotency_key="awaiting-review-key-013",
            correlation_id="awaiting-review-corr-013",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "idempotency_key, correlation_id, match",
    [
        (" short ", "awaiting-review-corr-014", "mission_awaiting_review_idempotency_key_invalid"),
        ("awaiting-review-key-015", "", "mission_awaiting_review_correlation_id_invalid"),
    ],
)
async def test_awaiting_review_rejects_invalid_identity(idempotency_key, correlation_id, match):
    store = _multi_task_store({"task-a": "completed", "task-b": "verified"})
    runtime = await _runtime(store)

    with pytest.raises(MissionTransitionRejected, match=match):
        await runtime.awaiting_review_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )


@pytest.mark.asyncio
async def test_awaiting_review_does_not_satisfy_the_completion_health_gate():
    store = _multi_task_store({"task-a": "completed", "task-b": "verified"})
    runtime = await _runtime(store)

    await runtime.awaiting_review_mission(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        idempotency_key="awaiting-review-key-016",
        correlation_id="awaiting-review-corr-016",
    )

    health = await runtime.assess_mission_health(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert health.classification != "HEALTHY"
    assert health.execution_authority_granted is False

    with pytest.raises(MissionTransitionRejected, match="mission_health_not_healthy"):
        await runtime.complete_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="awaiting-review-complete-016",
            correlation_id="awaiting-review-corr-016",
        )
    assert "mission.completed" not in _event_types(store)
