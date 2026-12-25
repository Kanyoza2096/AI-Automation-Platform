"""WP-04 evidence and independent-verification contract tests."""
from __future__ import annotations

import base64
from datetime import datetime, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.director.evidence_verification import (
    EvidenceContractError,
    EvidenceRegistry,
    VerificationAuthority,
    VerificationContractError,
    VerificationRecord,
    build_evidence_record,
    build_verification_record,
    evidence_hashes_for_refs,
    enforce_knowledge_evidence_contract,
    sign_verification_record,
    verification_allows_completion,
)
from services.director.orchestration import AdapterRegistry
from services.director.orchestration.runtime import (
    MissionOrchestrationRuntime,
    MissionTransitionRejected,
)
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore
from tests.verification_support import (
    issue_with_authority_key,
    register_evidence,
    trusted_authority,
)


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

    authority, _, _ = trusted_authority("reviewer")
    record = issue_with_authority_key(authority, _verification())
    accepted = enforce_knowledge_evidence_contract(
        {"verified": True, "verification": record.to_dict()},
        verification_authority=authority,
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


def _runtime(store, *, evidence_registry=None):
    registry = AdapterRegistry()
    registry.register(
        FakeNativeAdapter("content_intelligence", "Verified advisory summary.")
    )
    authority, _, _ = trusted_authority("reviewer")
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        verification_authority=authority,
        evidence_registry=evidence_registry,
    )
    return runtime


def _issue(runtime, record):
    return issue_with_authority_key(runtime.verification_authority, record)


def _attach_task_registry(runtime, store, refs):
    registry = EvidenceRegistry(
        verification_authority=runtime.verification_authority
    )
    register_evidence(
        registry,
        refs,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
    )
    runtime.evidence_registry = registry
    return registry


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
        producer_id="content_intelligence",
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
    )
    registry = _attach_task_registry(runtime, store, evidence_refs)
    record = _issue(runtime, record)
    registry.add_verification(record)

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
    authority, _, _ = trusted_authority("verifier-1")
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
    record = issue_with_authority_key(authority, record)
    tampered = type(record)(**{**record.__dict__, "result": "FAIL"})

    assert authority.is_issued(tampered) is False
    assert authority.completion_allowed(tampered) is False


def _keypair():
    private_key = Ed25519PrivateKey.generate()
    public_raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return private_key, base64.urlsafe_b64encode(public_raw).rstrip(b"=").decode("ascii")


def _signed_verification(private_key, *, verifier_id="trusted-reviewer", **overrides):
    record = _verification(verifier_id=verifier_id, **overrides)
    return sign_verification_record(record, private_key)


def test_trusted_signed_verification_is_accepted_across_authority_instances():
    private_key, public_key = _keypair()
    record = _signed_verification(private_key)

    first = VerificationAuthority(trusted_verifiers={"trusted-reviewer": public_key})
    restarted = VerificationAuthority(trusted_verifiers={"trusted-reviewer": public_key})

    assert first.has_trusted_verifiers is True
    assert first.is_durable is True
    assert first.completion_allowed(record) is True
    assert restarted.completion_allowed(record) is True


def test_configured_authority_rejects_unsigned_and_wrongly_signed_pass():
    private_key, public_key = _keypair()
    authority = VerificationAuthority(trusted_verifiers={"trusted-reviewer": public_key})
    unsigned = _verification(verifier_id="trusted-reviewer")
    attacker_key, _ = _keypair()
    forged = sign_verification_record(unsigned, attacker_key)

    assert authority.completion_allowed(unsigned) is False
    assert authority.completion_allowed(forged) is False
    with pytest.raises(
        VerificationContractError, match="verification_signature_invalid"
    ):
        authority.issue_signed(unsigned)


def test_unknown_or_untrusted_verifier_is_rejected():
    private_key, public_key = _keypair()
    authority = VerificationAuthority(trusted_verifiers={"trusted-reviewer": public_key})

    unknown = _signed_verification(private_key, verifier_id="unknown-reviewer")
    assert authority.completion_allowed(unknown) is False

    # The attacker signature is over the payload but the configured key does not
    # match the signer, so the trusted authority must reject it.
    attacker_key, _ = _keypair()
    impersonating = sign_verification_record(
        _verification(verifier_id="trusted-reviewer"), attacker_key
    )
    assert authority.completion_allowed(impersonating) is False


