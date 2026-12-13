"""WP-13 organisational intelligence tests."""
from __future__ import annotations

import pytest

from services.director.organisational_intelligence import (
    GoalOutcome,
    MemoryAccessDenied,
    MemoryRecord,
    OrganisationalIntelligence,
    OrganisationalIntelligenceError,
    build_memory_record,
)


def record(**overrides):
    values = {
        "record_id": "memory-1",
        "tenant_id": "tenant-a",
        "workspace_id": "ws-a",
        "kind": "knowledge",
        "content": "orders above 50 need a second reviewer",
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
        "metric": "orders_fulfilled",
        "target": 10.0,
        "actual": 12.0,
        "evidence_refs": ("evidence:goal",),
        "verified": True,
    }
    values.update(overrides)
    return GoalOutcome(**values)


def test_verified_memory_is_workspace_scoped():
    subject = OrganisationalIntelligence()
    written = subject.write(record())

    assert subject.read(
        record_id=written.record_id, tenant_id="tenant-a", workspace_id="ws-a"
    ) == written
    assert written.to_dict()["execution_authority_granted"] is False


def test_unverified_memory_is_rejected():
    with pytest.raises(
        OrganisationalIntelligenceError, match="memory_write_requires_verified_evidence"
    ):
        OrganisationalIntelligence().write(record(verified=False))


def test_cross_workspace_read_is_denied():
    subject = OrganisationalIntelligence()
    written = subject.write(record())

    with pytest.raises(MemoryAccessDenied, match="memory_cross_workspace_denied"):
        subject.read(
            record_id=written.record_id, tenant_id="tenant-a", workspace_id="ws-b"
        )


def test_cross_tenant_read_is_denied():
    subject = OrganisationalIntelligence()
    written = subject.write(record())

    with pytest.raises(MemoryAccessDenied, match="memory_cross_workspace_denied"):
        subject.read(
            record_id=written.record_id, tenant_id="tenant-b", workspace_id="ws-a"
        )


def test_replay_does_not_duplicate_memory():
    subject = OrganisationalIntelligence()
    first = subject.write(record())
    second = subject.write(record())

    assert first == second
    assert len(subject.query(tenant_id="tenant-a", workspace_id="ws-a")) == 1


def test_query_is_workspace_scoped():
    subject = OrganisationalIntelligence()
    subject.write(record())
    subject.write(record(record_id="memory-2", workspace_id="ws-b"))

    assert [item.record_id for item in subject.query(tenant_id="tenant-a", workspace_id="ws-a")] == ["memory-1"]


def test_goal_outcome_is_measurable_and_verified():
    subject = OrganisationalIntelligence()
    outcome = subject.record_goal(goal())

    assert outcome.achieved is True
    assert subject.goals(tenant_id="tenant-a", workspace_id="ws-a") == (outcome,)
    assert outcome.to_dict()["execution_authority_granted"] is False


def test_unverified_goal_is_rejected():
    with pytest.raises(
        OrganisationalIntelligenceError, match="goal_write_requires_verified_evidence"
    ):
        OrganisationalIntelligence().record_goal(goal(verified=False))


def test_content_hash_is_required():
    with pytest.raises(OrganisationalIntelligenceError, match="memory_content_hash_mismatch"):
        MemoryRecord(
            record_id="memory-1",
            tenant_id="tenant-a",
            workspace_id="ws-a",
            kind="knowledge",
            content="x",
            content_hash="sha256:wrong",
            evidence_refs=("e",),
            verified=True,
        )
