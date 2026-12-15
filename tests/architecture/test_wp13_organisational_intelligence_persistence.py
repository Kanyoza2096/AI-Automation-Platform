"""WP13 durable organisational intelligence event-journal tests."""
from __future__ import annotations

from typing import Any

import pytest

from services.director.organisational_intelligence import (
    GoalOutcome,
    MemoryAccessDenied,
    OrganisationalIntelligenceError,
    build_memory_record,
)
from services.director.organisation­al_intelligence_persistence import (
    GOAL_EVENT,
    MEMORY_EVENT,
    MissionEventOrganisationalIntelligenceStore,
)
from tests.architecture.test_wp13_organisational_intelligence import _registry


class FakeMissionStore:
    def __init__(self):
        self.missions = {
            ("ws-a", "mission-memory"): {
                "mission_id": "mission-memory",
                "scope_type": "workspace",
                "workspace_id": "ws-a",
                "task_ids": ["task-memory"],
                "status": "admitted",
                "phase": "admission",
                "version": 0,
                "state_snapshot": {"task_ids": ["task-memory"]},
            }
        }
        self.events: dict[str, list[dict[str, Any]]] = {}

    async def get_mission(self, *, mission_id, scope_type, workspace_id=None):
        if scope_type != "workspace":
            return None
        row = self.missions.get((workspace_id, mission_id))
        return dict(row) if row else None

    async def append_event(self, event):
        key = (event.workspace_id, event.mission_id)
        mission = self.missions.get(key)
        if mission is None:
            return {"error": "director_mission_scope_mismatch"}
        rows = self.events.setdefault(event.mission_id, [])
        existing = next((r for r in rows if r["idempotency_key"] == event.idempotency_key), None)
        if existing:
            if existing["request_fingerprint"] != event.request_fingerprint:
                return {"error": "director_mission_event_idempotency_conflict"}
            return {"replayed": True, "version": mission["version"]}
        if mission["version"] != event.expected_version:
            return {"error": "director_mission_version_conflict"}
        if event.task_id not in mission["task_ids"]:
            return {"error": "director_mission_event_task_scope_mismatch"}
        sequence = mission["version"] + 1
        rows.append({
            "mission_id": event.mission_id,
            "scope_type": event.scope_type,
            "workspace_id": event.workspace_id,
            "sequence_number": sequence,
            "event_type": event.event_type,
            "task_id": event.task_id,
            "idempotency_key": event.idempotency_key,
            "request_fingerprint": event.request_fingerprint,
            "payload": dict(event.payload),
            "evidence_refs": list(event.evidence_refs),
        })
        mission["version"] = sequence
        mission["state_snapshot"] = dict(event.state_snapshot)
        return {"replayed": False, "version": sequence}

    async def list_workspace_missions(self, *, workspace_id, limit=100, offset=0):
        rows = [
            dict(m) for (ws, _), m in self.missions.items()
            if ws == workspace_id
        ]
        page = rows[offset:offset + limit]
        has_more = offset + limit < len(rows)
        return {
            "missions": page,
            "has_more": has_more,
            "next_offset": offset + limit if has_more else None,
        }

    async def list_events_page(
        self, *, mission_id, scope_type, workspace_id=None,
        after_sequence=None, limit=500,
    ):
        rows = [
            row for row in self.events.get(mission_id, [])
            if row["scope_type"] == scope_type
            and row["workspace_id"] == workspace_id
            and (after_sequence is None or row["sequence_number"] > after_sequence)
        ]
        return rows[:limit]


def memory(**overrides):
    values = {
        "record_id": "memory-1",
        "tenant_id": "tenant-a",
        "workspace_id": "ws-a",
        "mission_id": "mission-memory",
        "task_id": "task-memory",
        "kind": "knowledge",
        "content": "Verified operating constraint",
        "evidence_refs": ("evidence:1",),
        "verified": True,
    }
    values.update(overrides)
    return build_memory_record(**values)


def goal(**overrides):
    values = {
        "goal_id": "goal-1",
        "tenant_id": "tenant-a",
        "workspace_id": "ws-a",
        "mission_id": "mission-memory",
        "task_id": "task-memory",
        "metric": "orders_fulfilled",
        "target": 10.0,
        "actual": 12.0,
        "evidence_refs": ("evidence:goal",),
        "verified": True,
    }
    values.update(overrides)
    return GoalOutcome(**values)


