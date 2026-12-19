"""Operator-facing diagnostics for an adaptive workforce design.

The design envelope already carries the machine-readable cause in
``reason_codes``. Operators see a panel, not a payload, so an empty design
reads as "not working" with no explanation. This module turns the existing
reason codes into a cause and a next action, without inventing state and
without granting anything.

Diagnostics are derived, never authoritative: they explain a decision the
coordinator already made. They cannot add a role, clear a gap, or change
``validation.allowed``.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .contracts import MissionCapabilityProfile, WorkforceDesign, WorkforceValidation

SCHEMA_VERSION = "kdo.director.workforce-diagnostics.v1"


@dataclass(frozen=True)
class ReasonGuidance:
    explanation: str
    next_action: str
    blocking: bool = True


REASON_GUIDANCE: Mapping[str, ReasonGuidance] = {
    "capability_inference_not_configured": ReasonGuidance(
        explanation=(
            "Model capability inference is disabled, so only capability metadata "
            "already declared on the mission tasks could be read."
        ),
        next_action=(
            "Enable KDO_DIRECTOR_WORKFORCE_MODEL_INFERENCE_ENABLED with a workspace "
            "allowlist, or declare the required capabilities on the tasks."
        ),
    ),
    "task_capability_metadata_incomplete": ReasonGuidance(
        explanation=(
            "One or more mission tasks carry no capability metadata, so the "
            "deterministic designer cannot tell what expertise they need. Tasks "
            "only receive a capability when they are assigned, which happens after "
            "this design step."
        ),
        next_action=(
            "Enable bounded capability inference, or declare the capability when "
            "the task is created."
        ),
    ),
    "mission_capability_requirements_unresolved": ReasonGuidance(
        explanation="No required capability could be resolved for this mission.",
        next_action="Declare the required capabilities, or enable capability inference.",
    ),
    "mission_has_no_required_capabilities": ReasonGuidance(
        explanation=(
            "Requirements were declared but none are marked required, so no role is "
            "designed and the model is never consulted."
        ),
        next_action="Mark at least one requirement as required if the mission needs a role.",
    ),
    "capability_catalogue_unavailable": ReasonGuidance(
        explanation=(
            "No registered adapter declares a capability, so there is no canonical "
            "capability to design or infer from."
        ),
        next_action=(
            "Register an adapter with declared capabilities for this workspace, then "
            "re-run design."
        ),
    ),
    "capability_requirement_unregistered": ReasonGuidance(
        explanation="A required capability has no registered adapter that provides it.",
        next_action="Register a capability provider, or remove the requirement.",
    ),
    "workspace_not_enabled": ReasonGuidance(
        explanation=(
            "Capability inference is enabled but this workspace is not in the "
            "allowlist, so inference fails closed."
        ),
        next_action="Add this workspace id to the model inference workspace allowlist.",
    ),
    "gateway_unavailable": ReasonGuidance(
        explanation="The internal model gateway could not be reached, so inference fell back.",
        next_action="Check provider configuration and retry; the design remains advisory.",
    ),
    "gateway_timeout": ReasonGuidance(
        explanation="The model gateway timed out, so inference fell back.",
        next_action="Retry design; a provider fallback is not a verified design.",
    ),
    "mission_tasks_unavailable": ReasonGuidance(
        explanation="The mission has no tasks to derive expertise from.",
        next_action="Admit the mission tasks before designing a workforce.",
    ),
}

_UNMAPPED = ReasonGuidance(
    explanation="The platform reported a reason this build does not explain yet.",
    next_action="Inspect the design payload and the coordinator logs for this reason code.",
)


def _ordered_codes(sources: Iterable[Sequence[str]]) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for source in sources:
        for code in source or ():
            text = str(code or "").strip()
            if text:
                seen.setdefault(text, None)
    return tuple(seen)


def design_diagnostics(
    *,
    profile: MissionCapabilityProfile,
    design: WorkforceDesign,
    validation: WorkforceValidation,
) -> dict[str, Any]:
    """Explain why a design has the shape it has. Pure and advisory."""

    codes = _ordered_codes(
        (
            profile.reason_codes,
            design.reason_codes,
            validation.reason_codes,
        )
    )
    causes = []
    for code in codes:
        guidance = REASON_GUIDANCE.get(code, _UNMAPPED)
        causes.append(
            {
                "reason_code": code,
                "explanation": guidance.explanation,
                "next_action": guidance.next_action,
                "blocking": guidance.blocking,
            }
        )

    blocking_codes = [item["reason_code"] for item in causes if item["blocking"]]
    blocked = validation.allowed is False or bool(blocking_codes)

    return {
        "status": design.status,
        "blocked": blocked,
        "blocked_reason": blocking_codes[0] if blocking_codes else "",
        "blocking_reason_codes": blocking_codes,
        "role_count": len(design.roles),
        "deferred_role_count": len(design.deferred_roles),
        "gap_count": len(design.gaps),
        "blocking_gap_count": len(design.blocking_gaps),
        "inference": {
            "provider": profile.inference_provider,
            "model": profile.inference_model,
            "used": profile.inference_used,
        },
        "reason_codes": list(codes),
        "causes": causes,
        "next_actions": [item["next_action"] for item in causes if item["blocking"]],
        "authority": "advisory_only",
        "execution_authority_granted": False,
        "execution_started": False,
        "schema_version": SCHEMA_VERSION,
    }
