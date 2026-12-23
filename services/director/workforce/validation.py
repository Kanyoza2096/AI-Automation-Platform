"""Pre-spawn validation for an adaptive workforce design.

Validation is deliberately separate from design. A design describes what the
Director believes the mission needs. Validation answers whether the existing
registry, workspace policy, trust identity, budget and advisory authority allow
the proposed roles to be registered. It never spawns an agent, grants a tool,
mints an approval, or bypasses the runtime's own authorization checks.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from .catalogue import CapabilityCatalogue, CataloguePolicy
from .contracts import (
    RoleManifest,
    RoleValidation,
    WorkforceContractError,
    WorkforceDesign,
    WorkforceValidation,
)


class WorkforceAdmissionDenied(PermissionError):
    """A workforce design cannot cross the pre-spawn validation boundary."""

    def __init__(self, reason: str, validation: WorkforceValidation | None = None) -> None:
        super().__init__(reason)
        self.reason = str(reason)
        self.validation = validation


@dataclass(frozen=True)
class WorkforceAdmissionContext:
    mission_id: str
    scope_type: str
    workspace_id: str | None
    actor_id: str
    identity_verified: bool
    policy: CataloguePolicy | None = None
    platform_authorized: bool = False
    budget_max_tokens: int | None = None
    budget_tokens_used: int = 0
    budget_exhausted: bool = False
    existing_agent_count: int = 0
    active_agent_count: int = 0
    existing_estimated_tokens: int = 0
    max_total_agents: int = 8
    max_parallel_agents: int = 4
    max_agents_per_task: int = 3
    mission_task_ids: tuple[str, ...] = ()
    external_action_authority_granted: bool = False
    # Canonical per-task specialist pairs. When provided, a synthesized role may
    # only use an engine/capability pair the mission task itself authorises. A
    # workspace-wide policy grant never widens this boundary.
    allowed_pairs_by_task: Mapping[str, frozenset[tuple[str, str]]] | None = None

    def __post_init__(self) -> None:
        for name in ("mission_id", "actor_id"):
            if not str(getattr(self, name) or "").strip():
                raise WorkforceContractError(f"admission_{name}_required")
        if self.scope_type not in {"workspace", "platform"}:
            raise WorkforceContractError("admission_scope_type_invalid")
        if self.scope_type == "workspace" and not str(self.workspace_id or "").strip():
            raise WorkforceContractError("admission_workspace_id_required")
        if self.scope_type == "platform" and self.workspace_id is not None:
            raise WorkforceContractError("admission_platform_workspace_must_be_none")
        if not isinstance(self.identity_verified, bool):
            raise WorkforceContractError("admission_identity_verified_invalid")
        for name in (
            "budget_tokens_used", "existing_agent_count", "active_agent_count",
            "existing_estimated_tokens", "max_total_agents", "max_parallel_agents",
            "max_agents_per_task",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise WorkforceContractError(f"admission_{name}_invalid")
        if self.budget_max_tokens is not None and (
            isinstance(self.budget_max_tokens, bool)
            or not isinstance(self.budget_max_tokens, int)
            or self.budget_max_tokens < 1
        ):
            raise WorkforceContractError("admission_budget_max_tokens_invalid")
        if not isinstance(self.budget_exhausted, bool):
            raise WorkforceContractError("admission_budget_exhausted_invalid")
        if not isinstance(self.platform_authorized, bool):
            raise WorkforceContractError("admission_platform_authorized_invalid")
        if not isinstance(self.external_action_authority_granted, bool):
            raise WorkforceContractError("admission_external_action_authority_invalid")
        if self.external_action_authority_granted:
            raise WorkforceContractError("admission_cannot_assert_external_action_authority")
        if not isinstance(self.mission_task_ids, tuple):
            raise WorkforceContractError("admission_mission_task_ids_invalid")
        if self.allowed_pairs_by_task is not None:
            if not isinstance(self.allowed_pairs_by_task, Mapping):
                raise WorkforceContractError("admission_allowed_pairs_by_task_invalid")
            for task_id, pairs in self.allowed_pairs_by_task.items():
                if not str(task_id or "").strip():
                    raise WorkforceContractError("admission_allowed_pairs_by_task_invalid")
                if not isinstance(pairs, (frozenset, set, tuple, list)):
                    raise WorkforceContractError("admission_allowed_pairs_by_task_invalid")
                for pair in pairs:
                    if (
                        not isinstance(pair, (tuple, list))
                        or len(pair) != 2
                        or not str(pair[0] or "").strip()
                        or not str(pair[1] or "").strip()
                    ):
                        raise WorkforceContractError("admission_allowed_pairs_by_task_invalid")

    @property
    def remaining_tokens(self) -> int:
        if self.budget_max_tokens is None:
            return 0
        return max(
            0,
            self.budget_max_tokens
            - self.budget_tokens_used
            - self.existing_estimated_tokens,
        )


def validate_workforce(
    design: WorkforceDesign,
    *,
    context: WorkforceAdmissionContext,
    catalogue: CapabilityCatalogue,
) -> WorkforceValidation:
    if not isinstance(design, WorkforceDesign):
        raise WorkforceContractError("validation_design_invalid")
    if not isinstance(context, WorkforceAdmissionContext):
        raise WorkforceContractError("validation_context_invalid")
    if not isinstance(catalogue, CapabilityCatalogue):
        raise WorkforceContractError("validation_catalogue_invalid")

    global_reasons: list[str] = []
    if not context.identity_verified:
        global_reasons.append("actor_identity_unverified")
    if design.profile.mission_id != context.mission_id:
        global_reasons.append("mission_identity_mismatch")
    if design.profile.scope_type != context.scope_type:
        global_reasons.append("mission_scope_mismatch")
    if design.profile.workspace_id != context.workspace_id:
        global_reasons.append("workspace_boundary_mismatch")
    if design.advisory_only is not True or design.authority_granted is not False:
        global_reasons.append("design_authority_contract_invalid")
    if design.execution_requested is not False:
        global_reasons.append("design_requested_execution")
    if design.status in {"UNSUPPORTED", "BLOCKED", "NEEDS_REVIEW"}:
        global_reasons.append(f"design_not_admissible:{design.status.lower()}")
    if context.scope_type == "workspace":
        if context.policy is None:
            global_reasons.append("workspace_policy_missing")
        elif not context.policy.enabled:
            global_reasons.append("workspace_policy_disabled")
    elif not context.platform_authorized:
        global_reasons.append("platform_authority_missing")
    if context.budget_exhausted:
        global_reasons.append("mission_budget_exhausted")
    if not design.roles:
        global_reasons.append("no_validated_roles")

    remaining = context.remaining_tokens if context.budget_max_tokens is not None else None
    validated: list[RoleManifest] = []
    blocked: list[RoleValidation] = []
    used_tokens = 0
    per_task: dict[str, int] = {}
    for role in design.roles:
        checks, reasons = _validate_role(
            role,
            design=design,
            context=context,
            catalogue=catalogue,
            remaining_tokens=(
                None if remaining is None else max(0, remaining - used_tokens)
            ),
            existing_roles=len(validated),
            per_task=per_task,
        )
        allowed = all(checks.values())
        if allowed:
            validated.append(role)
            used_tokens += role.estimated_tokens
            per_task[role.task_id] = per_task.get(role.task_id, 0) + 1
        else:
            blocked.append(
                RoleValidation(
                    role_id=role.role_id,
                    allowed=False,
                    reason_codes=tuple(reasons),
                    checks=checks,
                    detail="; ".join(reasons),
                )
            )

    allowed = bool(validated) and not blocked and not global_reasons
    if allowed:
        status = "PARTIAL" if design.status == "PARTIAL" else "VALIDATED"
    else:
        status = "DENIED"
    if not global_reasons and blocked:
        global_reasons.append("role_validation_failed")
    reason_codes = tuple(
        dict.fromkeys(
            global_reasons
            + [reason for item in blocked for reason in item.reason_codes]
        )
    )
    return WorkforceValidation(
        allowed=allowed,
        status=status,
        validated_roles=tuple(validated),
        blocked_roles=tuple(blocked),
        reason_codes=reason_codes,
        budget_remaining_tokens=(
            max(0, (remaining or 0) - used_tokens) if remaining is not None else 0
        ),
    )


def _validate_role(
    role: RoleManifest,
    *,
    design: WorkforceDesign,
    context: WorkforceAdmissionContext,
    catalogue: CapabilityCatalogue,
    remaining_tokens: int | None,
    existing_roles: int,
    per_task: Mapping[str, int],
) -> tuple[dict[str, bool], list[str]]:
    reasons: list[str] = []
    checks: dict[str, bool] = {}

    def check(name: str, passed: bool, reason: str) -> None:
        checks[name] = bool(passed)
        if not passed:
            reasons.append(reason)

    check(
        "mission_identity",
        role.mission_id == context.mission_id and role.mission_id == design.profile.mission_id,
        "role_mission_identity_mismatch",
    )
    check(
        "scope_boundary",
        role.scope_type == context.scope_type and role.workspace_id == context.workspace_id,
        "role_scope_boundary_mismatch",
    )
    task_scope = set(context.mission_task_ids)
    check(
        "task_in_mission",
        role.task_id in task_scope if task_scope else True,
        "role_task_outside_mission",
    )
    check(
        "dependency_scope",
        all(dependency in task_scope for dependency in role.dependencies) if task_scope else True,
        "role_dependency_outside_mission",
    )
    check(
        "registry_capability",
        any(
            descriptor.engine_id == role.engine_id
            and descriptor.capability == role.primary_capability
            and descriptor.selectable
            for descriptor in catalogue.descriptors_for(role.primary_capability)
        ),
        "role_capability_not_registered",
    )
    policy_allowed = (
        context.policy.allows(role.engine_id, role.primary_capability)
        if context.scope_type == "workspace" and context.policy is not None
        else context.platform_authorized
    )
    check("workspace_policy", bool(policy_allowed), "role_not_authorized_by_workspace_policy")
    check(
        "trust_identity",
        bool(context.identity_verified)
        and role.trust_identity == role.engine_id
        and role.advisory_only is True
        and role.authority_granted is False,
        "role_trust_identity_invalid",
    )
    descriptor = next(
        (
            item
            for item in catalogue.descriptors_for(role.primary_capability)
            if item.engine_id == role.engine_id
        ),
        None,
    )
    check(
        "tool_availability",
        descriptor is not None
        and set(role.allowed_tools).issubset(set(descriptor.allowed_tools)),
        "role_tool_not_available",
    )
    check(
        "advisory_authority",
        role.authority_scope == "advisory"
        and role.side_effect_class == "advisory_only"
        and role.authority_granted is False,
        "role_authority_scope_invalid",
    )
    check(
        "budget",
        remaining_tokens is None or role.estimated_tokens <= remaining_tokens,
        "role_exceeds_remaining_budget",
    )
    check(
        "capacity_total",
        context.existing_agent_count + existing_roles < context.max_total_agents,
        "mission_agent_capacity_exhausted",
    )
    check(
        "capacity_per_task",
        per_task.get(role.task_id, 0) < context.max_agents_per_task,
        "task_agent_capacity_exhausted",
    )
    if context.allowed_pairs_by_task is not None:
        task_pairs = context.allowed_pairs_by_task.get(role.task_id)
        check(
            "task_specialist_scope",
            bool(task_pairs)
            and (role.engine_id, role.primary_capability) in task_pairs,
            "role_outside_task_specialist_scope",
        )
    return checks, reasons


__all__ = [
    "WorkforceAdmissionContext",
    "WorkforceAdmissionDenied",
    "validate_workforce",
]