def test_signed_record_tampering_invalidates_trust():
    private_key, public_key = _keypair()
    signed = _signed_verification(private_key)
    authority = VerificationAuthority(trusted_verifiers={"trusted-reviewer": public_key})
    assert authority.completion_allowed(signed) is True

    tampered = type(signed)(**{**signed.__dict__, "result": "FAIL"})
    assert authority.completion_allowed(tampered) is False


def test_authority_unconfigured_fails_closed_for_signed_records():
    private_key, _ = _keypair()
    record = _signed_verification(private_key)
    authority = VerificationAuthority()

    assert authority.has_trusted_verifiers is False
    assert authority.completion_allowed(record) is False
    with pytest.raises(Exception, match="verification_authority_unconfigured"):
        authority.issue_signed(record)


def test_issue_requires_a_configured_trusted_signature():
    _, public_key = _keypair()
    authority = VerificationAuthority(
        trusted_verifiers={"trusted-reviewer": public_key}
    )
    unsigned = _verification(verifier_id="trusted-reviewer")

    with pytest.raises(
        VerificationContractError, match="verification_signature_invalid"
    ):
        authority.issue(unsigned)
    assert authority.completion_allowed(unsigned) is False


def test_issue_rejects_unknown_signer_key():
    private_key, public_key = _keypair()
    authority = VerificationAuthority(
        trusted_verifiers={"trusted-reviewer": public_key}
    )
    unknown = _signed_verification(private_key, verifier_id="unknown-reviewer")

    with pytest.raises(
        VerificationContractError, match="verification_signer_key_unknown"
    ):
        authority.issue(unknown)


def test_signed_payload_tampering_with_updated_hashes_is_rejected():
    private_key, public_key = _keypair()
    authority = VerificationAuthority(
        trusted_verifiers={"trusted-reviewer": public_key}
    )
    signed = _signed_verification(private_key)
    other_refs = ("source:tampered",)
    tampered = type(signed)(
        **{
            **signed.__dict__,
            "evidence_refs": other_refs,
            "checked_evidence_hashes": evidence_hashes_for_refs(other_refs),
        }
    )

    with pytest.raises(
        VerificationContractError, match="verification_signature_invalid"
    ):
        authority.issue(tampered)
    assert authority.completion_allowed(tampered) is False


def test_verification_id_binds_to_the_exact_signed_record():
    private_key, public_key = _keypair()
    authority = VerificationAuthority(
        trusted_verifiers={"trusted-reviewer": public_key}
    )
    first = _signed_verification(
        private_key,
        verification_id="replayed-verification",
        reason="first signed review",
    )
    second = _signed_verification(
        private_key,
        verification_id="replayed-verification",
        reason="conflicting signed review",
    )

    authority.issue(first)
    assert authority.is_issued(first) is True
    with pytest.raises(
        VerificationContractError, match="verification_authority_conflict"
    ):
        authority.issue(second)
    assert authority.is_issued(second) is False


def test_evidence_registry_rejects_conflicting_verification_id():
    private_key, public_key = _keypair()
    authority = VerificationAuthority(
        trusted_verifiers={"trusted-reviewer": public_key}
    )
    registry = EvidenceRegistry(verification_authority=authority)
    refs = ("source:researcher",)
    register_evidence(
        registry,
        refs,
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
    )
    first = _signed_verification(
        private_key,
        verification_id="registry-replay",
        evidence_refs=refs,
        checked_evidence_hashes=evidence_hashes_for_refs(refs),
        reason="first signed review",
    )
    second = _signed_verification(
        private_key,
        verification_id="registry-replay",
        evidence_refs=refs,
        checked_evidence_hashes=evidence_hashes_for_refs(refs),
        reason="conflicting signed review",
    )
    registry.add_verification(first)

    with pytest.raises(
        VerificationContractError,
        match="evidence_registry_verification_id_conflict",
    ):
        registry.add_verification(second)


