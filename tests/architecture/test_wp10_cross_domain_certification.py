"""WP-10 cross-domain certification tests."""
from __future__ import annotations

from dataclasses import replace
import hashlib

import pytest

from services.director.evidence_verification import (
    EvidenceRegistry,
    build_evidence_record,
    build_verification_record,
    evidence_hashes_for_refs,
)
from tests.verification_support import issue_with_authority_key, trusted_authority

from services.director.cross_domain_certification import (
    CertificationCase,
    CertificationError,
    CertificationRequest,
    CrossDomainCertification,
)


def case(case_id, domain, capability, *, external=False, **overrides):
    values = {
        "case_id": case_id,
        "domain": domain,
        "capability": capability,
        "expected": "success",
        "actual": "success",
        "verification_result": "PASS",
        "independent": True,
        "evidence_refs": (f"evidence:{case_id}",),
        "external_action": external,
        "action_contract_ref": "action.publish" if external else None,
    }
    values.update(overrides)
    return CertificationCase(**values)


def request(**overrides):
    values = {
        "workspace_id": "ws-a",
        "mission_id": "mission-a",
        "cases": (
            case("c1", "coffee_shop", "orders.fulfil"),
            case("c2", "creative_agency", "content.draft"),
            case("c3", "creative_agency", "content.publish", external=True),
        ),
        "staging_evidence_refs": ("staging:run:1",),
        "operator_acceptance": "operator:founder",
        "rollback_recorded": True,
    }
    values.update(overrides)
    return CertificationRequest(**values)


def _trusted_request():
    unsigned = request(
        staging_evidence_refs=("staging:run:1", "operator:acceptance:1"),
        operator_acceptance_by="operator:founder",
        operator_acceptance_evidence_ref="operator:acceptance:1",
    )
    authority, _, _ = trusted_authority("independent-reviewer")
    registry = EvidenceRegistry(verification_authority=authority)
    trusted_cases = []
    for item in unsigned.cases:
        refs = tuple(item.evidence_refs)
        for ref in refs:
            registry.add_evidence(
                build_evidence_record(
                    evidence_id=ref,
                    workspace_id=unsigned.workspace_id,
                    mission_id=unsigned.mission_id,
                    task_id=item.case_id,
                    source="trusted-certification-fixture",
                    source_type="test",
                    content={"ref": ref},
                    trust_class="verified_primary",
                    provenance={
                        "certification_case": {
                            "case_id": item.case_id,
                            "domain": item.domain,
                            "capability": item.capability,
                            "expected": item.expected,
                            "actual": item.actual,
                        }
                    },
                )
            )
        verification = build_verification_record(
            verification_id=f"verification:{item.case_id}",
            workspace_id=unsigned.workspace_id,
            mission_id=unsigned.mission_id,
            task_id=item.case_id,
            verifier_id="independent-reviewer",
            producer_id="test-engine",
            method="independent_review",
            independent=True,
            evidence_refs=refs,
            checked_evidence_hashes=evidence_hashes_for_refs(refs),
            result="PASS",
            reason="independent case verification",
        )
        signed = issue_with_authority_key(authority, verification)
        registry.add_verification(signed)
        trusted_cases.append(replace(item, verification=signed))

    staging_refs = tuple(unsigned.staging_evidence_refs)
    for ref in staging_refs:
        registry.add_evidence(
            build_evidence_record(
                evidence_id=ref,
                workspace_id=unsigned.workspace_id,
                mission_id=unsigned.mission_id,
                task_id="staging",
                source="trusted-staging-fixture",
                source_type="test",
                content={"ref": ref},
                trust_class="verified_primary",
                provenance=(
                    {
                        "accepted_by": unsigned.operator_acceptance_by,
                        "acceptance_sha256": "sha256:" + hashlib.sha256(
                            unsigned.operator_acceptance.strip().encode("utf-8")
                        ).hexdigest(),
                    }
                    if ref == unsigned.operator_acceptance_evidence_ref
                    else {}
                ),
            )
        )
    staging_verification = build_verification_record(
        verification_id="verification:staging",
        workspace_id=unsigned.workspace_id,
        mission_id=unsigned.mission_id,
        task_id="staging",
        verifier_id="independent-reviewer",
        producer_id="staging-runner",
        method="independent_review",
        independent=True,
        evidence_refs=staging_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(staging_refs),
        result="PASS",
        reason="staging and operator acceptance evidence verified",
    )
    signed_staging = issue_with_authority_key(authority, staging_verification)
    registry.add_verification(signed_staging)
    return (
        CrossDomainCertification(
            verification_authority=authority,
            evidence_registry=registry,
            action_contract_refs=("action.publish",),
        ),
        replace(
            unsigned,
            cases=tuple(trusted_cases),
            staging_verification=signed_staging,
        ),
    )


