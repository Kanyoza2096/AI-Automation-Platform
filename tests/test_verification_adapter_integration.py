import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.director.evidence_verification import (
    EvidenceRecord,
    verify_verification_signature,
)
from services.kdo_system_testing_contracts import (
    GENESIS_HASH,
    canonical_json,
    evidence_record_hash,
    sha256_text,
)
from services.verification.canonical_task_source import DirectorCanonicalTaskSource
from services.verification.engine import (
    NativeKdoVerificationEngine,
    VerificationEngineError,
)
from services.verification.evidence_source import (
    EVIDENCE_REF_PREFIX,
    KdoTestingEvidenceSource,
)
from services.verification.reviewer import (
    EXPECTED_WHOLE_KDO_TEST_IDS,
    KdoIndependentReviewer,
)


WORKSPACE = "ws-1"
MISSION = "m-1"
TASK = "t-1"
PRODUCER = "engine-a"
VERIFIER = "kdo-native-verifier"


class FakeTaskReader:
    def __init__(self):
        self.task = {
            "id": TASK,
            "workspace_id": WORKSPACE,
            "scope_type": "workspace",
            "status": "completed",
            "payload": {
                "id": TASK,
                "mission_id": MISSION,
                "workspace_id": WORKSPACE,
                "scope_type": "workspace",
                "status": "completed",
                "description": "Publish the approved brief.",
            },
        }
        self.mission = {
            "mission_id": MISSION,
            "scope_type": "workspace",
            "workspace_id": WORKSPACE,
            "status": "running",
            "task_ids": [TASK],
            "state_snapshot": {
                "task_status": {TASK: "completed"},
                "task_results": {TASK: {"engine_id": PRODUCER, "status": "completed"}},
            },
        }

    async def read_task(self, *, workspace_id, mission_id, task_id):
        return self.task

    async def read_mission(self, *, workspace_id, mission_id):
        return self.mission


class FakeJournal:
    def __init__(self, refs):
        self.refs = refs

    async def read_task_evidence_events(self, *, workspace_id, mission_id, task_id, limit):
        return [
            {
                "workspace_id": workspace_id,
                "mission_id": mission_id,
                "task_id": task_id,
                "event_type": "engine.evidence.submitted",
                "sequence_number": 1,
                "evidence_refs": [{"ref": ref} for ref in self.refs],
            }
        ]


class FakeLedger:
    def __init__(self, rows):
        self.rows = rows

    async def read_evidence(self, *, workspace_id, evidence_id):
        return None

    async def read_workspace_chain(self, *, workspace_id, limit):
        return list(self.rows)


class MemoryStore:
    def __init__(self):
        self.records = []

    async def persist(self, record):
        self.records.append(record)


class Result:
    def __init__(self, data, *, ok=True):
        self.data = data
        self.ok = ok
        self.provider = "nvidia_nim"
        self.model = "poolside/laguna-xs-2.1"
        self.request_id = "req-integration"
        self.reason = "ok"


class Completer:
    def __init__(self, data):
        self.data = data

    async def __call__(self, prompt, **kwargs):
        return Result(self.data)


def build_chain(test_ids=None):
    rows = []
    previous = GENESIS_HASH
    selected_test_ids = tuple(sorted(EXPECTED_WHOLE_KDO_TEST_IDS)) if test_ids is None else tuple(test_ids)
    for sequence, test_id in enumerate(selected_test_ids, start=1):
        payload_json = canonical_json({
            "event_type": "test_result",
            "test_id": test_id,
            "status": "passed",
            "duration_ms": sequence,
            "sequence": sequence,
            "workspace_id": WORKSPACE,
            "mission_id": MISSION,
            "task_id": TASK,
        })
        payload_sha256 = sha256_text(payload_json)
        created_at = f"2026-12-16T10:{sequence:02d}:00+00:00"
        record_hash = evidence_record_hash(
            tenant_id="tenant-1",
            workspace_id=WORKSPACE,
            run_id="run-1",
            scope_seq=sequence,
            event_type="test_result",
            payload_sha256=payload_sha256,
            previous_hash=previous,
            created_at=created_at,
        )
        rows.append(
            {
                "evidence_id": f"ev-{sequence:032x}",
                "tenant_id": "tenant-1",
                "workspace_id": WORKSPACE,
                "run_id": "run-1",
                "scope_seq": sequence,
                "event_type": "test_result",
                "payload_json": payload_json,
                "payload_sha256": payload_sha256,
                "previous_hash": previous,
                "record_hash": record_hash,
                "created_at": created_at,
            }
        )
        previous = record_hash
    return rows