@pytest.mark.asyncio
async def test_runtime_fails_closed_when_evidence_registry_is_absent():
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
        producer_id="content_intelligence",
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
    )
    record = _issue(runtime, record)

    with pytest.raises(
        MissionTransitionRejected,
        match="verification_evidence_source_unavailable",
    ):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="no-source-1",
            actor_id="operator-1",
            idempotency_key="verify-no-source-1",
            correlation_id="corr-1",
            verification=record,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope_field,scope_value,reason",
    [
        ("workspace_id", "ws-other", "verification_record_identity_mismatch"),
        ("mission_id", "mission-other", "verification_record_identity_mismatch"),
        ("task_id", "task-other", "verification_record_identity_mismatch"),
    ],
)
async def test_runtime_rejects_wrong_signed_verification_scope(
    scope_field, scope_value, reason
):
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _run_to_completed(store, runtime)
    evidence_refs = tuple(
        store.row["state_snapshot"]["task_results"][store.task_id]["evidence_refs"]
    )
    scope = {
        "workspace_id": store.workspace_id,
        "mission_id": store.mission_id,
        "task_id": store.task_id,
    }
    scope[scope_field] = scope_value
    record = _verification(
        producer_id="content_intelligence",
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        **scope,
    )
    record = _issue(runtime, record)

    with pytest.raises(MissionTransitionRejected, match=reason):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="wrong-scope-1",
            actor_id="operator-1",
            idempotency_key="verify-wrong-scope-1",
            correlation_id="corr-1",
            verification=record,
        )


@pytest.mark.asyncio
async def test_runtime_rejects_producer_self_verification_and_mismatched_producer():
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
        producer_id="content_intelligence",
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
    )
    record = _issue(runtime, record)

    with pytest.raises(
        MissionTransitionRejected,
        match="verification_producer_cannot_verify_own_output",
    ):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="self-verify-1",
            actor_id="content_intelligence",
            idempotency_key="verify-self-1",
            correlation_id="corr-1",
            verification=record,
        )

    wrong_producer = _verification(
        verification_id="verification-wrong-producer",
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        producer_id="someone-else",
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
    )
    wrong_producer = _issue(runtime, wrong_producer)
    with pytest.raises(
        MissionTransitionRejected, match="verification_producer_mismatch"
    ):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="wrong-producer-1",
            actor_id="operator-1",
            idempotency_key="verify-wrong-producer-1",
            correlation_id="corr-1",
            verification=wrong_producer,
        )


@pytest.mark.asyncio
async def test_runtime_rejects_untrusted_signed_verifier():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _run_to_completed(store, runtime)
    evidence_refs = tuple(
        store.row["state_snapshot"]["task_results"][store.task_id]["evidence_refs"]
    )
    attacker_key, _ = _keypair()
    record = _signed_verification(
        attacker_key,
        verifier_id="untrusted-reviewer",
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        producer_id="content_intelligence",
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
            verification_ref="untrusted-1",
            actor_id="operator-1",
            idempotency_key="verify-untrusted-1",
            correlation_id="corr-1",
            verification=record,
        )


def test_evidence_registry_scopes_refs_and_checks_hashes():
    authority, _, _ = trusted_authority("reviewer")
    registry = EvidenceRegistry(verification_authority=authority)
    evidence = _evidence()
    registry.add_evidence(evidence)
    registry.add_evidence(
        _evidence(evidence_id="evidence-other-task", task_id="task-2")
    )
    registry.add_evidence(
        _evidence(evidence_id="evidence-other-mission", mission_id="mission-2")
    )
    registry.add_evidence(
        _evidence(evidence_id="evidence-other-workspace", workspace_id="ws-2")
    )
    verification = _verification(
        evidence_refs=("evidence-1",),
        checked_evidence_hashes=evidence_hashes_for_refs(("evidence-1",)),
    )
    verification = issue_with_authority_key(authority, verification)
    registry.add_verification(verification)

    accepted = registry.validate_refs(
        ("evidence-1",),
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        checked_evidence_hashes=evidence_hashes_for_refs(("evidence-1",)),
    )
    assert accepted.refs == ("evidence-1",)

    with pytest.raises(EvidenceContractError, match="evidence_ref_workspace_mismatch"):
        registry.validate_refs(("evidence-other-workspace",), workspace_id="ws-1")
    with pytest.raises(EvidenceContractError, match="evidence_ref_mission_mismatch"):
        registry.validate_refs(
            ("evidence-other-mission",),
            workspace_id="ws-1",
            mission_id="mission-1",
        )
    with pytest.raises(EvidenceContractError, match="evidence_ref_task_mismatch"):
        registry.validate_refs(
            ("evidence-other-task",),
            workspace_id="ws-1",
            mission_id="mission-1",
            task_id="task-1",
        )
    with pytest.raises(EvidenceContractError, match="evidence_ref_hash_not_checked"):
        registry.validate_refs(
            ("evidence-1",),
            workspace_id="ws-1",
            mission_id="mission-1",
            task_id="task-1",
            checked_evidence_hashes=("sha256:" + "0" * 64,),
        )


