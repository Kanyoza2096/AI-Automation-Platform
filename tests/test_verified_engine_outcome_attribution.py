import hashlib

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.director.evidence_verification import (
    VerificationAuthority,
    build_verification_record,
    sign_verification_record,
)
from services.verification.engine_outcome_attribution import (
    CANONICAL_ASSIGNMENT_SOURCE,
    CANONICAL_BINDING_SOURCE,
    CanonicalEngineBinding,
    DirectorCanonicalEngineBindingSource,
    EngineOutcomeAttribution,
    EngineOutcomeAttributionError,
    EngineOutcomeAttributionStoreUnavailable,
    PostgresEngineOutcomeAttributionStore,
    build_engine_outcome_attribution,
)

VERIFIER_ID = "kdo-native-verifier"
PRODUCER_ID = "content-drafter"
CAPABILITY = "content.draft"


def _authority():
    private_key = Ed25519PrivateKey.generate()
    authority = VerificationAuthority(
        trusted_verifiers={VERIFIER_ID: private_key.public_key()}
    )
    return private_key, authority


def _record(*, producer_id=PRODUCER_ID, result="PASS", independent=True, signed=True):
    record = build_verification_record(
        verification_id="verify-1",
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        verifier_id=VERIFIER_ID,
        producer_id=producer_id,
        method="independent_test",
        independent=independent,
        evidence_refs=("evidence-1",),
        checked_evidence_hashes=(
            "sha256:" + hashlib.sha256(b"evidence-1").hexdigest(),
        ),
        result=result,
        reason="Evidence satisfies the acceptance criteria.",
    )
    if not signed:
        return record
    private_key, _ = _authority()
    return sign_verification_record(record, private_key, signer_key_id=VERIFIER_ID)


def _binding(*, engine_id=PRODUCER_ID, capability=CAPABILITY, source=CANONICAL_BINDING_SOURCE):
    return CanonicalEngineBinding(
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        engine_id=engine_id,
        capability=capability,
        source=source,
    )


def _signed_record_matching_authority():
    private_key = Ed25519PrivateKey.generate()
    authority = VerificationAuthority(
        trusted_verifiers={VERIFIER_ID: private_key.public_key()}
    )
    record = build_verification_record(
        verification_id="verify-1",
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        verifier_id=VERIFIER_ID,
        producer_id=PRODUCER_ID,
        method="independent_test",
        independent=True,
        evidence_refs=("evidence-1",),
        checked_evidence_hashes=(
            "sha256:" + hashlib.sha256(b"evidence-1").hexdigest(),
        ),
        result="PASS",
        reason="Evidence satisfies the acceptance criteria.",
    )
    signed = sign_verification_record(record, private_key, signer_key_id=VERIFIER_ID)
    return signed, authority


def test_builds_advisory_attribution_for_signed_independent_pass():
    record, authority = _signed_record_matching_authority()

    attribution = build_engine_outcome_attribution(
        record, _binding(), authority=authority
    )

    assert attribution.engine_id == PRODUCER_ID
    assert attribution.capability == CAPABILITY
    assert attribution.result == "PASS"
    assert attribution.grants_execution_authority is False
    assert attribution.grants_publish_authority is False
    assert attribution.authority == "advisory_only"
    payload = attribution.to_dict()
    assert payload["grants_execution_authority"] is False
    assert payload["grants_publish_authority"] is False


def test_unconfigured_authority_fails_closed():
    record, _ = _signed_record_matching_authority()
    with pytest.raises(EngineOutcomeAttributionError, match="authority_unconfigured"):
        build_engine_outcome_attribution(
            record, _binding(), authority=VerificationAuthority()
        )


def test_unsigned_record_is_rejected():
    record, authority = _signed_record_matching_authority()
    unsigned = build_verification_record(
        verification_id=record.verification_id,
        workspace_id=record.workspace_id,
        mission_id=record.mission_id,
        task_id=record.task_id,
        verifier_id=VERIFIER_ID,
        producer_id=record.producer_id,
        method=record.method,
        independent=True,
        evidence_refs=record.evidence_refs,
        checked_evidence_hashes=record.checked_evidence_hashes,
        result="PASS",
        reason=record.reason,
    )
    with pytest.raises(EngineOutcomeAttributionError, match="signature_not_trusted"):
        build_engine_outcome_attribution(unsigned, _binding(), authority=authority)


