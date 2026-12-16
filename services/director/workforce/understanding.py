"""Deterministic mission understanding for the adaptive workforce.

The Director derives structured capability requirements from admitted mission
tasks, explicit operator hints and mission success criteria. It never invents a
capability identifier: a hint is either an explicit requirement supplied by an
authorized caller or a capability already attached to a mission task.
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import Any

from .contracts import (
    CapabilityRequirement,
    MissionCapabilityProfile,
    WorkforceContractError,
)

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
    )


def _normalize_requirement(value: Any, *, task_id: str | None = None) -> CapabilityRequirement:
    if isinstance(value, CapabilityRequirement):
        requirement = value
    elif isinstance(value, Mapping):
        payload = dict(value)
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
        )
    return requirement


class MissionUnderstanding:
    """Build a bounded, evidence-referenced capability profile for one mission."""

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


__all__ = ["MissionUnderstanding"]