@pytest.mark.asyncio
async def test_runtime_accepts_trusted_signed_independent_pass():
    private_key, public_key = _keypair()
    store = MemoryMissionStore()
    runtime = _runtime(store)
    runtime.verification_authority = VerificationAuthority(
        trusted_verifiers={"trusted-reviewer": public_key}
    )
    await _run_to_completed(store, runtime)
    evidence_refs = tuple(
        store.row["state_snapshot"]["task_results"][store.task_id]["evidence_refs"]
    )
    record = sign_verification_record(
        _verification(
            verifier_id="trusted-reviewer",
            producer_id="content_intelligence",
            workspace_id=store.workspace_id,
            mission_id=store.mission_id,
            task_id=store.task_id,
            evidence_refs=evidence_refs,
            checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        ),
        private_key,
    )
    registry = _attach_task_registry(runtime, store, evidence_refs)
    runtime.verification_authority.issue_signed(record)
    registry.add_verification(record)

    snapshot = await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="trusted-signed-1",
        actor_id="operator-1",
        idempotency_key="verify-trusted-signed-1",
        correlation_id="corr-1",
        verification=record,
    )

    assert snapshot.status == "running"
    assert store.task["status"] == "verified"
    persisted = store.row["state_snapshot"]["task_results"][store.task_id]
    assert persisted["verification_provenance"] == "independent_verifier"
    assert persisted["verification_verifier_id"] == "trusted-reviewer"
    assert persisted["verification_independent"] is True


@pytest.mark.asyncio
async def test_runtime_rejects_unsigned_record_even_with_trusted_keys_configured():
    _, public_key = _keypair()
    store = MemoryMissionStore()
    runtime = _runtime(store)
    runtime.verification_authority = VerificationAuthority(
        trusted_verifiers={"trusted-reviewer": public_key}
    )
    await _run_to_completed(store, runtime)
    evidence_refs = tuple(
        store.row["state_snapshot"]["task_results"][store.task_id]["evidence_refs"]
    )
    unsigned = _verification(
        verifier_id="trusted-reviewer",
        producer_id="content_intelligence",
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
            verification_ref="unsigned-1",
            actor_id="operator-1",
            idempotency_key="verify-unsigned-1",
            correlation_id="corr-1",
            verification=unsigned,
        )

    assert store.task["status"] == "completed"


@pytest.mark.asyncio
async def test_runtime_accepts_trusted_signed_pass_with_registered_evidence():
    private_key, public_key = _keypair()
    store = MemoryMissionStore()
    runtime = _runtime(store)
    authority = VerificationAuthority(
        trusted_verifiers={"trusted-reviewer": public_key}
    )
    registry = EvidenceRegistry(verification_authority=authority)
    runtime.verification_authority = authority
    runtime.evidence_registry = registry
    await _run_to_completed(store, runtime)
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    evidence_refs = tuple(task_result["evidence_refs"])
    for ref in evidence_refs:
        registry.add_evidence(
            build_evidence_record(
                evidence_id=ref,
                workspace_id=store.workspace_id,
                mission_id=store.mission_id,
                task_id=store.task_id,
                source="mission_runtime",
                source_type="engine_contribution",
                content={"ref": ref},
                trust_class="verified_primary",
            )
        )
    record = sign_verification_record(
        _verification(
            verifier_id="trusted-reviewer",
            producer_id="content_intelligence",
            workspace_id=store.workspace_id,
            mission_id=store.mission_id,
            task_id=store.task_id,
            evidence_refs=evidence_refs,
            checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        ),
        private_key,
    )
    authority.issue_signed(record)
    registry.add_verification(record)

    snapshot = await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="trusted-registered-1",
        actor_id="operator-1",
        idempotency_key="verify-trusted-registered-1",
        correlation_id="corr-1",
        verification=record,
    )

    assert snapshot.status == "running"
    assert store.task["status"] == "verified"
    persisted = store.row["state_snapshot"]["task_results"][store.task_id]
    assert persisted["verification_verifier_id"] == "trusted-reviewer"
    assert persisted["verification_record"]["evidence_refs"] == list(evidence_refs)


