"""Mission understanding for the adaptive workforce.

The deterministic core derives structured capability requirements from admitted
mission tasks, explicit operator hints and mission success criteria. When that
leaves the profile unresolved, ``infer_async`` may consult a bounded model that
can only select canonical catalogue capabilities and must cite canonical
evidence. The model cannot invent executable capabilities, tools or authority.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from .contracts import (
    CapabilityDescriptor,
    CapabilityRequirement,
    MissionCapabilityProfile,
    WorkforceContractError,
)
from .inference import (
    CapabilityInference,
    CapabilityInferenceRequest,
    CapabilityInferenceResult,
    canonical_evidence_refs,
    detect_content_publishing,
    is_forbidden_research,
)

logger = logging.getLogger("kanyoza.director.workforce.understanding")

_RISK_ORDER = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _text(value: Any, *, limit: int = 4000) -> str:
    return str(value or "").strip()[:limit]


def _as_texts(value: Any, *, limit: int = 24) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        return ()
    return tuple(str(item).strip()[:500] for item in list(value)[:limit] if str(item).strip())


def _max_risk(left: str, right: str) -> str:
    return left if _RISK_ORDER.get(left, 0) >= _RISK_ORDER.get(right, 0) else right


def _merge_requirement(
    existing: CapabilityRequirement, incoming: CapabilityRequirement
) -> CapabilityRequirement:
    task_ids = tuple(dict.fromkeys(existing.task_ids + incoming.task_ids))
    evidence = tuple(dict.fromkeys(existing.evidence_refs + incoming.evidence_refs))
    rationale = existing.rationale
    if incoming.rationale and incoming.rationale not in rationale:
        rationale = (rationale + "; " + incoming.rationale).strip("; ")[:1000]
    return CapabilityRequirement(
        capability=existing.capability,
        necessity=(
            "required"
            if "required" in {existing.necessity, incoming.necessity}
            else "optional"
        ),
        rationale=rationale or incoming.rationale,
        confidence=max(existing.confidence, incoming.confidence),
        evidence_refs=evidence,
        task_ids=task_ids,
        requested_tools=tuple(dict.fromkeys(existing.requested_tools + incoming.requested_tools)),
        risk_class=_max_risk(existing.risk_class, incoming.risk_class),
        side_effect_class=(
            existing.side_effect_class
            if existing.side_effect_class != "advisory_only"
            else incoming.side_effect_class
        ),
        origin=(
            existing.origin
            if existing.origin in {"mission", "operator", "policy"}
            else incoming.origin
        ),
    )


def _normalize_requirement(value: Any, *, task_id: str | None = None) -> CapabilityRequirement:
    if isinstance(value, CapabilityRequirement):
        requirement = replace(value, origin="operator") if value.origin == "mission" else value
    elif isinstance(value, Mapping):
        payload = dict(value)
        payload.setdefault("origin", "operator")
        if task_id and not payload.get("task_ids"):
            payload["task_ids"] = (task_id,)
        if not payload.get("evidence_refs") and task_id:
            payload["evidence_refs"] = (f"task:{task_id}:declared_requirement",)
        requirement = CapabilityRequirement(**payload)
    else:
        raise WorkforceContractError("mission_requirement_invalid")
    if task_id and task_id not in requirement.task_ids:
        requirement = CapabilityRequirement(
            capability=requirement.capability,
            necessity=requirement.necessity,
            rationale=requirement.rationale,
            confidence=requirement.confidence,
            evidence_refs=tuple(dict.fromkeys(requirement.evidence_refs + (f"task:{task_id}:declared_requirement",))),
            task_ids=tuple(dict.fromkeys(requirement.task_ids + (task_id,))),
            requested_tools=requirement.requested_tools,
            risk_class=requirement.risk_class,
            side_effect_class=requirement.side_effect_class,
            origin=requirement.origin,
        )
    return requirement


class MissionUnderstanding:
    """Build a bounded, evidence-referenced capability profile for one mission."""

    def __init__(self, inference: CapabilityInference | None = None) -> None:
        self.inference = inference

    def infer(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        objective: str,
        tasks: Sequence[Mapping[str, Any]],
        success_criteria: Sequence[str] = (),
        constraints: Sequence[str] = (),
        requested_requirements: Sequence[Any] = (),
    ) -> MissionCapabilityProfile:
        mission = _text(mission_id, limit=128)
        if not mission:
            raise WorkforceContractError("mission_id_required")
        objective_text = _text(objective)
        if not objective_text:
            raise WorkforceContractError("mission_objective_required")
        scope_type = "workspace" if workspace_id is not None else "platform"
        objective_ref = f"mission:objective:{_sha256(objective_text)[:16]}"
        reason_codes: list[str] = []
        evidence_refs: list[str] = [objective_ref]
        requirements: dict[str, CapabilityRequirement] = {}

        if not tasks:
            reason_codes.append("mission_tasks_unavailable")
        missing_metadata = 0
        for index, task in enumerate(tasks or ()):
            if not isinstance(task, Mapping):
                raise WorkforceContractError("mission_task_invalid")
            task_id = _text(task.get("task_id") or task.get("id") or f"task-{index}", limit=128)
            if not task_id:
                raise WorkforceContractError("mission_task_id_required")
            description = _text(task.get("description") or task.get("title") or objective_text)
            capability = _text(task.get("capability"), limit=128)
            if not capability:
                missing_metadata += 1
                continue
            task_ref = f"task:{task_id}:capability"
            evidence_refs.append(task_ref)
            risk_class = str(task.get("risk_class") or "LOW").upper()
            if risk_class not in _RISK_ORDER:
                risk_class = "LOW"
            requirement = CapabilityRequirement(
                capability=capability,
                necessity="required",
                rationale=f"Mission task {task_id} requires {capability}: {description[:240]}",
                confidence=0.9,
                evidence_refs=(task_ref,),
                task_ids=(task_id,),
                risk_class=risk_class,
                side_effect_class=str(task.get("side_effect_class") or "advisory_only"),
            )
            if requirement.capability in requirements:
                requirements[requirement.capability] = _merge_requirement(
                    requirements[requirement.capability], requirement
                )
            else:
                requirements[requirement.capability] = requirement

        for index, value in enumerate(requested_requirements or ()):
            requirement = _normalize_requirement(value)
            evidence_refs.extend(requirement.evidence_refs)
            if requirement.capability in requirements:
                requirements[requirement.capability] = _merge_requirement(
                    requirements[requirement.capability], requirement
                )
            else:
                requirements[requirement.capability] = requirement

        if missing_metadata:
            reason_codes.append("task_capability_metadata_incomplete")
        if not requirements:
            reason_codes.append("mission_capability_requirements_unresolved")
        elif not any(item.necessity == "required" for item in requirements.values()):
            reason_codes.append("mission_has_no_required_capabilities")

        total_tasks = len(tasks or ())
        if total_tasks and missing_metadata == 0:
            confidence = 0.9
        elif total_tasks:
            confidence = 0.6
        else:
            confidence = 0.3
        if requested_requirements:
            confidence = min(1.0, confidence + 0.05)

        risk_class = "LOW"
        for item in requirements.values():
            risk_class = _max_risk(risk_class, item.risk_class)

        return MissionCapabilityProfile(
            mission_id=mission,
            scope_type=scope_type,
            workspace_id=workspace_id,
            objective=objective_text,
            requirements=tuple(requirements.values()),
            success_criteria=tuple(success_criteria or ()),
            constraints=tuple(constraints or ()),
            confidence=confidence,
            evidence_refs=tuple(dict.fromkeys(evidence_refs)),
            reason_codes=tuple(reason_codes),
        )

    async def infer_async(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        objective: str,
        tasks: Sequence[Mapping[str, Any]],
        success_criteria: Sequence[str] = (),
        constraints: Sequence[str] = (),
        requested_requirements: Sequence[Any] = (),
        descriptors: Sequence[CapabilityDescriptor] = (),
    ) -> MissionCapabilityProfile:
        """Deterministic understanding plus optional bounded model inference.

        The model is consulted only when task metadata or explicit requirements
        leave the capability profile unresolved. If no model is configured, or
        the catalogue is unavailable, the deterministic profile is returned.
        """
        profile = self.infer(
            mission_id=mission_id,
            workspace_id=workspace_id,
            objective=objective,
            tasks=tasks,
            success_criteria=success_criteria,
            constraints=constraints,
            requested_requirements=requested_requirements,
        )
        registered_capabilities = {
            item.capability for item in descriptors if item.registered
        }
        if any(
            item.capability not in registered_capabilities
            for item in profile.requirements
        ):
            profile = replace(
                profile,
                reason_codes=tuple(
                    dict.fromkeys(
                        profile.reason_codes + ("capability_requirement_unregistered",)
                    )
                ),
            )

        if self.inference is None:
            if self._needs_inference(profile):
                # Make the fail-closed configuration state explicit to the
                # operator. An empty deterministic profile must never look
                # like a successful workforce match.
                profile = replace(
                    profile,
                    inference_provider="deterministic_fallback",
                    reason_codes=tuple(
                        dict.fromkeys(
                            profile.reason_codes + ("capability_inference_not_configured",)
                        )
                    ),
                )
            return self._apply_publishing_guard(profile)
        if not self._needs_inference(profile):
            return self._apply_publishing_guard(profile)
        if not descriptors:
            return self._apply_publishing_guard(
                replace(
                    profile,
                    reason_codes=tuple(
                        dict.fromkeys(
                            profile.reason_codes + ("capability_catalogue_unavailable",)
                        )
                    ),
                ),
            )
        request = CapabilityInferenceRequest(
            mission_id=profile.mission_id,
            workspace_id=profile.workspace_id,
            objective=profile.objective,
            tasks=tuple(tasks or ()),
            success_criteria=profile.success_criteria,
            constraints=profile.constraints,
            descriptors=tuple(descriptors),
            evidence_refs=profile.evidence_refs,
            existing_requirements=profile.requirements,
            content_publishing=detect_content_publishing(
                objective=profile.objective,
                tasks=tasks,
                success_criteria=profile.success_criteria,
                constraints=profile.constraints,
            ),
        )
        request = replace(request, evidence_refs=canonical_evidence_refs(request))
        try:
            result = await self.inference.infer(request)
        except Exception as exc:
            logger.warning("workforce capability inference failed closed: %s", type(exc).__name__)
            fallback = replace(
                profile,
                inference_provider="deterministic_fallback",
                reason_codes=tuple(
                    dict.fromkeys(profile.reason_codes + ("capability_inference_unavailable",))
                ),
            )
            return self._apply_publishing_guard(fallback)
        return self._apply_publishing_guard(self._merge_inference(profile, result))

    @staticmethod
    def _apply_publishing_guard(
        profile: MissionCapabilityProfile,
    ) -> MissionCapabilityProfile:
        """Enforce the Knowledge Base source contract for publishing missions.

        This guard is deterministic and applies even when no model is
        configured. It never silently substitutes external research: a
        forbidden capability becomes an explicit, non-registered proposed gap
        so the design is blocked or unsupported until an operator fixes the
        mission plan.
        """
        publishing = detect_content_publishing(
            objective=profile.objective,
            success_criteria=profile.success_criteria,
            constraints=profile.constraints,
            tasks=tuple(
                {"capability": item.capability} for item in profile.requirements
            ),
        )
        if not publishing:
            return profile
        requirements = {item.capability: item for item in profile.requirements}
        reasons = list(profile.reason_codes)
        changed = False
        for capability in list(requirements):
            if capability.startswith("proposed."):
                continue
            if not is_forbidden_research(capability=capability):
                continue
            original = requirements.pop(capability)
            proposed = f"proposed.{capability.replace('.', '_').replace(':', '_')}"
            requirements[proposed] = CapabilityRequirement(
                capability=proposed,
                necessity="required",
                rationale=(
                    "Publishing missions must use Knowledge Base retrieval, not "
                    "external or web research."
                ),
                confidence=original.confidence,
                evidence_refs=original.evidence_refs or (profile.evidence_refs[0],),
                task_ids=original.task_ids,
                risk_class=original.risk_class,
                side_effect_class="advisory_only",
                origin="policy",
            )
            reasons.append("publishing_internet_research_forbidden")
            changed = True

        knowledge_capability = "knowledge.retrieve_brand_material"
        if knowledge_capability not in requirements:
            proposed = "proposed.publishing_knowledge_base_retrieval"
            if proposed not in requirements:
                requirements[proposed] = CapabilityRequirement(
                    capability=proposed,
                    necessity="required",
                    rationale=(
                        "A publishing mission needs a task that retrieves source "
                        "material from the brand Knowledge Base."
                    ),
                    confidence=0.8,
                    evidence_refs=(profile.evidence_refs[0],),
                    risk_class="LOW",
                    side_effect_class="advisory_only",
                    origin="policy",
                )
                reasons.append("publishing_knowledge_base_task_required")
                changed = True

        if "content.draft_text" not in requirements:
            proposed = "proposed.publishing_content_draft"
            if proposed not in requirements:
                requirements[proposed] = CapabilityRequirement(
                    capability=proposed,
                    necessity="required",
                    rationale=(
                        "A publishing mission needs a content-drafting task after "
                        "Knowledge Base retrieval."
                    ),
                    confidence=0.8,
                    evidence_refs=(profile.evidence_refs[0],),
                    risk_class="LOW",
                    side_effect_class="advisory_only",
                    origin="policy",
                )
                reasons.append("publishing_content_draft_task_required")
                changed = True

        if not changed:
            return profile
        reasons = [
            code for code in reasons if code != "mission_capability_requirements_unresolved"
        ]
        evidence_refs = list(profile.evidence_refs)
        for item in requirements.values():
            evidence_refs.extend(item.evidence_refs)
        return replace(
            profile,
            requirements=tuple(requirements.values()),
            evidence_refs=tuple(dict.fromkeys(evidence_refs)),
            reason_codes=tuple(dict.fromkeys(reasons)),
        )

    @staticmethod
    def _needs_inference(profile: MissionCapabilityProfile) -> bool:
        unresolved = {
            "mission_capability_requirements_unresolved",
            "task_capability_metadata_incomplete",
            "capability_requirement_unregistered",
        }
        return any(code in unresolved for code in profile.reason_codes)

    @staticmethod
    def _merge_inference(
        profile: MissionCapabilityProfile,
        result: CapabilityInferenceResult,
    ) -> MissionCapabilityProfile:
        requirements: dict[str, CapabilityRequirement] = {
            item.capability: item for item in profile.requirements
        }
        for item in result.all_requirements:
            if item.capability in requirements:
                requirements[item.capability] = _merge_requirement(
                    requirements[item.capability], item
                )
            else:
                requirements[item.capability] = item

        reason_codes = list(profile.reason_codes)
        if requirements:
            reason_codes = [
                code for code in reason_codes if code != "mission_capability_requirements_unresolved"
            ]
        if any(item.necessity == "required" for item in requirements.values()):
            reason_codes = [
                code for code in reason_codes if code != "mission_has_no_required_capabilities"
            ]
        reason_codes.extend(result.reason_codes)

        evidence_refs = list(profile.evidence_refs)
        for item in requirements.values():
            evidence_refs.extend(item.evidence_refs)

        confidence = profile.confidence
        if result.used and requirements:
            confidence = min(1.0, max(profile.confidence, 0.65))

        return replace(
            profile,
            requirements=tuple(requirements.values()),
            confidence=confidence,
            evidence_refs=tuple(dict.fromkeys(evidence_refs)),
            reason_codes=tuple(dict.fromkeys(reason_codes)),
            inference_provider=result.provider,
            inference_model=result.model,
            inference_used=result.used,
        )


__all__ = ["MissionUnderstanding"]
