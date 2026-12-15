"""WP13 durable organisational intelligence persistence tests."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.director.organisational_intelligence import (
    GoalOutcome,
    MemoryRecord,
    OrganisationalIntelligenceError,
)
from services.director.organisational_intelligence_persistence import (
    SupabaseOrganisationalIntelligenceStore,
)
from services.director.evidence_verification import (
    EvidenceRegistry, build_evidence_record, build_verification_record,
    evidence_hashes_for_refs,
)
from tests.verification_support import issue_with_authority_key, trusted_authority


def evidence_registry():
    authority, _, _ = trusted_authority("wp13-persistence-verifier")
    registry = EvidenceRegistry(verification_authority=authority)
    for ref in ("evidence:1", "evidence:goal-1"):
        registry.add_evidence(build_evidence_record(
            evidence_id=ref, workspace_id="workspace-a", mission_id="mission-a",
            task_id="task-a", source="test-source", source_type="system",
            content=f"verified:{ref}", trust_class="authoritative",
        ))
        verification = build_verification_record(
            verification_id=f"verification:{ref}", workspace_id="workspace-a",
            mission_id="mission-a", task_id="task-a",
            verifier_id="wp13-persistence-verifier", producer_id="producer",
            method="independent_review", independent=True, evidence_refs=(ref,),
            checked_evidence_hashes=evidence_hashes_for_refs((ref,)),
            result="PASS", reason="independently checked",
        )
        registry.add_verification(issue_with_authority_key(authority, verification))
    return registry


class FakeQuery:
    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.filters = []
        self.insert_row = None
        self.limit_value = None

    def select(self, _columns):
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def order(self, *_args, **_kwargs):
        return self

    def insert(self, row):
        self.insert_row = dict(row)
        return self

    def execute(self):
        rows = self.db.rows.setdefault(self.table, [])
        if self.insert_row is not None:
            if any(row["memory_id"] == self.insert_row["memory_id"] for row in rows):
                raise RuntimeError("duplicate key")
            rows.append(self.insert_row)
            return SimpleNamespace(data=[self.insert_row])
        selected = [
            row for row in rows
            if all(row.get(key) == value for key, value in self.filters)
        ]
        if self.limit_value is not None:
            selected = selected[: self.limit_value]
        return SimpleNamespace(data=selected)


class FakeDatabase:
    def __init__(self):
        self.rows = {"agent_memories": []}

    def table(self, name):
        return FakeQuery(self, name)


def memory(**overrides):
    values = {
        "record_id": "memory-durable-1",
        "tenant_id": "tenant-a",
        "workspace_id": "workspace-a",
        "mission_id": "mission-a",
        "task_id": "task-a",
        "kind": "knowledge",
        "content": "Verified operating constraint",
        "content_hash": "sha256:2f1e6c9b",
        "evidence_refs": ("evidence:1",),
        "verified": True,
        "created_at": "2026-12-15T08:00:00+00:00",
    }
    values.update(overrides)
    import hashlib
    values["content_hash"] = "sha256:" + hashlib.sha256(values["content"].encode()).hexdigest()
    return MemoryRecord(**values)


def goal(**overrides):
    values = {
        "goal_id": "goal-durable-1",
        "tenant_id": "tenant-a",
        "workspace_id": "workspace-a",
        "mission_id": "mission-a",
        "task_id": "task-a",
        "metric": "orders_fulfilled",
        "target": 10.0,
        "actual": 12.0,
        "evidence_refs": ("evidence:goal-1",),
        "verified": True,
        "recorded_at": "2026-12-15T08:00:00+00:00",
    }
    values.update(overrides)
    return GoalOutcome(**values)


def test_memory_survives_store_reconstruction_and_is_idempotent():
    db = FakeDatabase()
    first_store = SupabaseOrganisationalIntelligenceStore(db, evidence_registry=evidence_registry())
    expected = memory()
    first_store.write_memory(expected)

    restarted_store = SupabaseOrganisationalIntelligenceStore(db, evidence_registry=evidence_registry())
    assert restarted_store.read_memory(
        record_id=expected.record_id,
        tenant_id="tenant-a",
        workspace_id="workspace-a",
    ) == expected
    assert restarted_store.write_memory(expected) == expected
    assert len(db.rows["agent_memories"]) == 1


def test_memory_read_enforces_tenant_and_workspace_scope():
    store = SupabaseOrganisationalIntelligenceStore(FakeDatabase(), evidence_registry=evidence_registry())
    expected = memory()
    store.write_memory(expected)

    with pytest.raises(PermissionError, match="memory_cross_workspace_denied"):
        store.read_memory(
            record_id=expected.record_id,
            tenant_id="tenant-b",
            workspace_id="workspace-a",
        )
    with pytest.raises(OrganisationalIntelligenceError, match="memory_record_not_found"):
        store.read_memory(
            record_id=expected.record_id,
            tenant_id="tenant-a",
            workspace_id="workspace-b",
        )


def test_memory_id_cannot_be_reused_for_different_content():
    store = SupabaseOrganisationalIntelligenceStore(FakeDatabase(), evidence_registry=evidence_registry())
    store.write_memory(memory())
    with pytest.raises(OrganisationalIntelligenceError, match="wp13_memory_id_conflict"):
        store.write_memory(memory(content="Different content"))


def test_goal_outcomes_survive_store_reconstruction():
    db = FakeDatabase()
    first_store = SupabaseOrganisationalIntelligenceStore(db, evidence_registry=evidence_registry())
    expected = goal()
    assert first_store.record_goal(expected) == expected

    restarted_store = SupabaseOrganisationalIntelligenceStore(db, evidence_registry=evidence_registry())
    assert restarted_store.list_goals(
        tenant_id="tenant-a", workspace_id="workspace-a"
    ) == (expected,)
    assert restarted_store.record_goal(expected) == expected
    assert len(db.rows["agent_memories"]) == 1


def test_goal_outcomes_are_tenant_scoped():
    db = FakeDatabase()
    store = SupabaseOrganisationalIntelligenceStore(db, evidence_registry=evidence_registry())
    store.record_goal(goal())
    assert store.list_goals(
        tenant_id="tenant-b", workspace_id="workspace-a"
    ) == ()


def test_durable_memory_fingerprint_tampering_fails_closed():
    db = FakeDatabase()
    store = SupabaseOrganisationalIntelligenceStore(db, evidence_registry=evidence_registry())
    expected = memory()
    store.write_memory(expected)
    db.rows["agent_memories"][0]["content"] = "tampered"

    with pytest.raises(OrganisationalIntelligenceError, match="wp13_durable_memory_integrity_failed"):
        store.read_memory(
            record_id=expected.record_id,
            tenant_id="tenant-a",
            workspace_id="workspace-a",
        )



def test_durable_write_fails_closed_without_signed_evidence_authority():
    store = SupabaseOrganisationalIntelligenceStore(FakeDatabase())
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="memory_verification_authority_unavailable",
    ):
        store.write_memory(memory())
