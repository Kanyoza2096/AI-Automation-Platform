"""WP-13 organisational intelligence tests."""
from __future__ import annotations

import pytest

from services.director.evidence_verification import (
    EvidenceRegistry,
    VerificationAuthority,
    build_evidence_record,
    build_verification_record,
    evidence_hashes_for_refs,
)
from services.director.organisational_intelligence import (
    GoalOutcome,
    MemoryAccessDenied,
    MemoryRecord,
    OrganisationalIntelligence,
    OrganisationalIntelligenceError,
    PersistentOrganisationalIntelligence,
    build_memory_record,
)
from tests.verification_support import issue_with_authority_key, trusted_authority


def _registry():
    authority, _, _ = trusted_authority("independent-verifier")
    registry = EvidenceRegistry(verification_authority=authority)
    for ref, workspace_id, trust_class in (
        ("evidence:1", "ws-a", "authoritative"),
        ("evidence:goal", "ws-a", "verified_primary"),
        ("evidence:ws-b", "ws-b", "authoritative"),
        ("evidence:secondary", "ws-a", "secondary"),
    ):
        registry.add_evidence(
            build_evidence_record(
                evidence_id=ref,
                workspace_id=workspace_id,
                mission_id="mission-memory",
                task_id="task-memory",
                source="warehouse",
                source_type="system",
                content=f"content:{ref}",
                trust_class=trust_class,
            )
        )
        verification = build_verification_record(
            verification_id=f"verification:{ref}",
            workspace_id=workspace_id,
            mission_id="mission-memory",
            task_id="task-memory",
            verifier_id="independent-verifier",
            producer_id="producer",
            method="independent_review",
            independent=True,
            evidence_refs=(ref,),
            checked_evidence_hashes=evidence_hashes_for_refs((ref,)),
            result="PASS",
            reason="reviewed",
        )
        verification = issue_with_authority_key(authority, verification)
        registry.add_verification(verification)
    return registry


def _subject():
    return OrganisationalIntelligence(evidence_registry=_registry())


def record(**overrides):
    values = {
        "record_id": "memory-1",
        "tenant_id": "tenant-a",
        "workspace_id": "ws-a",
        "mission_id": "mission-memory",
        "task_id": "task-memory",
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


def test_verified_memory_is_workspace_scoped():
    subject = _subject()
    written = subject.write(record())

    assert subject.read(
        record_id=written.record_id, tenant_id="tenant-a", workspace_id="ws-a"
    ) == written
    assert written.to_dict()["execution_authority_granted"] is False


def test_unverified_memory_is_rejected():
    with pytest.raises(
        OrganisationalIntelligenceError, match="memory_write_requires_verified_evidence"
    ):
        _subject().write(record(verified=False))


def test_cross_workspace_read_is_denied():
    subject = _subject()
    written = subject.write(record())

    with pytest.raises(MemoryAccessDenied, match="memory_cross_workspace_denied"):
        subject.read(
            record_id=written.record_id, tenant_id="tenant-a", workspace_id="ws-b"
        )


def test_cross_tenant_read_is_denied():
    subject = _subject()
    written = subject.write(record())

    with pytest.raises(MemoryAccessDenied, match="memory_cross_workspace_denied"):
        subject.read(
            record_id=written.record_id, tenant_id="tenant-b", workspace_id="ws-a"
        )


def test_replay_does_not_duplicate_memory():
    subject = _subject()
    first = subject.write(record())
    second = subject.write(record())

    assert first == second
    assert len(subject.query(tenant_id="tenant-a", workspace_id="ws-a")) == 1


def test_query_is_workspace_scoped():
    subject = _subject()
    subject.write(record())
    subject.write(
        record(
            record_id="memory-2",
            workspace_id="ws-b",
            evidence_refs=("evidence:ws-b",),
        )
    )

    assert [item.record_id for item in subject.query(tenant_id="tenant-a", workspace_id="ws-a")] == ["memory-1"]


def test_goal_outcome_is_measurable_and_verified():
    subject = _subject()
    outcome = subject.record_goal(goal())

    assert outcome.achieved is True
    assert subject.goals(tenant_id="tenant-a", workspace_id="ws-a") == (outcome,)
    assert outcome.to_dict()["execution_authority_granted"] is False


def test_unverified_goal_is_rejected():
    with pytest.raises(
        OrganisationalIntelligenceError, match="goal_write_requires_verified_evidence"
    ):
        _subject().record_goal(goal(verified=False))


def test_content_hash_is_required():
    with pytest.raises(OrganisationalIntelligenceError, match="memory_content_hash_mismatch"):
        MemoryRecord(
            record_id="memory-1",
            tenant_id="tenant-a",
            workspace_id="ws-a",
            mission_id="mission-memory",
            task_id="task-memory",
            kind="knowledge",
            content="x",
            content_hash="sha256:wrong",
            evidence_refs=("e",),
            verified=True,
        )


def test_verified_memory_fails_closed_without_evidence_authority():
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="memory_verification_authority_unavailable",
    ):
        OrganisationalIntelligence().write(record())