def test_untrusted_signer_is_rejected():
    record, _ = _signed_record_matching_authority()
    other = VerificationAuthority(
        trusted_verifiers={"a-different-verifier": Ed25519PrivateKey.generate().public_key()}
    )
    with pytest.raises(EngineOutcomeAttributionError, match="signature_not_trusted"):
        build_engine_outcome_attribution(record, _binding(), authority=other)


def test_non_independent_record_is_rejected():
    private_key, authority = _authority()
    record = build_verification_record(
        verification_id="verify-1",
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        verifier_id=VERIFIER_ID,
        producer_id=PRODUCER_ID,
        method="self_attested",
        independent=False,
        evidence_refs=("evidence-1",),
        checked_evidence_hashes=(
            "sha256:" + hashlib.sha256(b"evidence-1").hexdigest(),
        ),
        result="PASS",
        reason="Operator self-attestation.",
    )
    signed = sign_verification_record(record, private_key, signer_key_id=VERIFIER_ID)
    with pytest.raises(
        EngineOutcomeAttributionError, match="verified_independent_pass_required"
    ):
        build_engine_outcome_attribution(signed, _binding(), authority=authority)


def test_non_pass_result_is_rejected():
    private_key, authority = _authority()
    record = build_verification_record(
        verification_id="verify-1",
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        verifier_id=VERIFIER_ID,
        producer_id=PRODUCER_ID,
        method="independent_test",
        independent=True,
        evidence_refs=("evidence-1",),
        checked_evidence_hashes=(
            "sha256:" + hashlib.sha256(b"evidence-1").hexdigest(),
        ),
        result="FAIL",
        reason="Evidence contradicts the acceptance criteria.",
    )
    signed = sign_verification_record(record, private_key, signer_key_id=VERIFIER_ID)
    with pytest.raises(
        EngineOutcomeAttributionError, match="verified_independent_pass_required"
    ):
        build_engine_outcome_attribution(signed, _binding(), authority=authority)


def test_producer_must_match_canonical_engine():
    record, authority = _signed_record_matching_authority()
    with pytest.raises(
        EngineOutcomeAttributionError, match="producer_does_not_match_canonical_binding"
    ):
        build_engine_outcome_attribution(
            record, _binding(engine_id="a-different-engine"), authority=authority
        )


def test_scope_mismatch_is_rejected():
    record, authority = _signed_record_matching_authority()
    foreign = CanonicalEngineBinding(
        workspace_id="ws-2",
        mission_id="mission-1",
        task_id="task-1",
        engine_id=PRODUCER_ID,
        capability=CAPABILITY,
    )
    with pytest.raises(EngineOutcomeAttributionError, match="scope_mismatch"):
        build_engine_outcome_attribution(record, foreign, authority=authority)


def test_non_canonical_binding_source_is_rejected():
    with pytest.raises(EngineOutcomeAttributionError, match="binding_source_not_canonical"):
        CanonicalEngineBinding(
            workspace_id="ws-1",
            mission_id="mission-1",
            task_id="task-1",
            engine_id=PRODUCER_ID,
            capability=CAPABILITY,
            source="director_worker_wave_agents",
        )


def test_capability_is_required_on_binding():
    with pytest.raises(EngineOutcomeAttributionError, match="binding_capability_required"):
        CanonicalEngineBinding(
            workspace_id="ws-1",
            mission_id="mission-1",
            task_id="task-1",
            engine_id=PRODUCER_ID,
            capability="",
        )


class _FakeReader:
    def __init__(self, task_row, mission_row):
        self._task_row = task_row
        self._mission_row = mission_row

    def read_task(self, *, workspace_id, mission_id, task_id):
        return self._task_row

    def read_mission(self, *, workspace_id, mission_id):
        return self._mission_row


