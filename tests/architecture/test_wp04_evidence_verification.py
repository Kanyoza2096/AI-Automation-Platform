"""WP-04 evidence and independent-verification contract tests."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.director.evidence_verification import (
    EvidenceContractError,
    VerificationAuthority,
    VerificationContractError,
    VerificationRecord,
    build_evidence_record,
    build_verification_record,
    enforce_knowledge_evidence_contract,
    evidence_hashes_for_refs,
    verification_allows_completion,
)
from services.director.orchestration import AdapterRegistry
from services.director.orchestration.runtime import (
    MissionOrchestrationRuntime,
    MissionTransitionRejected,
)
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore


def _evidence(**overrides):
    values = {
        "evidence_id": "evidence-1",
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "task_id": "task-1",
        "source": "crm",
        "source_type": "primary_record",
        "content": {"revenue": 42},
        "trust_class": "verified_primary",
        "provenance": {"provider": "crm"},
        "limitations": ("sample_only",),
    }
    values.update(overrides)
    return build_evidence_record(**values)


def _verification(**overrides):
    refs = ("source:researcher", "source:reviewer")
    values = {
        "verification_id": "verification-1",
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "task_id": "task-1",
        "verifier_id": "reviewer",
        "producer_id": "researcher",
        "method": "independent_review",
        "independent": True,
        "evidence_refs": refs,
        "checked_evidence_hashes": evidence_hashes_for_refs(refs),
        "result": "PASS",
        "reason": "reviewed_primary_records",
    }
    values.update(overrides)
    return build_verification_record(**values)


def test_evidence_record_is_deterministic_and_provenanced():
    first = _evidence()
    second = _evidence()

    assert first.content_hash == second.content_hash
    assert first.content_hash.startswith("sha256:")
    assert first.to_dict()["limitations"] == ["sample_only"]
    assert first.to_dict()["trust_class"] == "verified_primary"


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"trust_class": "trust_me"}, "evidence_trust_class_invalid"),
        ({"source": " "}, "evidence_source_required"),
    ],
)
def test_evidence_record_rejects_invalid_contract(overrides, reason):
    with pytest.raises(EvidenceContractError, match=reason):
        _evidence(**overrides)


def test_evidence_record_rejects_non_sha256_content_hash():
    valid = _evidence()
    from services.director.evidence_verification import EvidenceRecord

    with pytest.raises(EvidenceContractError, match="evidence_content_hash_must_be_sha256"):
        EvidenceRecord(
            evidence_id=valid.evidence_id,
            workspace_id=valid.workspace_id,
            mission_id=valid.mission_id,
            task_id=valid.task_id,
            source=valid.source,
            source_type=valid.source_type,
            content_hash="md5:abc",
            observed_at=valid.observed_at,
            trust_class=valid.trust_class,
        )


def test_verification_requires_checked_evidence_for_pass_and_fail():
    with pytest.raises(VerificationContractError, match="verification_requires_checked_evidence"):
        _verification(evidence_refs=(), checked_evidence_hashes=())


def test_uncertain_and_insufficient_results_are_typed_and_do_not_complete():
    uncertain = _verification(
        result="UNCERTAIN", evidence_refs=(), checked_evidence_hashes=()
    )
    insufficient = _verification(
        result="INSUFFICIENT_EVIDENCE", evidence_refs=(), checked_evidence_hashes=()
    )

    assert uncertain.result == "UNCERTAIN"
    assert insufficient.result == "INSUFFICIENT_EVIDENCE"
    assert verification_allows_completion(uncertain) is False
    assert verification_allows_completion(insufficient) is False


def test_independent_verifier_cannot_be_the_producer():
    with pytest.raises(VerificationContractError, match="independent_verifier_matches_producer"):
        _verification(verifier_id="researcher")


def test_verification_from_mapping_rejects_missing_fields():
    with pytest.raises(VerificationContractError, match="verification_field_missing:method"):
        VerificationRecord.from_mapping(
            {
                "verification_id": "v",
                "workspace_id": "ws",
                "mission_id": "m",
                "task_id": "t",
                "verifier_id": "r",
                "independent": True,
                "evidence_refs": ["e"],
                "result": "PASS",
                "reason": "r",
                "verified_at": "now",
            }
        )


def test_knowledge_claim_without_verification_is_downgraded():
    metadata = enforce_knowledge_evidence_contract({"source": "crm"})

    assert metadata["verification_status"] == "unverified"
    assert "verified" not in metadata


def test_knowledge_verified_claim_requires_independent_pass():
    with pytest.raises(
        VerificationContractError,
        match="knowledge_verified_claim_requires_verification_record",
    ):
        enforce_knowledge_evidence_contract({"verified": True})

    with pytest.raises(
        VerificationContractError,
        match="knowledge_verified_claim_requires_independent_verifier",
    ):
        enforce_knowledge_evidence_contract(
            {"verified": True, "verification": _verification(independent=False).to_dict()}
        )

    accepted = enforce_knowledge_evidence_contract(
        {"verified": True, "verification": _verification().to_dict()}
    )
    assert accepted["verification_status"] == "verified"
    assert accepted["verification"]["result"] == "PASS"


def test_knowledge_verified_claim_rejects_non_pass_result():
    with pytest.raises(
        VerificationContractError,
        match="knowledge_verified_claim_requires_pass_result",
    ):
        enforce_knowledge_evidence_contract(
            {
                "verified": True,
                "verification": _verification(result="UNCERTAIN").to_dict(),
            }
        )


def _runtime(store):
    registry = AdapterRegistry()
    registry.register(
        FakeNativeAdapter("content_intelligence", "Verified advisory summary.")
    )
    return MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
    )


async def _run_to_completed(store, runtime):
    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="agent-1",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="researcher",
        idempotency_key="spawn-1",
        correlation_id="corr-1",
    )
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
    await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Execute the task.",
        inputs={},
        operator_id="operator-1",
        idempotency_prefix="execute-1",
        correlation_id="corr-1",
    )


@pytest.mark.asyncio
async def test_uncertain_verification_cannot_complete_task():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _run_to_completed(store, runtime)
    evidence_refs = tuple(
        store.row["state_snapshot"]["task_results"][store.task_id]["evidence_refs"]
    )
    record = _verification(
        result="UNCERTAIN",
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
    )

    with pytest.raises(MissionTransitionRejected, match="verification_result_blocks_completion"):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="uncertain-1",
            actor_id="operator-1",
            idempotency_key="verify-uncertain-1",
            correlation_id="corr-1",
            verification=record,
        )

    assert not any(event["event_type"] == "task.verified" for event in store.events)
    assert store.task["status"] == "completed"


@pytest.mark.asyncio
async def test_missing_evidence_cannot_verify_task():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _run_to_completed(store, runtime)
    store.row["state_snapshot"]["evidence_refs"] = []
    store.row["state_snapshot"]["task_results"][store.task_id]["evidence_refs"] = []

    with pytest.raises(MissionTransitionRejected, match="verification_evidence_insufficient"):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="no-evidence-1",
            actor_id="operator-1",
            idempotency_key="verify-no-evidence-1",
            correlation_id="corr-1",
        )

    assert not any(event["event_type"] == "task.verified" for event in store.events)


@pytest.mark.asyncio
async def test_independent_pass_verification_is_persisted():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _run_to_completed(store, runtime)
    evidence_refs = tuple(
        store.row["state_snapshot"]["task_results"][store.task_id]["evidence_refs"]
    )
    record = _verification(
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
    )
    runtime.verification_authority.issue(record)

    snapshot = await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="independent-1",
        actor_id="reviewer",
        idempotency_key="verify-independent-1",
        correlation_id="corr-1",
        verification=record,
    )

    assert snapshot.status == "running"
    event = next(event for event in store.events if event["event_type"] == "task.verified")
    assert event["payload"]["verification_result"] == "PASS"
    assert event["payload"]["verification_independent"] is True
    assert event["payload"]["verification_record"]["method"] == "independent_review"
    assert store.task["status"] == "verified"


def test_operator_attestation_cannot_allow_completion():
    record = _verification(independent=False)

    assert verification_allows_completion(record) is False


def test_verification_without_producer_cannot_prove_independence():
    record = _verification(producer_id="")

    assert verification_allows_completion(record) is False


def test_verification_authority_rejects_forged_record():
    authority = VerificationAuthority()
    forged = _verification()

    assert authority.completion_allowed(forged) is False
    with pytest.raises(
        VerificationContractError, match="verification_authority_requires_independent_pass"
    ):
        authority.issue(_verification(independent=False))


@pytest.mark.asyncio
async def test_operator_fallback_cannot_complete_task():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _run_to_completed(store, runtime)

    with pytest.raises(
        MissionTransitionRejected,
        match="verification_requires_independent_verifier",
    ):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="operator-fallback-1",
            actor_id="operator-1",
            idempotency_key="verify-operator-fallback-1",
            correlation_id="corr-1",
        )

    assert not any(event["event_type"] == "task.verified" for event in store.events)


@pytest.mark.asyncio
async def test_non_independent_pass_record_blocks_completion():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _run_to_completed(store, runtime)
    evidence_refs = tuple(
        store.row["state_snapshot"]["task_results"][store.task_id]["evidence_refs"]
    )
    record = _verification(
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        independent=False,
    )

    with pytest.raises(
        MissionTransitionRejected, match="verification_result_blocks_completion"
    ):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="non-independent-1",
            actor_id="operator-1",
            idempotency_key="verify-non-independent-1",
            correlation_id="corr-1",
            verification=record,
        )

    assert store.task["status"] == "completed"


@pytest.mark.asyncio
async def test_runtime_with_authority_rejects_unissued_record():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    runtime.verification_authority = VerificationAuthority()
    await _run_to_completed(store, runtime)
    evidence_refs = tuple(
        store.row["state_snapshot"]["task_results"][store.task_id]["evidence_refs"]
    )
    record = _verification(
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
    )

    with pytest.raises(
        MissionTransitionRejected, match="verification_not_independently_issued"
    ):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="unissued-1",
            actor_id="operator-1",
            idempotency_key="verify-unissued-1",
            correlation_id="corr-1",
            verification=record,
        )


def test_tampered_verification_record_is_not_issued():
    authority = VerificationAuthority()
    record = build_verification_record(
        verification_id="verification:1",
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        verifier_id="verifier-1",
        producer_id="producer-1",
        method="independent_review",
        independent=True,
        evidence_refs=("evidence:1",),
        checked_evidence_hashes=evidence_hashes_for_refs(("evidence:1",)),
        result="PASS",
        reason="reviewed",
    )
    authority.issue(record)
    tampered = type(record)(**{**record.__dict__, "result": "FAIL"})

    assert authority.is_issued(tampered) is False
    assert authority.completion_allowed(tampered) is False
