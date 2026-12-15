"""Domain discovery and onboarding contract.

A domain profile is proposed from operator evidence, must be explicitly
confirmed by an operator, and ends with a capability-gap report, a proposed
workspace policy, and a shadow-mission certification. None of these steps
grants execution authority or activates a policy.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .scheduled_mission_admission import (
    MissionAdmissionPolicyError,
    validate_workspace_admission_policy,
)


PROFILE_SCHEMA = "kdo.domain-onboarding-profile.v1"
CERTIFICATION_SCHEMA = "kdo.shadow-mission-certification.v1"
SUPPORTED_DOMAINS = frozenset({"creative_agency", "coffee_shop", "generic"})
UNSUPPORTED_DOMAIN_REASON = "unsupported_industry"


class DomainOnboardingError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any, name: str, *, limit: int = 128) -> str:
    value = str(value or "").strip()
    if not value:
        raise DomainOnboardingError(f"{name}_required")
    if len(value) > limit:
        raise DomainOnboardingError(f"{name}_too_long")
    return value


@dataclass(frozen=True)
class DomainProvenance:
    source: str
    observed_at: str
    confidence: float
    evidence_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _text(self.source, "domain_source")
        _text(self.observed_at, "domain_observed_at")
        if isinstance(self.confidence, bool) or not 0.0 <= float(self.confidence) <= 1.0:
            raise DomainOnboardingError("domain_confidence_invalid")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_refs):
            raise DomainOnboardingError("domain_evidence_refs_invalid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "observed_at": self.observed_at,
            "confidence": float(self.confidence),
            "evidence_refs": list(self.evidence_refs),
        }


@dataclass(frozen=True)
class CapabilityGap:
    capability: str
    required_by: str
    reason: str
    supported: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ShadowMissionCertification:
    status: str
    certified: bool
    mission_id: str
    reasons: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    certified_at: str = field(default_factory=_now)
    schema_version: str = CERTIFICATION_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["reasons"] = list(self.reasons)
        value["evidence_refs"] = list(self.evidence_refs)
        value["execution_authority_granted"] = False
        value["external_action_authority_granted"] = False
        return value


@dataclass(frozen=True)
class DomainProfile:
    workspace_id: str
    domain_key: str
    industry: str
    business_type: str
    provenance: DomainProvenance
    declared_capabilities: tuple[str, ...]
    supported: bool
    unsupported_reason: str = ""
    capability_gaps: tuple[CapabilityGap, ...] = ()
    policy_proposal: Mapping[str, Any] = field(default_factory=dict)
    operator_confirmed: bool = False
    confirmed_by: str = ""
    confirmed_at: str = ""
    shadow_certification: ShadowMissionCertification | None = None
    schema_version: str = PROFILE_SCHEMA

    def __post_init__(self) -> None:
        _text(self.workspace_id, "profile_workspace_id")
        _text(self.domain_key, "profile_domain_key")
        _text(self.industry, "profile_industry")
        _text(self.business_type, "profile_business_type")
        if self.schema_version != PROFILE_SCHEMA:
            raise DomainOnboardingError("unsupported_domain_profile_schema")
        if not isinstance(self.provenance, DomainProvenance):
            raise DomainOnboardingError("profile_provenance_required")
        if not all(isinstance(item, str) and item.strip() for item in self.declared_capabilities):
            raise DomainOnboardingError("profile_capabilities_invalid")
        if self.operator_confirmed and not self.confirmed_by.strip():
            raise DomainOnboardingError("profile_confirmation_operator_required")
        if not self.operator_confirmed and self.confirmed_by:
            raise DomainOnboardingError("profile_confirmation_state_invalid")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "DomainProfile":
        if not isinstance(raw, Mapping):
            raise DomainOnboardingError("domain_profile_payload_invalid")
        provenance = raw.get("provenance")
        if not isinstance(provenance, Mapping):
            raise DomainOnboardingError("profile_provenance_required")
        gaps = raw.get("capability_gaps") or []
        if not isinstance(gaps, (list, tuple)):
            raise DomainOnboardingError("profile_capability_gaps_invalid")
        certification_raw = raw.get("shadow_certification")
        certification = None
        if certification_raw is not None:
            if not isinstance(certification_raw, Mapping):
                raise DomainOnboardingError("profile_shadow_certification_invalid")
            certification = ShadowMissionCertification(
                status=str(certification_raw.get("status") or ""),
                certified=certification_raw.get("certified") is True,
                mission_id=str(certification_raw.get("mission_id") or ""),
                reasons=tuple(str(value) for value in (certification_raw.get("reasons") or ())),
                evidence_refs=tuple(str(value) for value in (certification_raw.get("evidence_refs") or ())),
                certified_at=str(certification_raw.get("certified_at") or _now()),
                schema_version=str(certification_raw.get("schema_version") or CERTIFICATION_SCHEMA),
            )
        return cls(
            workspace_id=str(raw.get("workspace_id") or ""),
            domain_key=str(raw.get("domain_key") or ""),
            industry=str(raw.get("industry") or ""),
            business_type=str(raw.get("business_type") or ""),
            provenance=DomainProvenance(
                source=str(provenance.get("source") or ""),
                observed_at=str(provenance.get("observed_at") or ""),
                confidence=float(provenance.get("confidence", 0.0)),
                evidence_refs=tuple(
                    str(value) for value in (provenance.get("evidence_refs") or ())
                ),
            ),
            declared_capabilities=tuple(
                str(value) for value in (raw.get("declared_capabilities") or ())
            ),
            supported=raw.get("supported") is True,
            unsupported_reason=str(raw.get("unsupported_reason") or ""),
            capability_gaps=tuple(
                CapabilityGap(
                    capability=str(item.get("capability") or ""),
                    required_by=str(item.get("required_by") or ""),
                    reason=str(item.get("reason") or ""),
                    supported=item.get("supported") is True,
                )
                for item in gaps if isinstance(item, Mapping)
            ),
            policy_proposal=dict(raw.get("policy_proposal") or {}),
            operator_confirmed=raw.get("operator_confirmed") is True,
            confirmed_by=str(raw.get("confirmed_by") or ""),
            confirmed_at=str(raw.get("confirmed_at") or ""),
            shadow_certification=certification,
            schema_version=str(raw.get("schema_version") or PROFILE_SCHEMA),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "workspace_id": self.workspace_id,
            "domain_key": self.domain_key,
            "industry": self.industry,
            "business_type": self.business_type,
            "provenance": self.provenance.to_dict(),
            "declared_capabilities": list(self.declared_capabilities),
            "supported": self.supported,
            "unsupported_reason": self.unsupported_reason,
            "capability_gaps": [item.to_dict() for item in self.capability_gaps],
            "policy_proposal": dict(self.policy_proposal),
            "operator_confirmed": self.operator_confirmed,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
            "shadow_certification": (
                self.shadow_certification.to_dict() if self.shadow_certification else None
            ),
            "execution_authority_granted": False,
            "external_action_authority_granted": False,
        }


class DomainOnboardingService:
    """Propose, confirm, gap-analyze and shadow-certify one workspace domain.

    Shadow certification is deliberately unavailable unless the caller supplies
    the shared signed-verification authority and its authoritative evidence
    registry. Caller-provided PASS booleans are never accepted as proof.
    """

    def __init__(self, *, verification_authority=None, evidence_registry=None) -> None:
        self.verification_authority = verification_authority
        self.evidence_registry = evidence_registry

    def propose(
        self,
        *,
        workspace_id: str,
        description: str,
        business_type: str = "",
        industry: str = "",
        declared_capabilities: Sequence[str] = (),
        available_capabilities: Sequence[str] = (),
        available_specialists: Sequence[Mapping[str, str]] = (),
        evidence_refs: Sequence[str] = (),
        source: str = "operator_description",
        confidence: float | None = None,
    ) -> DomainProfile:
        workspace = _text(workspace_id, "workspace_id")
        description = _text(description, "business_description", limit=50000)
        selected_type = str(business_type or "").strip()
        selected_industry = str(industry or "").strip()
        if not selected_type:
            selected_type, selected_industry = self._classify(description)
        if not selected_industry:
            selected_industry = self._industry_for(selected_type)
        supported = selected_type in SUPPORTED_DOMAINS
        capabilities = tuple(
            dict.fromkeys(str(item).strip() for item in declared_capabilities if str(item).strip())
        )
        gaps = self._capability_gaps(capabilities, available_capabilities)
        proposal = (
            self._policy_proposal(capabilities, available_capabilities, available_specialists)
            if supported
            else {}
        )
        return DomainProfile(
            workspace_id=workspace,
            domain_key=selected_type,
            industry=selected_industry or "unsupported",
            business_type=selected_type,
            provenance=DomainProvenance(
                source=_text(source, "domain_source"),
                observed_at=_now(),
                confidence=(
                    float(confidence)
                    if confidence is not None
                    else (0.55 if selected_type == "generic" else 0.8)
                ),
                evidence_refs=tuple(str(item) for item in evidence_refs if str(item).strip()),
            ),
            declared_capabilities=capabilities,
            supported=supported,
            unsupported_reason="" if supported else UNSUPPORTED_DOMAIN_REASON,
            capability_gaps=gaps,
            policy_proposal=proposal,
        )

    def confirm(self, profile: DomainProfile, *, operator_id: str) -> DomainProfile:
        operator = _text(operator_id, "operator_id")
        if not profile.supported:
            raise DomainOnboardingError(profile.unsupported_reason or UNSUPPORTED_DOMAIN_REASON)
        if profile.operator_confirmed:
            if profile.confirmed_by != operator:
                raise DomainOnboardingError("profile_already_confirmed_by_another_operator")
            return profile
        return replace(
            profile,
            operator_confirmed=True,
            confirmed_by=operator,
            confirmed_at=_now(),
        )

    def certify_shadow_mission(
        self,
        profile: DomainProfile,
        *,
        mission_id: str,
        mission_status: str,
        verification: Any,
        evidence_refs: Sequence[str] = (),
        external_actions_authorized: bool = False,
    ) -> DomainProfile:
        mission = _text(mission_id, "mission_id")
        reasons: list[str] = []
        if not profile.supported:
            reasons.append(profile.unsupported_reason or UNSUPPORTED_DOMAIN_REASON)
        if not profile.operator_confirmed:
            reasons.append("domain_profile_not_operator_confirmed")
        if profile.capability_gaps:
            reasons.append("domain_capability_gaps_unresolved")
        if str(mission_status or "").strip() not in {"completed", "verified"}:
            reasons.append("shadow_mission_not_completed")
        if external_actions_authorized:
            reasons.append("shadow_mission_external_actions_forbidden")
        if not _verification_is_independent_pass(
            verification,
            authority=self.verification_authority,
            evidence_registry=self.evidence_registry,
            workspace_id=profile.workspace_id,
            mission_id=mission,
        ):
            reasons.append("shadow_mission_verification_not_independent_pass")
        refs = tuple(
            dict.fromkeys(
                [
                    *(str(item) for item in evidence_refs if str(item).strip()),
                    *(
                        str(item)
                        for item in getattr(verification, "evidence_refs", ())
                        if str(item).strip()
                    ),
                ]
            )
        )
        certification = ShadowMissionCertification(
            status="CERTIFIED" if not reasons else "REJECTED",
            certified=not reasons,
            mission_id=mission,
            reasons=tuple(reasons),
            evidence_refs=refs,
        )
        return replace(profile, shadow_certification=certification)

    def report(self, profile: DomainProfile) -> dict[str, Any]:
        return {
            "profile": profile.to_dict(),
            "supported": profile.supported,
            "unsupported_reason": profile.unsupported_reason,
            "capability_gaps": [item.to_dict() for item in profile.capability_gaps],
            "policy_proposal": dict(profile.policy_proposal),
            "shadow_certification": (
                profile.shadow_certification.to_dict()
                if profile.shadow_certification
                else None
            ),
            "execution_authority_granted": False,
            "external_action_authority_granted": False,
        }

    @staticmethod
    def _classify(description: str) -> tuple[str, str]:
        from services.business_onboarding import _fallback_profile

        profile = _fallback_profile(description)
        return profile.business_type, profile.industry

    @staticmethod
    def _industry_for(business_type: str) -> str:
        return {
            "creative_agency": "media_services",
            "coffee_shop": "food_and_beverage",
            "generic": "general",
        }.get(business_type, "unsupported")

    @staticmethod
    def _capability_gaps(
        declared: tuple[str, ...], available: Sequence[str]
    ) -> tuple[CapabilityGap, ...]:
        available_set = {str(item).strip() for item in available if str(item).strip()}
        return tuple(
            CapabilityGap(
                capability=capability,
                required_by="domain_profile",
                reason="capability_not_available",
                supported=False,
            )
            for capability in declared
            if capability not in available_set
        )

    @staticmethod
    def _policy_proposal(
        declared: tuple[str, ...],
        available_capabilities: Sequence[str],
        available_specialists: Sequence[Mapping[str, str]],
    ) -> dict[str, Any]:
        allowed_capabilities = set(declared) & {
            str(item).strip() for item in available_capabilities if str(item).strip()
        }
        pairs = sorted(
            {
                (str(item.get("engine_id") or "").strip(), str(item.get("capability") or "").strip())
                for item in available_specialists
                if str(item.get("engine_id") or "").strip()
                and str(item.get("capability") or "").strip()
                and str(item.get("capability") or "").strip() in allowed_capabilities
            }
        )
        policy = {
            "schema_version": "kdo.director.mission-admission-policy.v1",
            "enabled": True,
            "auto_admit_actions": [],
            "approval_modes": {},
            "max_estimated_tokens": 12000,
            "max_tasks": 6,
            "allowed_specialists": [
                {"engine_id": engine_id, "capability": capability}
                for engine_id, capability in pairs
            ],
        }
        try:
            return validate_workspace_admission_policy(policy)
        except MissionAdmissionPolicyError as exc:
            raise DomainOnboardingError(f"domain_policy_proposal_invalid:{exc}") from exc


def _verification_is_independent_pass(
    verification: Any,
    *,
    authority: Any = None,
    evidence_registry: Any = None,
    workspace_id: str = "",
    mission_id: str = "",
) -> bool:
    from services.director.evidence_verification import VerificationRecord

    if not isinstance(verification, VerificationRecord):
        return False
    if authority is None or evidence_registry is None:
        return False
    if (
        verification.result != "PASS"
        or verification.independent is not True
        or not verification.producer_id
        or verification.verifier_id == verification.producer_id
        or verification.workspace_id != workspace_id
        or verification.mission_id != mission_id
        or not authority.is_issued(verification)
    ):
        return False
    try:
        evidence_registry.validate_refs(
            tuple(verification.evidence_refs),
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=verification.task_id,
            checked_evidence_hashes=tuple(verification.checked_evidence_hashes),
        )
    except Exception:
        return False
    return True


__all__ = [
    "CERTIFICATION_SCHEMA",
    "CapabilityGap",
    "DomainOnboardingError",
    "DomainOnboardingService",
    "DomainProfile",
    "DomainProvenance",
    "PROFILE_SCHEMA",
    "SUPPORTED_DOMAINS",
    "ShadowMissionCertification",
    "UNSUPPORTED_DOMAIN_REASON",
]