def test_verified_memory_rejects_unknown_evidence_ref():
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="memory_evidence_invalid:evidence_ref_unknown:missing",
    ):
        _subject().write(record(evidence_refs=("missing",)))


def test_verified_memory_rejects_cross_workspace_evidence():
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="memory_evidence_invalid:evidence_ref_workspace_mismatch:evidence:ws-b",
    ):
        _subject().write(record(evidence_refs=("evidence:ws-b",)))


def test_verified_memory_rejects_untrusted_evidence():
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="memory_evidence_invalid:evidence_ref_trust_class_insufficient:evidence:secondary",
    ):
        _subject().write(record(evidence_refs=("evidence:secondary",)))


def test_verified_memory_rejects_unverified_evidence():
    registry = _registry()
    registry.add_evidence(
        build_evidence_record(
            evidence_id="evidence:unverified",
            workspace_id="ws-a",
            mission_id="mission-memory",
            task_id="task-memory",
            source="manual",
            source_type="operator",
            content="unchecked",
            trust_class="authoritative",
        )
    )

    with pytest.raises(
        OrganisationalIntelligenceError,
        match="memory_evidence_invalid:evidence_ref_not_independently_verified:evidence:unverified",
    ):
        OrganisationalIntelligence(evidence_registry=registry).write(
            record(evidence_refs=("evidence:unverified",))
        )


def test_verified_goal_requires_validated_evidence():
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="goal_evidence_invalid:evidence_ref_unknown:missing",
    ):
        _subject().record_goal(goal(evidence_refs=("missing",)))


def test_evidence_registry_rejects_unissued_verification_when_authority_is_configured():
    from services.director.evidence_verification import VerificationContractError

    authority, _, _ = trusted_authority("reviewer")
    registry = EvidenceRegistry(verification_authority=authority)
    registry.add_evidence(
        build_evidence_record(
            evidence_id="evidence:unissued",
            workspace_id="ws-a",
            mission_id="mission-memory",
            task_id="task-memory",
            source="warehouse",
            source_type="system",
            content="content:unissued",
            trust_class="authoritative",
        )
    )
    record = build_verification_record(
        verification_id="verification:unissued",
        workspace_id="ws-a",
        mission_id="mission-memory",
        task_id="task-memory",
        verifier_id="reviewer",
        producer_id="producer",
        method="independent_review",
        independent=True,
        evidence_refs=("evidence:unissued",),
        checked_evidence_hashes=evidence_hashes_for_refs(("evidence:unissued",)),
        result="PASS",
        reason="reviewed",
    )

    with pytest.raises(
        VerificationContractError, match="evidence_registry_verification_not_issued"
    ):
        registry.add_verification(record)

    record = issue_with_authority_key(authority, record)
    registry.add_verification(record)
    assert registry.validate_refs(("evidence:unissued",), workspace_id="ws-a")


def test_evidence_registry_without_authority_fails_closed():
    from services.director.evidence_verification import VerificationContractError

    registry = EvidenceRegistry()
    record = build_verification_record(
        verification_id="verification:no-authority",
        workspace_id="ws-a",
        mission_id="mission-memory",
        task_id="task-memory",
        verifier_id="reviewer",
        producer_id="producer",
        method="independent_review",
        independent=True,
        evidence_refs=("evidence:1",),
        checked_evidence_hashes=evidence_hashes_for_refs(("evidence:1",)),
        result="PASS",
        reason="reviewed",
    )

    with pytest.raises(
        VerificationContractError,
        match="evidence_registry_verification_authority_unavailable",
    ):
        registry.add_verification(record)

