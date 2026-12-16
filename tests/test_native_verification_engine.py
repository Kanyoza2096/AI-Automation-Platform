from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import pytest

from services.director.evidence_verification import (
    EvidenceRecord,
    VerificationAuthority,
    build_evidence_record,
)
from services.verification.engine import (
    NativeKdoVerificationEngine,
    VerificationAssessment,
    VerificationEngineError,
    VerificationTask,
)


class EvidenceSource:
    def __init__(self, records):
        self.records = records

    async def load_task_evidence(self, *, workspace_id, mission_id, task_id):
        return self.records


class Reviewer:
    async def review(self, task, evidence):
        assert task.task_id == "task-1"
        assert evidence
        return VerificationAssessment(
            result="PASS",
            reason="The independently checked evidence satisfies the task criteria.",
            method="native_kdo_independent_review",
        )


class RecordStore:
    def __init__(self, fail=False):
        self.records = []
        self.fail = fail

    async def persist(self, record):
        if self.fail:
            raise RuntimeError("storage unavailable")
        self.records.append(record)


def evidence_record():
    return build_evidence_record(
        evidence_id="evidence:1",
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        source="trusted-source",
        source_type="canonical_task_artifact",
        content={"result": "complete"},
        trust_class="authoritative",
    )


def task(producer_id="content-drafter"):
    return VerificationTask(
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        producer_id=producer_id,
        objective="Check the completed task against its evidence.",
    )


@pytest.mark.asyncio
async def test_native_engine_signs_and_persists_independent_verification():
    private_key = Ed25519PrivateKey.generate()
    store = RecordStore()
    engine = NativeKdoVerificationEngine(
        verifier_id="kdo-native-verifier",
        private_signing_key=private_key,
        evidence_source=EvidenceSource([evidence_record()]),
        reviewer=Reviewer(),
        record_store=store,
    )
    record = await engine.verify_task(task=task(), verification_id="verify-1")
    authority = VerificationAuthority(
        trusted_verifiers={"kdo-native-verifier": private_key.public_key()}
    )

    assert record.signature.startswith("ed25519:")
    assert record.independent is True
    assert record.verifier_id != record.producer_id
    assert authority.verify_signature(record)
    assert authority.is_issued(record)  # Independent PASS with evidence may authorize completion.
    assert store.records == [record]
    assert not hasattr(engine, "private_signing_key")


@pytest.mark.asyncio
async def test_native_engine_rejects_producer_self_verification():
    engine = NativeKdoVerificationEngine(
        verifier_id="content-drafter",
        private_signing_key=Ed25519PrivateKey.generate(),
        evidence_source=EvidenceSource([evidence_record()]),
        reviewer=Reviewer(),
        record_store=RecordStore(),
    )
    with pytest.raises(
        VerificationEngineError, match="not_independent_of_producer"
    ):
        await engine.verify_task(
            task=task(producer_id="content-drafter"),
            verification_id="verify-2",
        )


@pytest.mark.asyncio
async def test_native_engine_rejects_cross_scope_evidence():
    wrong_scope = build_evidence_record(
        evidence_id="evidence:foreign",
        workspace_id="ws-other",
        mission_id="mission-1",
        task_id="task-1",
        source="trusted-source",
        source_type="canonical_task_artifact",
        content={"result": "complete"},
        trust_class="authoritative",
    )
    engine = NativeKdoVerificationEngine(
        verifier_id="kdo-native-verifier",
        private_signing_key=Ed25519PrivateKey.generate(),
        evidence_source=EvidenceSource([wrong_scope]),
        reviewer=Reviewer(),
        record_store=RecordStore(),
    )
    with pytest.raises(VerificationEngineError, match="evidence_scope_mismatch"):
        await engine.verify_task(task=task(), verification_id="verify-3")


@pytest.mark.asyncio
async def test_native_engine_does_not_return_unpersisted_verification():
    engine = NativeKdoVerificationEngine(
        verifier_id="kdo-native-verifier",
        private_signing_key=Ed25519PrivateKey.generate(),
        evidence_source=EvidenceSource([evidence_record()]),
        reviewer=Reviewer(),
        record_store=RecordStore(fail=True),
    )
    with pytest.raises(
        VerificationEngineError, match="record_persistence_failed"
    ):
        await engine.verify_task(task=task(), verification_id="verify-4")



class SyncEvidenceSource:
    def __init__(self, records):
        self.records = records

    def load_task_evidence(self, *, workspace_id, mission_id, task_id):
        return self.records


class SyncReviewer:
    def review(self, task, evidence):
        return VerificationAssessment(
            result="UNCERTAIN",
            reason="Synchronous reviewer completed an independent assessment.",
            method="sync_adapter_contract",
        )


class SyncRecordStore:
    def __init__(self):
        self.records = []

    def persist(self, record):
        self.records.append(record)


@pytest.mark.asyncio
async def test_native_engine_supports_synchronous_postgres_style_adapters():
    private_key = Ed25519PrivateKey.generate()
    store = SyncRecordStore()
    engine = NativeKdoVerificationEngine(
        verifier_id="kdo-native-verifier",
        private_signing_key=private_key,
        evidence_source=SyncEvidenceSource([evidence_record()]),
        reviewer=SyncReviewer(),
        record_store=store,
    )

    record = await engine.verify_task(task=task(), verification_id="verify-sync-1")

    authority = VerificationAuthority(
        trusted_verifiers={"kdo-native-verifier": private_key.public_key()}
    )
    assert store.records == [record]
    assert record.result == "UNCERTAIN"
    assert not authority.is_issued(record)  # UNCERTAIN must never authorize completion.