def test_pass_record_requires_a_checked_hash_for_every_evidence_ref():
    with pytest.raises(
        VerificationContractError,
        match="verification_checked_evidence_hashes_missing",
    ):
        _verification(checked_evidence_hashes=())


@pytest.mark.asyncio
async def test_runtime_rejects_verification_refs_outside_task_evidence():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _run_to_completed(store, runtime)
    foreign_refs = ("source:not-in-task",)
    record = _verification(
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        producer_id="content_intelligence",
        evidence_refs=foreign_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(foreign_refs),
    )
    record = _issue(runtime, record)

    with pytest.raises(
        MissionTransitionRejected,
        match="verification_evidence_ref_not_task_scoped",
    ):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="foreign-evidence-1",
            actor_id="operator-1",
            idempotency_key="verify-foreign-evidence-1",
            correlation_id="corr-1",
            verification=record,
        )

    assert store.task["status"] == "completed"


@pytest.mark.asyncio
async def test_runtime_fails_closed_when_verification_authority_is_missing():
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
        producer_id="content_intelligence",
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
    )
    runtime.verification_authority = None

    with pytest.raises(
        MissionTransitionRejected,
        match="verification_authority_unavailable",
    ):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="missing-authority-1",
            actor_id="operator-1",
            idempotency_key="verify-missing-authority-1",
            correlation_id="corr-1",
            verification=record,
        )


@pytest.mark.asyncio
async def test_runtime_requests_native_verifier_and_commits_its_signed_record():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _run_to_completed(store, runtime)
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    evidence_refs = tuple(task_result["evidence_refs"])
    _attach_task_registry(runtime, store, evidence_refs)

    class NativeVerifier:
        def __init__(self):
            self.calls = []

        async def request_verification(
            self, *, workspace_id, mission_id, task_id, verification_id
        ):
            self.calls.append((workspace_id, mission_id, task_id, verification_id))
            record = _verification(
                verification_id=verification_id,
                verifier_id="reviewer",
                producer_id="content_intelligence",
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
                evidence_refs=evidence_refs,
                checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
            )
            return _issue(runtime, record)

    native = NativeVerifier()
    runtime.native_verification_client = native

    class EvidenceSource:
        async def load_task_evidence(self, *, workspace_id, mission_id, task_id):
            assert workspace_id == store.workspace_id
            assert mission_id == store.mission_id
            assert task_id == store.task_id
            return tuple(
                runtime.evidence_registry.get_evidence(ref)
                for ref in evidence_refs
            )

    runtime.evidence_source = EvidenceSource()

    snapshot = await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="native-verification",
        actor_id="operator-1",
        idempotency_key="native-verification-command-1",
        correlation_id="corr-native-verification",
    )

    assert len(native.calls) == 1
    assert native.calls[0][:3] == (
        store.workspace_id, store.mission_id, store.task_id
    )
    assert native.calls[0][3].startswith("kdo-verification-")
    assert store.task["status"] == "verified"
    persisted = store.row["state_snapshot"]["task_results"][store.task_id]
    assert persisted["verification_provenance"] == "independent_verifier"
    assert persisted["verification_verifier_id"] == "reviewer"
    assert persisted["verification_producer_id"] == "content_intelligence"
    assert persisted["verification_record"]["verification_id"] == native.calls[0][3]


@pytest.mark.asyncio
async def test_runtime_leaves_task_unverified_when_native_verifier_is_unavailable():
    store = MemoryMissionStore()
    runtime = _runtime(store)
    await _run_to_completed(store, runtime)
    runtime.native_verification_client = None

    with pytest.raises(
        MissionTransitionRejected,
        match="verification_requires_independent_verifier",
    ):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="native-verifier-unavailable",
            actor_id="operator-1",
            idempotency_key="native-verifier-unavailable-1",
            correlation_id="corr-native-verifier-unavailable",
        )

    assert store.task["status"] == "completed"
    assert not any(event["event_type"] == "task.verified" for event in store.events)
