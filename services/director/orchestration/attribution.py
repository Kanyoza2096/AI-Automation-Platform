"""Claim-level attribution for Director drafts.

Confident confabulation is the failure mode that damages a client most: prose
that reads well, asserts things nothing supports, and passes every structural
check. This module makes attribution explicit.

Every claim must cite at least one source. Each citation must resolve to a
provided source, and - when an entailment checker is supplied - the source must
actually entail the claim, not merely exist. A missing or failing checker yields
``unverified``, never ``supported``.

``publish_permitted`` is a property that is always ``False``. Attribution is a
producer-side quality gate. Task verification authority remains with WP-04
canonical evidence and an independent signed verifier.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

CLAIM_ATTRIBUTION_SCHEMA = "kdo.director.claim-attribution.v1"

VERDICT_SUPPORTED = "supported"
VERDICT_UNSUPPORTED = "unsupported"
VERDICT_UNVERIFIED = "unverified"
VERDICT_EMPTY = "empty"

EntailmentCheck = Callable[[str, str], bool | None]


class AttributionContractError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _text(value: Any, *, name: str, limit: int = 200) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw:
        raise AttributionContractError(f"{name}_required")
    if len(raw) > limit:
        raise AttributionContractError(f"{name}_too_long")
    return raw


def _refs(value: Iterable[str]) -> tuple[str, ...]:
    refs: list[str] = []
    for item in value or ():
        ref = _text(item, name="claim_source_ref", limit=256)
        if ref not in refs:
            refs.append(ref)
    return tuple(refs)


@dataclass(frozen=True)
class Claim:
    claim_id: str
    text: str
    source_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "claim_id", _text(self.claim_id, name="claim_id", limit=128))
        object.__setattr__(self, "text", _text(self.text, name="claim_text", limit=4000))
        object.__setattr__(self, "source_refs", _refs(self.source_refs))


@dataclass(frozen=True)
class AttributionFinding:
    claim_id: str
    code: str
    detail: str = ""

    def to_operator_view(self) -> dict[str, str]:
        return {"claim_id": self.claim_id, "code": self.code, "detail": self.detail}


@dataclass(frozen=True)
class AttributionReport:
    verdict: str
    findings: tuple[AttributionFinding, ...] = ()
    checked_claims: int = 0
    supported_claims: int = 0
    schema_version: str = CLAIM_ATTRIBUTION_SCHEMA

    @property
    def publish_permitted(self) -> bool:
        return False

    @property
    def requires_human_review(self) -> bool:
        return self.verdict in (VERDICT_UNSUPPORTED, VERDICT_UNVERIFIED)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "checked_claims": self.checked_claims,
            "supported_claims": self.supported_claims,
            "requires_human_review": self.requires_human_review,
            "publish_permitted": self.publish_permitted,
            "findings": [finding.to_operator_view() for finding in self.findings],
            "authority": "advisory_only",
        }


def check_attribution(
    claims: Sequence[Claim],
    sources: Mapping[str, str],
    *,
    entailment: EntailmentCheck | None = None,
) -> AttributionReport:
    """Check every claim against the provided sources.

    Fails closed at every branch: no citations, unknown citations, an absent
    checker, a checker returning ``None``, or a checker raising all prevent a
    ``supported`` verdict.
    """

    ordered = list(claims or ())
    if not ordered:
        return AttributionReport(verdict=VERDICT_EMPTY)

    findings: list[AttributionFinding] = []
    supported = 0
    saw_unsupported = False
    saw_unverified = False

    for claim in ordered:
        if not claim.source_refs:
            findings.append(
                AttributionFinding(claim_id=claim.claim_id, code="unattributed_claim", detail="no source_refs")
            )
            saw_unsupported = True
            continue

        unknown = [ref for ref in claim.source_refs if ref not in sources]
        if unknown:
            findings.append(
                AttributionFinding(
                    claim_id=claim.claim_id,
                    code="unknown_source_ref",
                    detail=",".join(unknown[:5]),
                )
            )
            saw_unsupported = True
            continue

        if entailment is None:
            findings.append(
                AttributionFinding(
                    claim_id=claim.claim_id,
                    code="unverified_claim",
                    detail="entailment_checker_unavailable",
                )
            )
            saw_unverified = True
            continue

        verdicts: list[bool | None] = []
        for ref in claim.source_refs:
            try:
                verdicts.append(entailment(claim.text, sources[ref]))
            except Exception:  # noqa: BLE001 - a failing checker must not abort the report
                verdicts.append(None)

        if any(value is False for value in verdicts):
            findings.append(
                AttributionFinding(claim_id=claim.claim_id, code="unsupported_claim", detail="source_does_not_entail")
            )
            saw_unsupported = True
        elif any(value is None for value in verdicts) or not verdicts:
            findings.append(
                AttributionFinding(claim_id=claim.claim_id, code="unverified_claim", detail="entailment_inconclusive")
            )
            saw_unverified = True
        else:
            supported += 1

    if saw_unsupported:
        verdict = VERDICT_UNSUPPORTED
    elif saw_unverified:
        verdict = VERDICT_UNVERIFIED
    else:
        verdict = VERDICT_SUPPORTED

    return AttributionReport(
        verdict=verdict,
        findings=tuple(findings),
        checked_claims=len(ordered),
        supported_claims=supported,
    )