class PersistentMemoryStore:
    def __init__(self):
        self.records = {}
        self.goals_by_id = {}

    async def get_memory(self, *, record_id, tenant_id, workspace_id):
        value = self.records.get((workspace_id, record_id))
        if value and value.get("tenant_id") == tenant_id:
            return dict(value)
        return None

    async def save_memory(self, payload):
        key = (payload["workspace_id"], payload["record_id"])
        prior = self.records.get(key)
        if prior is not None and prior != payload:
            raise ValueError("idempotency_conflict")
        self.records[key] = dict(payload)
        return dict(payload)

    async def list_memory(self, *, tenant_id, workspace_id, kind=None, limit=100):
        values = [
            dict(value) for (scope, _), value in self.records.items()
            if scope == workspace_id
            and value.get("tenant_id") == tenant_id
            and (kind is None or value.get("kind") == kind)
        ]
        return tuple(values[:limit])

    async def get_goal(self, *, goal_id, tenant_id, workspace_id):
        value = self.goals_by_id.get((workspace_id, goal_id))
        if value and value.get("tenant_id") == tenant_id:
            return dict(value)
        return None

    async def save_goal(self, payload):
        key = (payload["workspace_id"], payload["goal_id"])
        prior = self.goals_by_id.get(key)
        if prior is not None and prior != payload:
            raise ValueError("idempotency_conflict")
        self.goals_by_id[key] = dict(payload)
        return dict(payload)

    async def list_goals(self, *, tenant_id, workspace_id, limit=100):
        values = [
            dict(value) for (scope, _), value in self.goals_by_id.items()
            if scope == workspace_id and value.get("tenant_id") == tenant_id
        ]
        return tuple(values[:limit])


@pytest.mark.asyncio
async def test_persistent_memory_survives_service_recreation_and_remains_workspace_scoped():
    store = PersistentMemoryStore()
    first_process = PersistentOrganisationalIntelligence(
        store=store, evidence_registry=_registry()
    )
    written = await first_process.write(record())

    second_process = PersistentOrganisationalIntelligence(
        store=store, evidence_registry=_registry()
    )
    restored = await second_process.read(
        record_id=written.record_id,
        tenant_id="tenant-a",
        workspace_id="ws-a",
    )
    assert restored == written
    assert await second_process.query(
        tenant_id="tenant-a", workspace_id="ws-a"
    ) == (written,)
    assert await second_process.query(
        tenant_id="tenant-a", workspace_id="ws-b"
    ) == ()


@pytest.mark.asyncio
async def test_persistent_memory_rejects_unverified_or_unregistered_evidence():
    subject = PersistentOrganisationalIntelligence(
        store=PersistentMemoryStore(), evidence_registry=_registry()
    )
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="memory_write_requires_verified_evidence",
    ):
        await subject.write(record(verified=False))
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="memory_evidence_invalid",
    ):
        await subject.write(record(evidence_refs=("not-registered",)))


@pytest.mark.asyncio
async def test_persistent_goal_outcomes_require_signed_evidence_and_survive_recreation():
    store = PersistentMemoryStore()
    first_process = PersistentOrganisationalIntelligence(
        store=store, evidence_registry=_registry()
    )
    saved = await first_process.record_goal(goal())

    second_process = PersistentOrganisationalIntelligence(
        store=store, evidence_registry=_registry()
    )
    restored = await second_process.goals(
        tenant_id="tenant-a", workspace_id="ws-a"
    )
    assert restored == (saved,)
    assert restored[0].achieved is True
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="goal_write_requires_verified_evidence",
    ):
        await second_process.record_goal(goal(verified=False))

def test_verified_memory_rejects_evidence_from_another_mission():
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="memory_evidence_invalid",
    ):
        _subject().write(record(mission_id="mission-other"))


def test_verified_memory_rejects_evidence_from_another_task():
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="memory_evidence_invalid",
    ):
        _subject().write(record(task_id="task-other"))


def test_verified_goal_rejects_evidence_from_another_mission_or_task():
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="goal_evidence_invalid",
    ):
        _subject().record_goal(goal(mission_id="mission-other"))
    with pytest.raises(
        OrganisationalIntelligenceError,
        match="goal_evidence_invalid",
    ):
        _subject().record_goal(goal(task_id="task-other"))

