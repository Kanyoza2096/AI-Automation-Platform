"""Cross-domain certification for an integrated UDO mission.

Certification consumes verified case evidence; it does not execute missions or
turn a local test into staging proof. A passing result requires multiple
confirmed domains, multiple capabilities, an external action routed through the
Action Kernel, staging evidence, rollback evidence and operator acceptance.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Any, Mapping, Sequence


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
    verification: Any = None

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
    staging_verification: Any = None
    operator_acceptance_by: str = ""
    operator_acceptance_evidence_ref: str = ""
    rollback_evidence_ref: str = ""
    rollback_verification: Any = None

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
    def __init__(
        self,
        *,
        verification_authority: Any = None,
        evidence_registry: Any = None,
        action_contract_refs: Sequence[str] = (),
    ) -> None:
        self.verification_authority = verification_authority
        self.evidence_registry = evidence_registry
        self.action_contract_refs = frozenset(
            str(item).strip() for item in action_contract_refs if str(item).strip()
        )

    def _verified_refs(
        self,
        verification: Any,
        refs: Sequence[str],
        *,
        workspace_id: str,
        mission_id: str,
        task_id: str | None = None,
    ) -> bool:
        from services.director.evidence_verification import VerificationRecord

        if not isinstance(verification, VerificationRecord):
            return False
        if self.verification_authority is None or self.evidence_registry is None:
            return False
        if (
            verification.result != "PASS"
            or verification.independent is not True
            or not verification.producer_id
            or verification.verifier_id == verification.producer_id
            or verification.workspace_id != workspace_id
            or verification.mission_id != mission_id
            or (task_id is not None and verification.task_id != task_id)
            or not set(refs).issubset(set(verification.evidence_refs))
            or not self.verification_authority.is_issued(verification)
        ):
            return False
        try:
            self.evidence_registry.validate_refs(
                tuple(refs),
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
                checked_evidence_hashes=tuple(verification.checked_evidence_hashes),
            )
        except Exception:
            return False
        return True

    def _case_claim_is_bound(
        self, case: CertificationCase, verification: Any, *, workspace_id: str
    ) -> bool:
        if self.evidence_registry is None:
            return False
        if (
            getattr(verification, "result", None) != case.verification_result
            or getattr(verification, "independent", None) is not case.independent
        ):
            return False
        expected_claim = {
            "case_id": case.case_id,
            "domain": case.domain,
            "capability": case.capability,
            "expected": case.expected,
            "actual": case.actual,
        }
        for ref in case.evidence_refs:
            evidence = self.evidence_registry.get_evidence(ref)
            if (
                evidence is None
                or evidence.workspace_id != workspace_id
                or evidence.task_id != case.case_id
            ):
                continue
            provenance = getattr(evidence, "provenance", {}) or {}
            claim = provenance.get("certification_case")
            if isinstance(claim, Mapping) and all(
                claim.get(key) == value for key, value in expected_claim.items()
            ):
                return True
        return False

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
        if not all(
            case.passing()
            and self._verified_refs(
                case.verification,
                case.evidence_refs,
                workspace_id=request.workspace_id,
                mission_id=request.mission_id,
                task_id=case.case_id,
            )
            and self._case_claim_is_bound(
                case, case.verification, workspace_id=request.workspace_id
            )
            and (
                not case.external_action
                or case.action_contract_ref in self.action_contract_refs
            )
            for case in request.cases
        ):
            reasons.append("unverified_or_failed_case")
        if not request.staging_evidence_refs:
            reasons.append("staging_evidence_missing")
        elif not self._verified_refs(
            request.staging_verification,
            request.staging_evidence_refs,
            workspace_id=request.workspace_id,
            mission_id=request.mission_id,
            task_id="staging",
        ):
            reasons.append("staging_evidence_unverified")
        if (
            not str(request.operator_acceptance or "").strip()
            or not str(request.operator_acceptance_by or "").strip()
            or not str(request.operator_acceptance_evidence_ref or "").strip()
            or request.operator_acceptance_evidence_ref not in request.staging_evidence_refs
        ):
            reasons.append("operator_acceptance_missing")
        elif self.evidence_registry is None:
            reasons.append("operator_acceptance_unverified")
        else:
            acceptance_evidence = self.evidence_registry.get_evidence(
                request.operator_acceptance_evidence_ref
            )
            provenance = getattr(acceptance_evidence, "provenance", {}) or {}
            acceptance_digest = "sha256:" + hashlib.sha256(
                str(request.operator_acceptance).strip().encode("utf-8")
            ).hexdigest()
            if (
                acceptance_evidence is None
                or acceptance_evidence.workspace_id != request.workspace_id
                or acceptance_evidence.mission_id != request.mission_id
                or provenance.get("accepted_by") != request.operator_acceptance_by
                or provenance.get("acceptance_sha256") != acceptance_digest
            ):
                reasons.append("operator_acceptance_unverified")
        if request.failure_injection:
            rollback_verified = bool(
                request.rollback_recorded
                and request.rollback_evidence_ref
                and request.rollback_evidence_ref in request.staging_evidence_refs
                and self._verified_refs(
                    request.rollback_verification,
                    (request.rollback_evidence_ref,),
                    workspace_id=request.workspace_id,
                    mission_id=request.mission_id,
                    task_id="rollback",
                )
            )
            if not rollback_verified:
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
