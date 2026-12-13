"""WP-10 cross-domain certification tests."""
from __future__ import annotations

import pytest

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


def test_complete_cross_domain_case_certifies():
    result = CrossDomainCertification().certify(request())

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