def test_complete_cross_domain_case_certifies():
    certification, trusted = _trusted_request()
    result = certification.certify(trusted)

    assert result.certified is True
    assert result.reasons == ()
    assert result.domains == ("coffee_shop", "creative_agency")
    assert result.to_dict()["execution_authority_granted"] is False


def test_single_domain_does_not_certify():
    result = CrossDomainCertification().certify(
        request(
            cases=(
                case("c1", "coffee_shop", "orders.fulfil"),
                case("c2", "coffee_shop", "orders.reconcile"),
                case("c3", "coffee_shop", "content.publish", external=True),
            )
        )
    )

    assert result.certified is False
    assert "cross_domain_minimum_not_met" in result.reasons


def test_missing_external_action_does_not_certify():
    result = CrossDomainCertification().certify(
        request(
            cases=(
                case("c1", "coffee_shop", "orders.fulfil"),
                case("c2", "creative_agency", "content.draft"),
                case("c3", "creative_agency", "content.review"),
            )
        )
    )

    assert result.certified is False
    assert "external_action_case_missing" in result.reasons


def test_uncertain_case_does_not_certify():
    result = CrossDomainCertification().certify(
        request(
            cases=(
                case("c1", "coffee_shop", "orders.fulfil"),
                case("c2", "creative_agency", "content.draft"),
                case(
                    "c3",
                    "creative_agency",
                    "content.publish",
                    external=True,
                    verification_result="UNCERTAIN",
                    actual="reconciliation_required",
                    expected="reconciliation_required",
                    reconciled=True,
                ),
            )
        )
    )

    assert result.certified is False
    assert "unverified_or_failed_case" in result.reasons


def test_missing_staging_evidence_does_not_certify():
    result = CrossDomainCertification().certify(
        request(staging_evidence_refs=())
    )

    assert result.certified is False
    assert "staging_evidence_missing" in result.reasons


def test_missing_operator_acceptance_does_not_certify():
    result = CrossDomainCertification().certify(request(operator_acceptance=" "))

    assert result.certified is False
    assert "operator_acceptance_missing" in result.reasons


def test_failure_injection_requires_rollback_evidence():
    result = CrossDomainCertification().certify(
        request(failure_injection=True, rollback_recorded=False)
    )

    assert result.certified is False
    assert "rollback_evidence_missing" in result.reasons


def test_duplicate_case_id_is_rejected():
    result = CrossDomainCertification().certify(
        request(
            cases=(
                case("c1", "coffee_shop", "orders.fulfil"),
                case("c1", "creative_agency", "content.draft"),
                case("c3", "creative_agency", "content.publish", external=True),
            )
        )
    )

    assert result.certified is False
    assert "duplicate_certification_case" in result.reasons


def test_external_action_requires_contract_at_construction():
    with pytest.raises(
        CertificationError, match="certification_external_action_contract_required"
    ):
        case("c3", "creative_agency", "content.publish", external=True, action_contract_ref=None)

def test_unsigned_claims_and_unregistered_action_contract_cannot_certify():
    unsigned_result = CrossDomainCertification().certify(request())
    certification, trusted = _trusted_request()
    unregistered_contract = replace(
        trusted,
        cases=tuple(
            replace(case_item, action_contract_ref="action.not-registered")
            if case_item.external_action
            else case_item
            for case_item in trusted.cases
        ),
    )
    contract_result = certification.certify(unregistered_contract)

    assert unsigned_result.certified is False
    assert "unverified_or_failed_case" in unsigned_result.reasons
    assert "staging_evidence_unverified" in unsigned_result.reasons
    assert contract_result.certified is False
    assert "unverified_or_failed_case" in contract_result.reasons

def test_caller_cannot_change_case_claims_after_signed_evidence():
    certification, trusted = _trusted_request()
    tampered = replace(
        trusted,
        cases=tuple(
            replace(item, actual="fabricated_success")
            if item.case_id == "c1" else item
            for item in trusted.cases
        ),
    )
    result = certification.certify(tampered)
    assert result.certified is False
    assert "unverified_or_failed_case" in result.reasons


def test_operator_acceptance_text_must_match_signed_acceptance_evidence():
    certification, trusted = _trusted_request()
    tampered = replace(
        trusted,
        operator_acceptance="I accept a different release.",
    )
    result = certification.certify(tampered)
    assert result.certified is False
    assert "operator_acceptance_unverified" in result.reasons

