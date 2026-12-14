"""WP-05 domain discovery, confirmation and shadow-certification tests."""
from __future__ import annotations

import pytest

from services.director.domain_onboarding import (
    DomainOnboardingError,
    DomainOnboardingService,
    DomainProfile,
    UNSUPPORTED_DOMAIN_REASON,
)
from services.director.evidence_verification import (
    EvidenceRegistry,
    build_verification_record,
    evidence_hashes_for_refs,
)
from tests.verification_support import (
    issue_with_authority_key,
    register_evidence,
    trusted_authority,
)


def _verification(**overrides):
    refs = ("source:research", "source:review")
    values = {
        "verification_id": "v-1",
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
        "reason": "reviewed",
    }
    values.update(overrides)
    return build_verification_record(**values)




def _trusted_verification(workspace_id="ws-1", mission_id="shadow-1"):
    authority, _, _ = trusted_authority("reviewer")
    registry = EvidenceRegistry(verification_authority=authority)
    refs = ("source:research", "source:review")
    register_evidence(
        registry,
        refs,
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id="task-1",
    )
    verification = issue_with_authority_key(
        authority,
        _verification(workspace_id=workspace_id, mission_id=mission_id),
    )
    registry.add_verification(verification)
    return authority, registry, verification


def _profile(service, **overrides):
    values = {
        "workspace_id": "ws-1",
        "description": "A creative agency doing photography and social media.",
        "declared_capabilities": ("research.analyze", "content.draft_text"),
        "available_capabilities": ("research.analyze",),
        "available_specialists": (
            {"engine_id": "content_intelligence", "capability": "research.analyze"},
            {"engine_id": "content_drafting", "capability": "content.draft_text"},
        ),
        "evidence_refs": ("operator:onboarding-form",),
    }
    values.update(overrides)
    return service.propose(**values)


def test_unknown_industry_is_reported_unsupported_not_mapped_to_generic():
    service = DomainOnboardingService()
    profile = service.propose(
        workspace_id="ws-1",
        description="A law firm handling family cases.",
        business_type="law_firm",
        industry="legal_services",
    )

    assert profile.supported is False
    assert profile.unsupported_reason == UNSUPPORTED_DOMAIN_REASON
    assert profile.policy_proposal == {}
    assert profile.to_dict()["execution_authority_granted"] is False


def test_supported_profile_is_proposed_but_not_confirmed():
    service = DomainOnboardingService()
    profile = _profile(service)

    assert profile.supported is True
    assert profile.operator_confirmed is False
    assert profile.provenance.source == "operator_description"
    assert profile.provenance.evidence_refs == ("operator:onboarding-form",)
    assert [gap.capability for gap in profile.capability_gaps] == ["content.draft_text"]


def test_operator_confirmation_is_required_and_stable():
    service = DomainOnboardingService()
    profile = _profile(service)

    with pytest.raises(DomainOnboardingError, match="operator_id_required"):
        service.confirm(profile, operator_id="")

    confirmed = service.confirm(profile, operator_id="operator-1")
    assert confirmed.operator_confirmed is True
    assert confirmed.confirmed_by == "operator-1"
    assert service.confirm(confirmed, operator_id="operator-1") is confirmed

    with pytest.raises(DomainOnboardingError, match="profile_already_confirmed_by_another_operator"):
        service.confirm(confirmed, operator_id="operator-2")


def test_policy_proposal_only_contains_available_confirmed_pairs():
    service = DomainOnboardingService()
    profile = _profile(service)

    proposal = profile.policy_proposal
    assert proposal["allowed_specialists"] == [
        {"engine_id": "content_intelligence", "capability": "research.analyze"}
    ]
    assert proposal["auto_admit_actions"] == []
    assert proposal["approval_modes"] == {}
    assert proposal["enabled"] is True


