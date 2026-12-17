"""Adaptive workforce lifecycle: design, validate, replan and completion.

The coordinator is deliberately model-free and side-effect free. It composes
existing capabilities into a bounded workforce, reports explicit gaps, and
produces an admission-ready candidate roster. Spawning, workspace policy,
mission admission and execution remain owned by the existing mission runtime.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from ..plan_contract import ReplanTrigger
from .catalogue import CapabilityCatalogue
from .contracts import (
    CapabilityGap,
    CapabilityRequirement,
    CompletionAssessment,
    MissionCapabilityProfile,
    RoleManifest,
    WorkforceContractError,
    WorkforceDesign,
    WorkforceOutcome,
    WorkforceReplanDecision,
    WorkforceValidation,
)
from .synthesis import RoleSynthesizer, WorkforceLimits

_RISK_ORDER = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}
_UNSUPPORTED_GAP_KINDS = frozenset(
    {
        "capability_not_registered",
        "capability_not_executable",
        "capability_manifest_unverified",
    }
)


def _design_id(profile: MissionCapabilityProfile, catalogue: CapabilityCatalogue, roles: Sequence[RoleManifest]) -> str:
    payload = {
        "mission_id": profile.mission_id,
        "catalogue": catalogue.fingerprint(),
        "roles": sorted(item.role_id for item in roles),
        "requirements": [
            {"capability": item.capability, "necessity": item.necessity}
            for item in profile.requirements
        ],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "design_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _merge_gaps(*groups: Sequence[CapabilityGap]) -> tuple[CapabilityGap, ...]:
    merged: dict[tuple[str, str], CapabilityGap] = {}
    for group in groups:
        for gap in group:
            merged[(gap.capability, gap.kind)] = gap
    return tuple(merged.values())


def _merge_requirement(
    base: CapabilityRequirement, incoming: CapabilityRequirement
) -> CapabilityRequirement:
    return replace(
        base,
        necessity=(
            "required"
            if "required" in {base.necessity, incoming.necessity}
            else "optional"
        ),
        confidence=max(base.confidence, incoming.confidence),
        evidence_refs=tuple(dict.fromkeys(base.evidence_refs + incoming.evidence_refs)),
        task_ids=tuple(dict.fromkeys(base.task_ids + incoming.task_ids)),
        requested_tools=tuple(
            dict.fromkeys(base.requested_tools + incoming.requested_tools)
        ),
        risk_class=(
            base.risk_class
            if _RISK_ORDER.get(base.risk_class, 0)
            >= _RISK_ORDER.get(incoming.risk_class, 0)
            else incoming.risk_class
        ),
        side_effect_class=(
            base.side_effect_class
            if base.side_effect_class != "advisory_only"
            else incoming.side_effect_class
        ),
        origin=(
            base.origin
            if base.origin in {"mission", "operator", "policy"}
            else incoming.origin
        ),
    )


def _design_status(
    *,
    profile: MissionCapabilityProfile,
    roles: Sequence[RoleManifest],
    deferred_roles: Sequence[RoleManifest],
    gaps: Sequence[CapabilityGap],
) -> tuple[str, tuple[str, ...]]:
    if "mission_capability_requirements_unresolved" in profile.reason_codes:
        return "NEEDS_REVIEW", ("mission_capability_requirements_unresolved",)
    blocking = [item for item in gaps if item.blocking]
    if any(item.kind in _UNSUPPORTED_GAP_KINDS for item in blocking):
        return "UNSUPPORTED", tuple(f"unsupported:{item.capability}" for item in blocking)
    if blocking:
        return "BLOCKED", tuple(f"blocked:{item.capability}:{item.kind}" for item in blocking)
    if not roles:
        return "NEEDS_REVIEW", ("no_synthesized_roles",)
    if deferred_roles:
        return "PARTIAL", ("capacity_deferred",)
    optional_gaps = [item for item in gaps if not item.blocking]
    if optional_gaps:
        return "PARTIAL", ("optional_capability_gaps",)
    return "READY", ("workforce_design_ready",)


def _confidence(profile: MissionCapabilityProfile, roles: Sequence[RoleManifest]) -> float:
    if not roles:
        return min(profile.confidence, 0.3)
    return round(
        sum(min(profile.confidence, role.confidence) for role in roles) / len(roles),
        6,
    )


class AdaptiveWorkforceCoordinator:
    """Compose and adapt a mission workforce without granting authority."""

    def __init__(self, synthesizer: RoleSynthesizer | None = None) -> None:
        self.synthesizer = synthesizer or RoleSynthesizer()

    def design(
        self,
        *,
        profile: MissionCapabilityProfile,
        catalogue: CapabilityCatalogue,
        task_ids: Sequence[str],
        task_objectives: Mapping[str, str] | None = None,
        task_dependencies: Mapping[str, Sequence[str]] | None = None,
        limits: WorkforceLimits | None = None,
        existing_role_ids: Sequence[str] = (),
        replans_used: int = 0,
        max_replans: int = 1,
    ) -> WorkforceDesign:
        if not isinstance(profile, MissionCapabilityProfile):
            raise WorkforceContractError("design_profile_invalid")
        if not isinstance(catalogue, CapabilityCatalogue):
            raise WorkforceContractError("design_catalogue_invalid")
        if isinstance(replans_used, bool) or not isinstance(replans_used, int) or not 0 <= replans_used <= 3:
            raise WorkforceContractError("design_replans_used_invalid")
        if isinstance(max_replans, bool) or not isinstance(max_replans, int) or not 0 <= max_replans <= 3:
            raise WorkforceContractError("design_max_replans_invalid")
        if replans_used > max_replans:
            raise WorkforceContractError("design_replans_used_exceeds_max")
        limits = limits or WorkforceLimits()
        matches, gaps = catalogue.discover(profile.requirements)
        synthesis = self.synthesizer.synthesize(
            profile=profile,
            matches=matches,
            gaps=gaps,
            task_ids=task_ids,
            task_objectives=task_objectives,
            task_dependencies=task_dependencies,
            limits=limits,
            existing_role_ids=existing_role_ids,
        )
        deferred_gaps = tuple(
            CapabilityGap(
                capability=role.primary_capability,
                necessity=(
                    profile.requirement(role.primary_capability).necessity
                    if profile.requirement(role.primary_capability)
                    else "optional"
                ),
                kind="capability_capacity_deferred",
                blocking=False,
                confidence=role.confidence,
                evidence_refs=role.evidence_refs,
                reason_codes=("capacity_deferred",),
                safe_next_steps=("Run a later bounded wave after current agents complete.",),
                task_ids=(role.task_id,),
                origin="synthesis",
            )
            for role in synthesis.deferred_roles
        )
        all_gaps = _merge_gaps(gaps, deferred_gaps)
        status, status_reasons = _design_status(
            profile=profile,
            roles=synthesis.roles,
            deferred_roles=synthesis.deferred_roles,
            gaps=all_gaps,
        )
        reason_codes = tuple(
            dict.fromkeys(
                list(profile.reason_codes)
                + list(synthesis.reason_codes)
                + list(status_reasons)
                + [code for gap in all_gaps for code in gap.reason_codes]
            )
        )
        return WorkforceDesign(
            design_id=_design_id(profile, catalogue, synthesis.roles),
            profile=profile,
            roles=synthesis.roles,
            deferred_roles=synthesis.deferred_roles,
            gaps=all_gaps,
            status=status,
            catalogue_fingerprint=catalogue.fingerprint(),
            reason_codes=reason_codes,
            estimated_tokens=synthesis.estimated_tokens,
            confidence=_confidence(profile, synthesis.roles),
            replans_used=replans_used,
            max_replans=max_replans,
        )

    def candidates(
        self,
        design: WorkforceDesign,
        *,
        validation: WorkforceValidation | None = None,
    ) -> tuple[Any, ...]:
        """Return the exact swarm candidates admitted by this design.

        Importing the swarm candidate lazily keeps the workforce package free of
        runtime initialization. The runtime still re-plans and re-authorizes
        every candidate before persisting an agent.
        """
        from ..orchestration.swarm_planning import SwarmCandidate

        roles = validation.validated_roles if validation is not None else design.roles
        return tuple(
            SwarmCandidate(
                agent_id=role.role_id,
                task_id=role.task_id,
                engine_id=role.engine_id,
                capability=role.primary_capability,
                role=role.name,
                priority=role.priority,
                estimated_tokens=role.estimated_tokens,
            )
            for role in roles
        )

    def replan(
        self,
        *,
        design: WorkforceDesign,
        outcomes: Sequence[WorkforceOutcome],
        catalogue: CapabilityCatalogue,
        trigger: ReplanTrigger | None = None,
        new_requirements: Sequence[CapabilityRequirement] = (),
        task_ids: Sequence[str] = (),
        task_objectives: Mapping[str, str] | None = None,
        task_dependencies: Mapping[str, Sequence[str]] | None = None,
        limits: WorkforceLimits | None = None,
        budget_exhausted: bool = False,
    ) -> WorkforceReplanDecision:
        if not isinstance(design, WorkforceDesign):
            raise WorkforceContractError("replan_design_invalid")
        if not isinstance(catalogue, CapabilityCatalogue):
            raise WorkforceContractError("replan_catalogue_invalid")
        if any(not isinstance(item, WorkforceOutcome) for item in outcomes):
            raise WorkforceContractError("replan_outcomes_invalid")
        if any(not isinstance(item, CapabilityRequirement) for item in new_requirements):
            raise WorkforceContractError("replan_new_requirements_invalid")
        evidence_refs = tuple(
            dict.fromkeys(
                [ref for item in outcomes for ref in item.evidence_refs]
                + (list(trigger.evidence_refs) if trigger is not None else [])
            )
        )
        satisfied = {
            item.capability
            for item in outcomes
            if item.status == "completed" and item.evidence_refs
        }
        missing = tuple(
            item for item in design.profile.required_capabilities if item not in satisfied
        )
        if not missing:
            return WorkforceReplanDecision(
                allowed=False,
                status="NOT_REQUIRED",
                reason="Every required capability already has completed evidence.",
                reason_codes=("all_required_capabilities_evidence_backed",),
                replans_used=design.replans_used,
                max_replans=design.max_replans,
                evidence_refs=evidence_refs,
            )
        if design.status == "UNSUPPORTED":
            return WorkforceReplanDecision(
                allowed=False,
                status="UNSUPPORTED",
                reason="The mission requires a capability that is not registered; replanning cannot invent it.",
                reason_codes=("unsupported_capability",),
                gaps=design.blocking_gaps,
                replans_used=design.replans_used,
                max_replans=design.max_replans,
                requires_operator=True,
                evidence_refs=evidence_refs,
            )
        if design.status == "BLOCKED":
            return WorkforceReplanDecision(
                allowed=False,
                status="BLOCKED",
                reason="The mission is blocked by policy, authority, tool or budget constraints.",
                reason_codes=("blocked_capability",),
                gaps=design.blocking_gaps,
                replans_used=design.replans_used,
                max_replans=design.max_replans,
                requires_operator=True,
                evidence_refs=evidence_refs,
            )
        if budget_exhausted:
            return WorkforceReplanDecision(
                allowed=False,
                status="BLOCKED",
                reason="The mission budget is exhausted; no further role may be admitted.",
                reason_codes=("mission_budget_exhausted",),
                gaps=design.blocking_gaps,
                replans_used=design.replans_used,
                max_replans=design.max_replans,
                requires_operator=True,
                evidence_refs=evidence_refs,
            )
        if design.replans_used >= design.max_replans:
            return WorkforceReplanDecision(
                allowed=False,
                status="REPLAN_EXHAUSTED",
                reason="The bounded replan allowance has been used; operator review is required.",
                reason_codes=("replan_budget_exhausted",),
                replans_used=design.replans_used,
                max_replans=design.max_replans,
                requires_operator=True,
                evidence_refs=evidence_refs,
            )

        missing_requirements = tuple(
            design.profile.requirement(capability)
            for capability in missing
            if design.profile.requirement(capability) is not None
        )
        additions = list(missing_requirements)
        existing_capabilities = {item.capability for item in design.profile.requirements}
        for requirement in new_requirements:
            if requirement.capability not in existing_capabilities:
                additions.append(requirement)
                existing_capabilities.add(requirement.capability)
        if not additions:
            return WorkforceReplanDecision(
                allowed=False,
                status="NOT_REQUIRED",
                reason="No new capability requirement was identified.",
                reason_codes=("no_new_capability_requirement",),
                replans_used=design.replans_used,
                max_replans=design.max_replans,
                evidence_refs=evidence_refs,
            )

        replan_profile = replace(design.profile, requirements=tuple(additions))
        matches, gaps = catalogue.discover(replan_profile.requirements)
        synthesis = self.synthesizer.synthesize(
            profile=replan_profile,
            matches=matches,
            gaps=gaps,
            task_ids=task_ids or tuple(
                dict.fromkeys(
                    [role.task_id for role in design.all_roles]
                    + [item.task_id for item in outcomes]
                )
            ),
            task_objectives=task_objectives,
            task_dependencies=task_dependencies,
            limits=limits,
            existing_role_ids=[role.role_id for role in design.all_roles],
            role_identity_salt=f"replan-{design.replans_used + 1}",
        )
        blocking = [item for item in gaps if item.blocking]
        if any(item.kind in _UNSUPPORTED_GAP_KINDS for item in blocking):
            return WorkforceReplanDecision(
                allowed=False,
                status="UNSUPPORTED",
                reason="A required capability remains unregistered after replanning.",
                reason_codes=("unsupported_capability",),
                gaps=tuple(gaps),
                replans_used=design.replans_used,
                max_replans=design.max_replans,
                requires_operator=True,
                evidence_refs=evidence_refs,
            )
        if blocking:
            return WorkforceReplanDecision(
                allowed=False,
                status="BLOCKED",
                reason="Replanning found a policy, authority, tool or budget constraint.",
                reason_codes=("blocked_capability",),
                gaps=tuple(gaps),
                replans_used=design.replans_used,
                max_replans=design.max_replans,
                requires_operator=True,
                evidence_refs=evidence_refs,
            )
        if not synthesis.roles:
            return WorkforceReplanDecision(
                allowed=False,
                status="REQUIRES_OPERATOR",
                reason="No additional role could be composed from registered capabilities.",
                reason_codes=("no_replan_roles_available",),
                gaps=tuple(gaps),
                replans_used=design.replans_used,
                max_replans=design.max_replans,
                requires_operator=True,
                evidence_refs=evidence_refs,
            )

        combined_gaps = _merge_gaps(design.gaps, gaps)
        next_roles = design.roles + synthesis.roles
        next_deferred = design.deferred_roles + synthesis.deferred_roles
        merged_requirements = {
            item.capability: item for item in design.profile.requirements
        }
        for requirement in new_requirements:
            existing = merged_requirements.get(requirement.capability)
            merged_requirements[requirement.capability] = (
                _merge_requirement(existing, requirement)
                if existing is not None
                else requirement
            )
        next_profile = replace(
            design.profile, requirements=tuple(merged_requirements.values())
        )
        status, status_reasons = _design_status(
            profile=next_profile,
            roles=next_roles,
            deferred_roles=next_deferred,
            gaps=combined_gaps,
        )
        next_design = replace(
            design,
            design_id=_design_id(next_profile, catalogue, next_roles),
            profile=next_profile,
            roles=next_roles,
            deferred_roles=next_deferred,
            gaps=combined_gaps,
            status=status,
            reason_codes=tuple(
                dict.fromkeys(
                    list(design.reason_codes)
                    + list(synthesis.reason_codes)
                    + list(status_reasons)
                )
            ),
            estimated_tokens=design.estimated_tokens + synthesis.estimated_tokens,
            confidence=_confidence(next_profile, next_roles),
            replans_used=design.replans_used + 1,
            created_at=design.created_at,
        )
        return WorkforceReplanDecision(
            allowed=True,
            status="REPLANNED",
            reason="Added a bounded follow-up role for an evidence gap.",
            reason_codes=tuple(
                dict.fromkeys(
                    ["replan_added_roles"]
                    + [f"missing_capability:{item}" for item in missing]
                    + list(synthesis.reason_codes)
                )
            ),
            added_roles=synthesis.roles,
            gaps=tuple(gaps),
            replans_used=next_design.replans_used,
            max_replans=design.max_replans,
            evidence_refs=evidence_refs,
            next_design=next_design,
        )

    def assess_completion(
        self,
        *,
        design: WorkforceDesign,
        outcomes: Sequence[WorkforceOutcome],
    ) -> CompletionAssessment:
        if not isinstance(design, WorkforceDesign):
            raise WorkforceContractError("completion_design_invalid")
        if any(not isinstance(item, WorkforceOutcome) for item in outcomes):
            raise WorkforceContractError("completion_outcomes_invalid")
        required = tuple(design.profile.required_capabilities)
        if not required:
            return CompletionAssessment(
                mission_id=design.profile.mission_id,
                status="NEEDS_EVIDENCE",
                required_capabilities=(),
                satisfied_capabilities=(),
                missing_capabilities=(),
                unsupported_capabilities=(),
                blocked_capabilities=(),
                reason_codes=("no_required_capabilities",),
                evidence_refs=(),
                confidence=0.0,
            )
        gaps_by_capability = {item.capability: item for item in design.gaps if item.blocking}
        outcomes_by_capability: dict[str, list[WorkforceOutcome]] = {}
        for outcome in outcomes:
            outcomes_by_capability.setdefault(outcome.capability, []).append(outcome)

        satisfied: list[str] = []
        missing: list[str] = []
        unsupported: list[str] = []
        blocked: list[str] = []
        reasons: list[str] = []
        evidence_refs: list[str] = []
        confidence_values: list[float] = []
        for capability in required:
            gap = gaps_by_capability.get(capability)
            if gap is not None:
                if gap.kind in _UNSUPPORTED_GAP_KINDS:
                    unsupported.append(capability)
                    reasons.append(f"unsupported_capability:{capability}")
                else:
                    blocked.append(capability)
                    reasons.append(f"blocked_capability:{capability}:{gap.kind}")
                continue
            capability_outcomes = outcomes_by_capability.get(capability, ())
            completed = [
                item for item in capability_outcomes
                if item.status == "completed" and item.evidence_refs
            ]
            partial = [
                item for item in capability_outcomes
                if item.status == "partial" and item.evidence_refs
            ]
            if completed:
                satisfied.append(capability)
                evidence_refs.extend(ref for item in completed for ref in item.evidence_refs)
                confidence_values.extend(
                    item.confidence for item in completed if item.confidence is not None
                )
            elif partial:
                missing.append(capability)
                reasons.append(f"partial_capability_evidence:{capability}")
                evidence_refs.extend(ref for item in partial for ref in item.evidence_refs)
            elif any(item.status == "completed" for item in capability_outcomes):
                missing.append(capability)
                reasons.append(f"completion_evidence_missing:{capability}")
            else:
                missing.append(capability)
                reasons.append(f"missing_capability_evidence:{capability}")

        if unsupported:
            status = "UNSUPPORTED"
            reasons.insert(0, "unsupported_capability")
        elif blocked:
            status = "BLOCKED"
            reasons.insert(0, "blocked_capability")
        elif not missing:
            status = "COMPLETE"
            reasons.insert(0, "all_required_capabilities_evidence_backed")
        elif satisfied:
            status = "PARTIAL"
        else:
            status = "NEEDS_EVIDENCE"

        confidence = (
            round(sum(confidence_values) / len(confidence_values), 6)
            if confidence_values
            else 0.0
        )
        return CompletionAssessment(
            mission_id=design.profile.mission_id,
            status=status,
            required_capabilities=required,
            satisfied_capabilities=tuple(satisfied),
            missing_capabilities=tuple(missing),
            unsupported_capabilities=tuple(unsupported),
            blocked_capabilities=tuple(blocked),
            reason_codes=tuple(dict.fromkeys(reasons)),
            evidence_refs=tuple(dict.fromkeys(evidence_refs)),
            confidence=confidence,
        )


__all__ = ["AdaptiveWorkforceCoordinator"]