def subject(db=None, registry=None):
    return MissionEventOrganisationalIntelligenceStore(
        db or FakeMissionStore(), evidence_registry=registry or _registry()
    )


@pytest.mark.asyncio
async def test_memory_survives_store_reconstruction_and_is_idempotent():
    db = FakeMissionStore()
    expected = memory()
    first = subject(db)
    assert await first.write_memory(expected) == expected
    assert await first.write_memory(expected) == expected
    assert db.missions[("ws-a", "mission-memory")]["version"] == 1

    restarted = subject(db)
    assert await restarted.read_memory(
        record_id="memory-1", tenant_id="tenant-a", workspace_id="ws-a"
    ) == expected
    assert await restarted.query_memory(
        tenant_id="tenant-a", workspace_id="ws-a", kind="knowledge"
    ) == (expected,)


@pytest.mark.asyncio
async def test_memory_read_denies_cross_tenant_and_isolates_workspace():
    db = FakeMissionStore()
    store = subject(db)
    expected = memory()
    await store.write_memory(expected)

    with pytest.raises(MemoryAccessDenied, match="memory_cross_workspace_denied"):
        await store.read_memory(
            record_id="memory-1", tenant_id="tenant-b", workspace_id="ws-a"
        )
    with pytest.raises(OrganisationalIntelligenceError, match="memory_record_not_found"):
        await store.read_memory(
            record_id="memory-1", tenant_id="tenant-a", workspace_id="ws-b"
        )


@pytest.mark.asyncio
async def test_changed_payload_cannot_reuse_event_idempotency_key():
    db = FakeMissionStore()
    store = subject(db)
    await store.write_memory(memory())
    with pytest.raises(OrganisationalIntelligenceError, match="wp13_event_append_failed"):
        await store.write_memory(memory(content="changed content"))


@pytest.mark.asyncio
async def test_goal_outcomes_survive_store_reconstruction():
    db = FakeMissionStore()
    expected = goal()
    first = subject(db)
    assert await first.record_goal(expected) == expected
    assert await first.record_goal(expected) == expected
    assert db.missions[("ws-a", "mission-memory")]["version"] == 1

    restarted = subject(db)
    assert await restarted.list_goals(
        tenant_id="tenant-a", workspace_id="ws-a"
    ) == (expected,)
    assert db.events["mission-memory"][0]["event_type"] == GOAL_EVENT


@pytest.mark.asyncio
async def test_goal_outcomes_are_tenant_scoped():
    store = subject()
    await store.record_goal(goal())
    assert await store.list_goals(
        tenant_id="tenant-b", workspace_id="ws-a"
    ) == ()


@pytest.mark.asyncio
async def test_memory_content_hash_tampering_fails_closed():
    db = FakeMissionStore()
    store = subject(db)
    await store.write_memory(memory())
    db.events["mission-memory"][0]["payload"]["content"] = "tampered"
    with pytest.raises(OrganisationalIntelligenceError, match="memory_event_payload_invalid"):
        await subject(db).read_memory(
            record_id="memory-1", tenant_id="tenant-a", workspace_id="ws-a"
        )


@pytest.mark.asyncio
async def test_persistence_fails_closed_without_evidence_authority():
    store = subject(registry=None)
    store.evidence_registry = None
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="memory_verification_authority_unavailable",
    ):
        await store.write_memory(memory())


@pytest.mark.asyncio
async def test_cross_mission_and_cross_task_evidence_are_rejected():
    store = subject()
    with pytest.raises(OrganisationalIntelligenceError, match="mission_mismatch"):
        await store.write_memory(memory(mission_id="other-mission"))
    with pytest.raises(OrganisationalIntelligenceError, match="task_mismatch"):
        await store.record_goal(goal(task_id="other-task"))



def test_goal_outcome_rejects_non_finite_metrics_and_non_boolean_verification():
    with pytest.raises(OrganisationalIntelligenceError, match="goal_actual_invalid"):
        goal(actual=float("nan"))
    with pytest.raises(OrganisationalIntelligenceError, match="goal_verified_flag_invalid"):
        goal(verified=1)