def _mission_rows(task_results=None, task_assignments=None, task_status=None):
    mission_row = {
        "mission_id": "mission-1",
        "scope_type": "workspace",
        "workspace_id": "ws-1",
        "status": "running",
        "task_ids": ["task-1"],
        "state_snapshot": {
            "task_results": task_results or {},
            "task_assignments": task_assignments or {},
            "task_status": task_status or {"task-1": "completed"},
        },
    }
    task_row = {
        "id": "task-1",
        "workspace_id": "ws-1",
        "scope_type": "workspace",
        "status": "completed",
        "payload": {
            "id": "task-1",
            "mission_id": "mission-1",
            "workspace_id": "ws-1",
            "status": "completed",
        },
    }
    return task_row, mission_row


async def _load(task_results=None, task_assignments=None, task_status=None):
    task_row, mission_row = _mission_rows(task_results, task_assignments, task_status)
    source = DirectorCanonicalEngineBindingSource(reader=_FakeReader(task_row, mission_row))
    return await source.load_binding(
        workspace_id="ws-1", mission_id="mission-1", task_id="task-1"
    )


def test_binding_reads_engine_and_capability_from_task_results():
    binding = __import__("asyncio").run(
        _load(task_results={"task-1": {"engine_id": PRODUCER_ID, "capability": CAPABILITY}})
    )
    assert binding.engine_id == PRODUCER_ID
    assert binding.capability == CAPABILITY
    assert binding.source == CANONICAL_BINDING_SOURCE


def test_binding_falls_back_to_task_assignments():
    binding = __import__("asyncio").run(
        _load(
            task_assignments={
                "task-1": {"engine_id": PRODUCER_ID, "capability": CAPABILITY}
            }
        )
    )
    assert binding.engine_id == PRODUCER_ID
    assert binding.capability == CAPABILITY
    assert binding.source == CANONICAL_ASSIGNMENT_SOURCE


def test_binding_without_capability_fails_closed():
    with pytest.raises(EngineOutcomeAttributionError, match="canonical_task_capability_required"):
        __import__("asyncio").run(
            _load(task_results={"task-1": {"engine_id": PRODUCER_ID}})
        )


def test_binding_for_failed_task_is_not_attributable():
    with pytest.raises(
        EngineOutcomeAttributionError, match="canonical_task_outcome_not_attributable"
    ):
        __import__("asyncio").run(
            _load(
                task_results={"task-1": {"engine_id": PRODUCER_ID, "capability": CAPABILITY}},
                task_status={"task-1": "failed"},
            )
        )


def test_binding_cannot_be_derived_from_wave_membership():
    # Only canonical mission state may supply the binding. A row that only
    # carries wave-agent fields yields no binding and fails closed.
    with pytest.raises(EngineOutcomeAttributionError, match="canonical_task_binding_required"):
        __import__("asyncio").run(_load())


def test_store_requires_dedicated_dsn_without_privileged_fallback(monkeypatch):
    monkeypatch.delenv("KDO_VERIFICATION_DATABASE_URL", raising=False)
    with pytest.raises(EngineOutcomeAttributionStoreUnavailable, match="privileged fallback"):
        PostgresEngineOutcomeAttributionStore()


def test_store_refuses_non_advisory_object():
    class _NotAttribution:
        grants_execution_authority = False
        grants_publish_authority = False

    store = PostgresEngineOutcomeAttributionStore(connection_factory=lambda: None)
    with pytest.raises(EngineOutcomeAttributionError, match="attribution_required"):
        store.persist(_NotAttribution())


def test_attribution_rejects_non_pass_result():
    with pytest.raises(EngineOutcomeAttributionError, match="verified_pass"):
        EngineOutcomeAttribution(
            workspace_id="ws-1",
            mission_id="mission-1",
            task_id="task-1",
            verification_id="verify-1",
            engine_id=PRODUCER_ID,
            capability=CAPABILITY,
            producer_id=PRODUCER_ID,
            verifier_id=VERIFIER_ID,
            signer_key_id=VERIFIER_ID,
            result="FAIL",
            evidence_hash="a" * 64,
            verified_at="2026-01-01T00:00:00+00:00",
        )
