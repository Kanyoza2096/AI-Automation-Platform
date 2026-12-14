"""Versioned, typed Director recommendation contract (DirectorRecommendation/v1).

Recommendations are evidence-backed intelligence. They are advisory by
construction: this contract has no method that approves, admits, dispatches or
executes a mission, and ``validate()`` rejects any payload that claims such
authority.

The contract is intentionally independent of the legacy V72.5 recommendation
shape. ``from_legacy`` performs an explicit, lossless-where-possible adapter so
existing recommendation rows can be projected without inventing fields.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Mapping

from services.operational_attention_contracts import (
    EvidenceRef,
    FreshnessState,
    fingerprint,
    iso,
    parse_timestamp,
    utc_now,
)


DIRECTOR_RECOMMENDATION_CONTRACT = "DirectorRecommendation/v1"
SUPPORTED_CONTRACT_VERSIONS = ("DirectorRecommendation/v1",)

CONFIDENCE_BANDS = ("HIGH", "MEDIUM", "LOW", "UNKNOWN")
IMPACT_LEVELS = ("critical", "high", "medium", "low", "unknown")
IMPACT_DIRECTIONS = ("increase", "decrease", "stabilize", "unknown")
LIFECYCLES = ("ACTIVE", "ACKNOWLEDGED", "DISMISSED", "SUPERSEDED")

# Recommendation is evidence, never authority. These keys must always be false.
EXECUTION_SEMANTICS = {
    "canApprove": False,
    "canAdmit": False,
    "canDispatch": False,
    "canExecute": False,
}


class RecommendationContractError(ValueError):
    """Raised when a recommendation violates the advisory-only contract."""


def _band(score: float | None, explicit: str | None = None) -> str:
    normalized = str(explicit or "").strip().upper()
    if normalized in CONFIDENCE_BANDS:
        return normalized
    if score is None:
        return "UNKNOWN"
    if score >= 0.75:
        return "HIGH"
    if score >= 0.45:
        return "MEDIUM"
    return "LOW"


def _score(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed < 0.0:
        return 0.0
    if parsed > 1.0:
        return 1.0
    return round(parsed, 6)


@dataclass(frozen=True)
class RecommendationConfidence:
    score: float | None
    band: str

    def as_dict(self) -> dict[str, Any]:
        return {"score": self.score, "band": self.band}


@dataclass(frozen=True)
class RecommendationImpact:
    level: str
    direction: str
    expected_impact: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "direction": self.direction,
            "expectedImpact": self.expected_impact,
        }


@dataclass(frozen=True)
class SuggestedNextStep:
    action: str
    description: str
    requires_governance: bool = True
    governed_authority: str = "KCPG_GATEWAY"
    governed_endpoint: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "description": self.description,
            "requiresGovernance": True,
            "governedAuthority": self.governed_authority,
            "governedEndpoint": self.governed_endpoint,
        }


@dataclass(frozen=True)
class RecommendationProvenance:
    producer: str
    authority: str
    data_class: str
    generated_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "producer": self.producer,
            "authority": self.authority,
            "dataClass": self.data_class,
            "generatedAt": self.generated_at,
        }


@dataclass(frozen=True)
class RecommendationFreshness:
    generated_at: str | None
    expires_at: str | None
    ttl_seconds: int
    state: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "generatedAt": self.generated_at,
            "expiresAt": self.expires_at,
            "ttlSeconds": self.ttl_seconds,
            "state": self.state,
        }


@dataclass(frozen=True)
class DirectorRecommendationV1:
    recommendation_id: str
    workspace_id: str
    domain: str
    title: str
    rationale: str
    confidence: RecommendationConfidence
    impact: RecommendationImpact
    suggested_next_step: SuggestedNextStep
    evidence: tuple[EvidenceRef, ...]
    provenance: RecommendationProvenance
    freshness: RecommendationFreshness
    lifecycle: str = "ACTIVE"
    advisory_only: bool = True
    execution_semantics: Mapping[str, bool] = field(default_factory=lambda: dict(EXECUTION_SEMANTICS))
    contract_version: str = DIRECTOR_RECOMMENDATION_CONTRACT
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if self.contract_version not in SUPPORTED_CONTRACT_VERSIONS:
            raise RecommendationContractError("unsupported contract version")
        if not str(self.workspace_id or "").strip():
            raise RecommendationContractError("workspaceId is required")
        if not str(self.title or "").strip():
            raise RecommendationContractError("title is required")
        if self.advisory_only is not True:
            raise RecommendationContractError("recommendations must be advisory-only")
        for key, value in EXECUTION_SEMANTICS.items():
            if bool(self.execution_semantics.get(key, False)) is not False:
                raise RecommendationContractError(f"{key} must be false")
            if value is not False:  # defensive: constant must remain false
                raise RecommendationContractError("execution semantics constant corrupted")
        if self.lifecycle not in LIFECYCLES:
            raise RecommendationContractError("invalid lifecycle")
        if self.confidence.score is not None and not (0.0 <= self.confidence.score <= 1.0):
            raise RecommendationContractError("confidence score must be within [0,1]")
        if self.impact.level not in IMPACT_LEVELS:
            raise RecommendationContractError("invalid impact level")
        if self.impact.direction not in IMPACT_DIRECTIONS:
            raise RecommendationContractError("invalid impact direction")
        if self.suggested_next_step.requires_governance is not True:
            raise RecommendationContractError("suggested next step must require governance")

    def is_expired_at(self, now: datetime | None = None) -> bool:
        expires = parse_timestamp(self.freshness.expires_at)
        return bool(expires and expires <= (now or utc_now()))

    @property
    def is_expired(self) -> bool:
        return self.is_expired_at()

    def as_dict(self) -> dict[str, Any]:
        self.validate()
        payload = {
            "contractVersion": self.contract_version,
            "recommendationId": self.recommendation_id,
            "workspaceId": self.workspace_id,
            "domain": self.domain,
            "title": self.title,
            "rationale": self.rationale,
            "confidence": self.confidence.as_dict(),
            "impact": self.impact.as_dict(),
            "suggestedNextStep": self.suggested_next_step.as_dict(),
            "evidence": [ref.as_dict() for ref in self.evidence],
            "provenance": self.provenance.as_dict(),
            "freshness": self.freshness.as_dict(),
            "lifecycle": self.lifecycle,
            "advisoryOnly": True,
            "executionSemantics": {**EXECUTION_SEMANTICS},
            "actionAuthorityGranted": False,
            "metadata": dict(self.metadata),
        }
        payload["fingerprint"] = fingerprint({k: v for k, v in payload.items() if k != "fingerprint"})
        return payload


def _freshness_from_row(row: Mapping[str, Any], ttl_seconds: int, now: datetime) -> RecommendationFreshness:
    generated = (
        parse_timestamp(row.get("generatedAt"))
        or parse_timestamp(row.get("generated_at"))
        or parse_timestamp(row.get("updated_at"))
        or parse_timestamp(row.get("created_at"))
    )
    explicit_expiry = parse_timestamp(row.get("expiresAt")) or parse_timestamp(row.get("expires_at"))
    expires = explicit_expiry or ((generated or now) + timedelta(seconds=ttl_seconds))
    if generated is None:
        state = FreshnessState.UNKNOWN.value
    elif expires <= now:
        state = "EXPIRED"
    elif (now - generated).total_seconds() <= ttl_seconds * 0.5:
        state = FreshnessState.FRESH.value
    elif (now - generated).total_seconds() <= ttl_seconds:
        state = FreshnessState.AGING.value
    else:
        state = FreshnessState.STALE.value
    return RecommendationFreshness(
        generated_at=iso(generated),
        expires_at=iso(expires),
        ttl_seconds=ttl_seconds,
        state=state,
    )


def from_legacy_recommendation(
    row: Mapping[str, Any],
    *,
    workspace_id: str,
    producer: str = "kdo.business_intelligence",
    authority: str = "advisory_recommendation_ledger",
    ttl_seconds: int = 3600,
    now: datetime | None = None,
) -> DirectorRecommendationV1:
    """Adapt an existing V72.5 recommendation row to the v1 contract.

    Only fields present in the source row are carried. Missing confidence or
    impact is reported as UNKNOWN, never fabricated.
    """
    current = now or utc_now()
    scoped_workspace = str(row.get("workspace_id") or row.get("workspaceId") or workspace_id or "").strip()
    if scoped_workspace != str(workspace_id):
        raise RecommendationContractError("recommendation workspace mismatch")

    raw_confidence = row.get("confidence")
    confidence_score = _score(raw_confidence)
    if confidence_score is None:
        confidence_score = _score(row.get("confidence_score"))
    confidence_band = _band(confidence_score, row.get("confidence") if isinstance(row.get("confidence"), str) else None)

    impact_level = str(row.get("impact_level") or row.get("risk") or "unknown").strip().lower()
    if impact_level not in IMPACT_LEVELS:
        impact_level = "unknown"
    expected_impact = _score(row.get("expected_impact"))
    direction = str(row.get("impact_direction") or "unknown").strip().lower()
    if direction not in IMPACT_DIRECTIONS:
        direction = "unknown"

    evidence: list[EvidenceRef] = []
    for index, item in enumerate(list(row.get("evidence") or [])):
        if isinstance(item, Mapping):
            source = str(item.get("source") or item.get("section") or "recommendation_evidence")
            reference = str(
                item.get("referenceId")
                or item.get("reference_id")
                or item.get("itemFingerprint")
                or item.get("fingerprint")
                or f"{row.get('recommendation_id') or row.get('recommendationId') or 'unknown'}:{index}"
            )
            evidence.append(
                EvidenceRef(
                    source=source,
                    reference_id=reference,
                    fingerprint=str(item.get("fingerprint") or fingerprint(item)),
                    observed_at=iso(parse_timestamp(item.get("observedAt") or item.get("observed_at"))),
                )
            )
    if not evidence:
        evidence.append(
            EvidenceRef(
                source="business_intelligence_recommendations",
                reference_id=str(row.get("recommendation_id") or row.get("recommendationId") or "unknown"),
                fingerprint=fingerprint({k: v for k, v in row.items() if k not in {"evidence"}}),
                observed_at=iso(parse_timestamp(row.get("updated_at") or row.get("created_at"))),
            )
        )

    raw_next_step = row.get("suggested_next_step")
    suggested = raw_next_step if isinstance(raw_next_step, Mapping) else {}
    capability = str(row.get("capability") or suggested.get("action") or "review_recommendation")
    next_step_text = raw_next_step if isinstance(raw_next_step, str) else ""
    description = str(
        suggested.get("description")
        or next_step_text
        or f"Review the advisory recommendation and, if appropriate, submit a governed action for {capability}."
    )

    lifecycle = str(row.get("lifecycle") or "ACTIVE").strip().upper()
    if lifecycle not in LIFECYCLES:
        lifecycle = "ACTIVE"

    recommendation_id = str(row.get("recommendation_id") or row.get("recommendationId") or "").strip()
    if not recommendation_id:
        recommendation_id = "kdo:recommendation:v1:" + fingerprint(
            {k: v for k, v in row.items() if k not in {"recommendation_id", "recommendationId"}}
        )[:32]

    return DirectorRecommendationV1(
        recommendation_id=recommendation_id,
        workspace_id=str(workspace_id),
        domain=str(row.get("domain") or "operations"),
        title=str(row.get("title") or "Advisory recommendation"),
        rationale=str(row.get("rationale") or ""),
        confidence=RecommendationConfidence(score=confidence_score, band=confidence_band),
        impact=RecommendationImpact(level=impact_level, direction=direction, expected_impact=expected_impact),
        suggested_next_step=SuggestedNextStep(
            action=capability,
            description=description,
            requires_governance=True,
            governed_authority="KCPG_GATEWAY",
            governed_endpoint=None,
        ),
        evidence=tuple(evidence),
        provenance=RecommendationProvenance(
            producer=producer,
            authority=authority,
            data_class="ADVISORY",
            generated_at=iso(parse_timestamp(row.get("updated_at") or row.get("created_at"))),
        ),
        freshness=_freshness_from_row(row, ttl_seconds, current),
        lifecycle=lifecycle,
        metadata={
            "capability": str(row.get("capability") or ""),
            "capabilityResolution": str(row.get("capability_resolution") or row.get("capabilityResolution") or ""),
            "objectiveId": row.get("objective_id") or row.get("objectiveId"),
            "sourceState": row.get("state"),
            "outcomeLinks": list(row.get("outcome_links") or row.get("outcomeLinks") or []),
        },
    )


__all__ = [
    "DIRECTOR_RECOMMENDATION_CONTRACT",
    "SUPPORTED_CONTRACT_VERSIONS",
    "EXECUTION_SEMANTICS",
    "RecommendationContractError",
    "RecommendationConfidence",
    "RecommendationImpact",
    "SuggestedNextStep",
    "RecommendationProvenance",
    "RecommendationFreshness",
    "DirectorRecommendationV1",
    "from_legacy_recommendation",
]
