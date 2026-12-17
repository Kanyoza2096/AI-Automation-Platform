"""Claim-level attribution: fail-closed quality gate, never publish authority."""
from __future__ import annotations

import pytest

from services.director.orchestration.attribution import (
    VERDICT_EMPTY,
    VERDICT_SUPPORTED,
    VERDICT_UNSUPPORTED,
    VERDICT_UNVERIFIED,
    AttributionContractError,
    Claim,
    check_attribution,
)

SOURCES = {"src-doctrine": "The statement of faith requires review by an elder.", "src-style": "Use a pastoral tone."}


def test_no_claims_is_empty():
    report = check_attribution([], SOURCES)

    assert report.verdict == VERDICT_EMPTY
    assert report.publish_permitted is False


def test_fully_attributed_and_entailed_claims_are_supported():
    claims = [Claim("c1", "Grace precedes works.", ("src-doctrine",))]

    report = check_attribution(claims, SOURCES, entailment=lambda claim, source: True)

    assert report.verdict == VERDICT_SUPPORTED
    assert report.supported_claims == 1
    assert report.findings == ()


def test_claim_without_citation_is_unsupported():
    report = check_attribution([Claim("c1", "Unsupported assertion.")], SOURCES)

    assert report.verdict == VERDICT_UNSUPPORTED
    assert report.findings[0].code == "unattributed_claim"


def test_unknown_citation_is_unsupported():
    report = check_attribution([Claim("c1", "Text.", ("src-missing",))], SOURCES)

    assert report.verdict == VERDICT_UNSUPPORTED
    assert report.findings[0].code == "unknown_source_ref"


def test_missing_checker_is_unverified_not_supported():
    report = check_attribution([Claim("c1", "Text.", ("src-doctrine",))], SOURCES)

    assert report.verdict == VERDICT_UNVERIFIED
    assert report.findings[0].code == "unverified_claim"
    assert report.requires_human_review is True


def test_checker_returning_none_is_unverified():
    report = check_attribution([Claim("c1", "Text.", ("src-doctrine",))], SOURCES, entailment=lambda claim, source: None)

    assert report.verdict == VERDICT_UNVERIFIED


def test_checker_exception_is_unverified():
    def explode(claim: str, source: str) -> bool | None:
        raise RuntimeError("checker unavailable")

    report = check_attribution([Claim("c1", "Text.", ("src-doctrine",))], SOURCES, entailment=explode)

    assert report.verdict == VERDICT_UNVERIFIED
    assert report.findings[0].detail == "entailment_inconclusive"


def test_source_that_does_not_entail_is_unsupported():
    report = check_attribution(
        [Claim("c1", "Text.", ("src-doctrine",))], SOURCES, entailment=lambda claim, source: False
    )

    assert report.verdict == VERDICT_UNSUPPORTED
    assert report.findings[0].code == "unsupported_claim"


def test_unsupported_outranks_unverified():
    claims = [
        Claim("c1", "Supported.", ("src-doctrine",)),
        Claim("c2", "Uncited."),
    ]

    report = check_attribution(claims, SOURCES, entailment=lambda claim, source: True)

    assert report.verdict == VERDICT_UNSUPPORTED
    assert report.supported_claims == 1


def test_publish_is_never_permitted():
    report = check_attribution(
        [Claim("c1", "Text.", ("src-doctrine",))], SOURCES, entailment=lambda claim, source: True
    )

    assert report.publish_permitted is False
    assert report.to_operator_view()["publish_permitted"] is False


def test_claim_requires_identity_and_text():
    with pytest.raises(AttributionContractError):
        Claim("", "text")
    with pytest.raises(AttributionContractError):
        Claim("c1", "   ")