def evidence_records(rows):
    records = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        records.append(
            EvidenceRecord(
                evidence_id=row["evidence_id"],
                workspace_id=WORKSPACE,
                mission_id=MISSION,
                task_id=TASK,
                source="kdo_system_testing_evidence",
                source_type="kdo_testing_evidence_chain",
                content_hash="sha256:" + row["record_hash"],
                observed_at=row["created_at"],
                trust_class="verified_primary",
                provenance={
                    "verification_facts": {
                        "event_type": "test_result",
                        "test_id": payload["test_id"],
                        "status": payload["status"],
                        "duration_ms": payload["duration_ms"],
                    }
                },
            )
        )
    return tuple(records)


def pass_decision(records):
    return {
        "result": "PASS",
        "reason": "Every verified evidence record supports the objective.",
        "citations": [
            {"evidence_id": item.evidence_id, "content_hash": item.content_hash}
            for item in records
        ],
        "criteria": [
            {
                "criterion": "The objective is supported by verified evidence.",
                "met": True,
                "evidence_ids": [item.evidence_id for item in records],
            }
        ],
    }


def compose(rows, decision, store, signing_key):
    journal = FakeJournal(
        [EVIDENCE_REF_PREFIX + row["evidence_id"] for row in rows]
    )
    evidence_source = KdoTestingEvidenceSource(
        journal_reader=journal, ledger_reader=FakeLedger(rows)
    )
    reviewer = KdoIndependentReviewer(
        structured_completer=Completer(decision)
    )
    engine = NativeKdoVerificationEngine(
        verifier_id=VERIFIER,
        private_signing_key=signing_key,
        evidence_source=evidence_source,
        reviewer=reviewer,
        record_store=store,
    )
    return engine, DirectorCanonicalTaskSource(FakeTaskReader())


async def test_full_adapter_chain_signs_and_persists_a_verified_pass():
    rows = build_chain()
    records = evidence_records(rows)
    store = MemoryStore()
    signing_key = Ed25519PrivateKey.generate()
    engine, task_source = compose(rows, pass_decision(records), store, signing_key)

    task = await task_source.load_task(
        workspace_id=WORKSPACE, mission_id=MISSION, task_id=TASK
    )
    signed = await engine.verify_task(task=task, verification_id="verify-1")

    assert signed.result == "PASS"
    assert signed.independent is True
    assert signed.producer_id == PRODUCER
    assert signed.verifier_id == VERIFIER
    assert signed.evidence_refs == tuple(row["evidence_id"] for row in rows)
    assert "nvidia_nim" in signed.method
    assert "poolside/laguna-xs-2.1" in signed.method
    assert len(signed.method) <= 200
    assert store.records == [signed]
    assert verify_verification_signature(
        signed, {VERIFIER: signing_key.public_key()}
    )


async def test_incomplete_reviewer_citation_produces_uncertain_not_pass():
    rows = build_chain()
    records = evidence_records(rows)
    data = pass_decision(records)
    data["citations"] = data["citations"][:1]
    data["criteria"][0]["evidence_ids"] = [records[0].evidence_id]
    store = MemoryStore()
    engine, task_source = compose(
        rows, data, store, Ed25519PrivateKey.generate()
    )

    task = await task_source.load_task(
        workspace_id=WORKSPACE, mission_id=MISSION, task_id=TASK
    )
    signed = await engine.verify_task(task=task, verification_id="verify-2")

    assert signed.result == "UNCERTAIN"
    assert "deterministic_consistency_veto" in signed.reason


async def test_producer_supplied_or_foreign_refs_never_reach_the_reviewer():
    rows = build_chain()
    journal = FakeJournal(["hash:wp13-facebook-health-observation"])
    evidence_source = KdoTestingEvidenceSource(
        journal_reader=journal, ledger_reader=FakeLedger(rows)
    )
    reviewer = KdoIndependentReviewer(
        structured_completer=Completer(pass_decision(evidence_records(rows)))
    )
    engine = NativeKdoVerificationEngine(
        verifier_id=VERIFIER,
        private_signing_key=Ed25519PrivateKey.generate(),
        evidence_source=evidence_source,
        reviewer=reviewer,
        record_store=MemoryStore(),
    )
    task_source = DirectorCanonicalTaskSource(FakeTaskReader())
    task = await task_source.load_task(
        workspace_id=WORKSPACE, mission_id=MISSION, task_id=TASK
    )

    with pytest.raises(
        VerificationEngineError, match="verification_evidence_source_unavailable"
    ):
        await engine.verify_task(task=task, verification_id="verify-3")
