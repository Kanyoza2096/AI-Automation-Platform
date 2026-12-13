"""Cross-domain certification for an integrated UDO mission.

Certification consumes verified case evidence; it does not execute missions or
turn a local test into staging proof. A passing result requires multiple
confirmed domains, multiple capabilities, an external action routed through the
Action Kernel, staging evidence, rollback evidence and operator acceptance.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence


class CertificationError(ValueError):
    pass


def _text(value: Any, name: str, *, limit: int = 128) -> str:
    value = str(value or "").strip()
    if not value:
        raise CertificationError(f"{name}_required")
    if len(value) > limit:
        raise CertificationError(f"{name}_too_long")
    return value


@dataclass(frozen=True)
class CertificationCase:
    case_id: str
    domain: str
    capability: str
    expected: str
    actual: str
    verification_result: str
    independent: bool
    evidence_refs: tuple[str, ...]
    external_action: bool = False
    action_contract_ref: str | None = None
    reconciled: bool = False

    def __post_init__(self) -> None:
        for name in ("case_id", "domain", "capability", "expected", "actual"):
            _text(getattr(self, name), f"certification_{name}")
        if self.verification_result not in {"PASS", "FAIL", "UNCERTAIN", "INSUFFICIENT_EVIDENCE"}:
            raise CertificationError("certification_verification_result_invalid")
        if not isinstance(self.independent, bool):
            raise CertificationError("certification_independence_invalid")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_refs):
            raise CertificationError("certification_evidence_refs_invalid")
        if self.external_action and not str(self.action_contract_ref or "").strip():
            raise CertificationError("certification_external_action_contract_required")

    def passing(self) -> bool:
        return (
            self.verification_result == "PASS"
            and self.independent
            and bool(self.evidence_refs)
            and self.actual == self.expected
        )


@dataclass(frozen=True)
class CertificationRequest:
    workspace_id: str
    mission_id: str
    cases: tuple[CertificationCase, ...]
    staging_evidence_refs: tuple[str, ...]
    operator_acceptance: str
    rollback_recorded: bool
    failure_injection: bool = False

    def __post_init__(self) -> None:
        _text(self.workspace_id, "certification_workspace_id")
        _text(self.mission_id, "certification_mission_id")
        if not isinstance(self.cases, tuple) or not self.cases:
            raise CertificationError("certification_cases_required")
        if not all(isinstance(item, str) and item.strip() for item in self.staging_evidence_refs):
            raise CertificationError("certification_staging_evidence_invalid")
        if not isinstance(self.rollback_recorded, bool):
            raise CertificationError("certification_rollback_flag_invalid")


@dataclass(frozen=True)
class CertificationResult:
    certified: bool
    reasons: tuple[str, ...]
    workspace_id: str
    mission_id: str
    domains: tuple[str, ...]
    capabilities: tuple[str, ...]
    case_count: int
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "certified": self.certified,
            "reasons": list(self.reasons),
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "domains": list(self.domains),
            "capabilities": list(self.capabilities),
            "case_count": self.case_count,
            "execution_authority_granted": False,
        }


class CrossDomainCertification:
    def certify(self, request: CertificationRequest) -> CertificationResult:
        if not isinstance(request, CertificationRequest):
            raise CertificationError("certification_request_required")
        reasons: list[str] = []
        ids = [case.case_id for case in request.cases]
        if len(set(ids)) != len(ids):
            reasons.append("duplicate_certification_case")
        domains = tuple(sorted({case.domain for case in request.cases}))
        capabilities = tuple(sorted({case.capability for case in request.cases}))
        if len(domains) < 2:
            reasons.append("cross_domain_minimum_not_met")
        if len(capabilities) < 3:
            reasons.append("capability_minimum_not_met")
        if not any(case.external_action for case in request.cases):
            reasons.append("external_action_case_missing")
        if not all(case.passing() for case in request.cases):
            reasons.append("unverified_or_failed_case")
        if not request.staging_evidence_refs:
            reasons.append("staging_evidence_missing")
        if not str(request.operator_acceptance or "").strip():
            reasons.append("operator_acceptance_missing")
        if request.failure_injection and not request.rollback_recorded:
            reasons.append("rollback_evidence_missing")
        return CertificationResult(
            certified=not reasons,
            reasons=tuple(reasons),
            workspace_id=request.workspace_id,
            mission_id=request.mission_id,
            domains=domains,
            capabilities=capabilities,
            case_count=len(request.cases),
        )


__all__ = [
    "CertificationCase",
    "CertificationError",
    "CertificationRequest",
    "CertificationResult",
    "CrossDomainCertification",
]
