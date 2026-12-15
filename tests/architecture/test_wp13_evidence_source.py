from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.director.evidence_verification import (
    EvidenceContractError,
    EvidenceRegistry,
    VerificationAuthority,
    build_verification_record,
    evidence_hashes_for_refs,
)
from services.director.supervision.contracts import ScopeType, SupervisorScope
from services.director.supervision.observation_adapters import (
    NormalizedObservation,
    ObservationBatch,
    ObservationBatchStatus,
    ObservationCompleteness,
    ObservationProvenance,
)
from services.director.wp13_evidence_source import FacebookMissionTaskEvidenceSource
from tests.verification_support import issue_with_authority_key, trusted_authority


class FakeRuntime:
    class Store:
        async def get_workspace_task(self, *, task_id, workspace_id, mission_id):
            if (workspace_id, mission_id, task_id) in {
                ("ws-a", "mission-a", "task-a"),
                ("ws-a", "mission-a", "task-other"),
            }:
                return {"task_id": task_id, "workspace_id": workspace_id, "mission_id": mission_id}
            return None

    store = Store()

    async def load_snapshot(self, *, mission_id, workspace_id):
        return SimpleNamespace(
            state_snapshot={
                "evidence_refs": [
                    {"task_id": "task-a", "ref": "evidence:fb"},
                    {"task_id": "task-other", "ref": "evidence:other"},
                ],
                "task_results": {
                    "task-a": {"evidence_refs": ["evidence:fb"]},
                },
            }
        )


class FakeAdapter:
    def __init__(self, *_args, **_kwargs):
        pass

    async def read(self, scope, *, offset=0):
        assert scope == SupervisorScope(ScopeType.WORKSPACE, "ws-a")
        if offset:
            return ObservationBatch(
                status=ObservationBatchStatus.EMPTY,
                observations=(),
                source_version="empty",
                read_at=datetime.now(timezone.utc),
                completeness=ObservationCompleteness.COMPLETE,
            )
        observation = NormalizedObservation(
            observation_id="obs:1",
            scope=scope,
            source_scope=scope,
            source_type="tenant_facebook_health",
            source_id="event:1",
            source_version="connector:1.0.0:sequence:1:hash:" + "a" * 64,
            observed_at=datetime.now(timezone.utc),
            read_at=datetime.now(timezone.utc),
            status="available",
            source_status="healthy",
            producer_id="kdo-tenant-health-facebook",
            contract_name="tenant_facebook_health_signed_receipt/v1",
            provenance=ObservationProvenance.VERIFIED,
            evidence_refs=("evidence:fb", "obs:1", "event:1"),
        )
        return ObservationBatch(
            status=ObservationBatchStatus.AVAILABLE,
            observations=(observation,),
            source_version="facebook-events-offset:0:count:1",
            read_at=datetime.now(timezone.utc),
            completeness=ObservationCompleteness.COMPLETE,
        )


@pytest.mark.asyncio
async def test_wp13_hydrates_only_signed_task_scoped_facebook_evidence(monkeypatch):
    import services.director.wp13_evidence_source as source_module

    monkeypatch.setattr(source_module, "TenantFacebookHealthObservationAdapter", FakeAdapter)
    authority, private_key, _ = trusted_authority("independent-verifier")
    registry = EvidenceRegistry(verification_authority=authority)
    verification = build_verification_record(
        verification_id="verification:fb",
        workspace_id="ws-a",
        mission_id="mission-a",
        task_id="task-a",
        verifier_id="independent-verifier",
        producer_id="kdo-tenant-health-facebook",
        method="independent_review",
        independent=True,
        evidence_refs=("evidence:fb",),
        checked_evidence_hashes=(
            *evidence_hashes_for_refs(("evidence:fb",)),
            "sha256:" + "a" * 64,
        ),
        result="PASS",
        reason="signed receipt and evidence hash independently checked",
    )
    verification = issue_with_authority_key(authority, verification)

    source = FacebookMissionTaskEvidenceSource(
        object(), lambda *_args, **_kwargs: object()
    )
    result = await source.hydrate(
        FakeRuntime(),
        registry=registry,
        workspace_id="ws-a",
        mission_id="mission-a",
        task_id="task-a",
        verification=verification,
    )

    assert result.connected is True
    assert result.registered_refs == ("evidence:fb",)
    validated = registry.validate_refs(
        ("evidence:fb",),
        workspace_id="ws-a",
        mission_id="mission-a",
        task_id="task-a",
    )
    assert validated.evidence[0].trust_class == "authoritative"
    assert validated.evidence[0].provenance["verification"] == "ed25519_signed_event_and_receipt_chain"


@pytest.mark.asyncio
async def test_wp13_evidence_hydrator_does_not_register_cross_task_refs(monkeypatch):
    import services.director.wp13_evidence_source as source_module

    monkeypatch.setattr(source_module, "TenantFacebookHealthObservationAdapter", FakeAdapter)
    authority, _, _ = trusted_authority("independent-verifier")
    registry = EvidenceRegistry(verification_authority=authority)
    source = FacebookMissionTaskEvidenceSource(
        object(), lambda *_args, **_kwargs: object()
    )
    result = await source.hydrate(
        FakeRuntime(),
        registry=registry,
        workspace_id="ws-a",
        mission_id="mission-a",
        task_id="task-other",
    )
    assert result.connected is True
    assert result.registered_refs == ()
    with pytest.raises(EvidenceContractError, match="evidence_ref_unknown"):
        registry.validate_refs(
            ("evidence:fb",),
            workspace_id="ws-a",
            mission_id="mission-a",
            task_id="task-other",
        )