def test_shadow_certification_requires_confirmation_and_no_gaps():
    service = DomainOnboardingService()
    profile = _profile(service)

    rejected = service.certify_shadow_mission(
        profile,
        mission_id="shadow-1",
        mission_status="completed",
        verification=_verification(),
    )
    assert rejected.shadow_certification.certified is False
    assert "domain_profile_not_operator_confirmed" in rejected.shadow_certification.reasons
    assert "domain_capability_gaps_unresolved" in rejected.shadow_certification.reasons

    confirmed = service.confirm(profile, operator_id="operator-1")
    no_gaps = _profile(
        service,
        declared_capabilities=("research.analyze",),
        available_capabilities=("research.analyze",),
    )
    no_gaps = service.confirm(no_gaps, operator_id="operator-1")
    authority, registry, signed_verification = _trusted_verification()
    trusted_service = DomainOnboardingService(
        verification_authority=authority,
        evidence_registry=registry,
    )
    certified = trusted_service.certify_shadow_mission(
        no_gaps,
        mission_id="shadow-1",
        mission_status="completed",
        verification=signed_verification,
    )

    assert certified.shadow_certification.certified is True
    assert certified.shadow_certification.status == "CERTIFIED"
    assert certified.shadow_certification.evidence_refs == ("source:research", "source:review")
    assert confirmed.operator_confirmed is True


def test_shadow_certification_rejects_unverified_or_external_action():
    service = DomainOnboardingService()
    profile = _profile(
        service,
        declared_capabilities=("research.analyze",),
        available_capabilities=("research.analyze",),
    )
    profile = service.confirm(profile, operator_id="operator-1")

    unverified = service.certify_shadow_mission(
        profile,
        mission_id="shadow-1",
        mission_status="completed",
        verification=_verification(result="UNCERTAIN"),
    )
    external = service.certify_shadow_mission(
        profile,
        mission_id="shadow-1",
        mission_status="completed",
        verification=_verification(),
        external_actions_authorized=True,
    )

    assert "shadow_mission_verification_not_independent_pass" in unverified.shadow_certification.reasons
    assert "shadow_mission_external_actions_forbidden" in external.shadow_certification.reasons


def test_report_never_grants_authority():
    service = DomainOnboardingService()
    report = service.report(_profile(service))

    assert report["execution_authority_granted"] is False
    assert report["external_action_authority_granted"] is False
    assert report["profile"]["execution_authority_granted"] is False

def test_shadow_certification_rejects_unsigned_pass_even_with_evidence_refs():
    service = DomainOnboardingService()
    profile = _profile(
        service,
        declared_capabilities=("research.analyze",),
        available_capabilities=("research.analyze",),
    )
    profile = service.confirm(profile, operator_id="operator-1")

    result = service.certify_shadow_mission(
        profile,
        mission_id="shadow-1",
        mission_status="completed",
        verification=_verification(),
    )

    assert result.shadow_certification.certified is False
    assert "shadow_mission_verification_not_independent_pass" in result.shadow_certification.reasons


def test_shadow_certification_rejects_signed_evidence_from_another_workspace():
    authority, registry, signed_verification = _trusted_verification(
        workspace_id="ws-other"
    )
    service = DomainOnboardingService(
        verification_authority=authority,
        evidence_registry=registry,
    )
    profile = _profile(
        service,
        declared_capabilities=("research.analyze",),
        available_capabilities=("research.analyze",),
    )
    profile = service.confirm(profile, operator_id="operator-1")

    result = service.certify_shadow_mission(
        profile,
        mission_id="shadow-1",
        mission_status="completed",
        verification=signed_verification,
    )

    assert result.shadow_certification.certified is False
    assert "shadow_mission_verification_not_independent_pass" in result.shadow_certification.reasons

def test_domain_profile_durable_round_trip_preserves_operator_and_certification_state():
    service = DomainOnboardingService()
    profile = _profile(
        service,
        declared_capabilities=("research.analyze",),
        available_capabilities=("research.analyze",),
    )
    confirmed = service.confirm(profile, operator_id="operator-1")
    authority, registry, signed_verification = _trusted_verification()
    certified = DomainOnboardingService(
        verification_authority=authority,
        evidence_registry=registry,
    ).certify_shadow_mission(
        confirmed,
        mission_id="shadow-1",
        mission_status="completed",
        verification=signed_verification,
    )

    restored = DomainProfile.from_dict(certified.to_dict())
    assert restored == certified
    assert restored.operator_confirmed is True
    assert restored.shadow_certification is not None
    assert restored.shadow_certification.certified is True
    assert restored.to_dict()["execution_authority_granted"] is False

