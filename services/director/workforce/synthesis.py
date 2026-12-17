"""Temporary specialist role synthesis from existing capabilities.

A synthesized role composes work for a mission from a capability that is
already registered, in scope and selectable. Synthesis never creates a tool,
skill, engine, permission or execution path. A mission that needs a capability
which does not exist receives an explicit gap instead of a fabricated role.
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .contracts import (
    CapabilityDescriptor,
    CapabilityGap,
    CapabilityMatch,
    CapabilityRequirement,
    MissionCapabilityProfile,
    RoleManifest,
    WorkforceContractError,
)


@dataclass(frozen=True)
class WorkforceLimits:
    max_roles: int = 8
    max_parallel_roles: int = 4
    max_roles_per_task: int = 3
    max_total_estimated_tokens: int = 12000
    default_role_tokens: int = 1500
    max_role_tokens: int = 3000
    default_role_seconds: int = 60

    def __post_init__(self) -> None:
        for name in (
            "max_roles", "max_parallel_roles", "max_roles_per_task",
            "max_total_estimated_tokens", "default_role_tokens",
            "max_role_tokens", "default_role_seconds",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise WorkforceContractError(f"workforce_limit_{name}_invalid")
        if self.max_parallel_roles > self.max_roles:
            raise WorkforceContractError("workforce_max_parallel_roles_exceeds_max_roles")
        if self.max_roles_per_task > self.max_roles:
            raise WorkforceContractError("workforce_max_roles_per_task_exceeds_max_roles")
        if self.default_role_tokens > self.max_role_tokens:
            raise WorkforceContractError("workforce_default_role_tokens_exceeds_max")
        if self.max_role_tokens > 3000:
            raise WorkforceContractError("workforce_max_role_tokens_exceeds_role_contract")
        if self.default_role_seconds > 3600:
            raise WorkforceContractError("workforce_default_role_seconds_exceeds_role_contract")


@dataclass(frozen=True)
class RoleSynthesisResult:
    roles: tuple[RoleManifest, ...]
    deferred_roles: tuple[RoleManifest, ...]
    reason_codes: tuple[str, ...]
    estimated_tokens: int


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _role_id(
    *, mission_id: str, task_id: str, engine_id: str, capability: str, salt: str = ""
) -> str:
    identity = f"{mission_id}|{task_id}|{engine_id}|{capability}|{salt}"
    return "role_" + _sha256(identity)[:20]


def _humanize(capability: str) -> str:
    words = capability.replace(":", " ").replace(".", " ").replace("_", " ").split()
    return " ".join(word.capitalize() for word in words if word) or "Specialist"


def _risk_max(left: str, right: str) -> str:
    order = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}
    return left if order.get(left, 0) >= order.get(right, 0) else right


class RoleSynthesizer:
    """Compose temporary roles from matched, already-registered capabilities."""

    def synthesize(
        self,
        *,
        profile: MissionCapabilityProfile,
        matches: Sequence[CapabilityMatch],
        gaps: Sequence[CapabilityGap],
        task_ids: Sequence[str],
        task_objectives: Mapping[str, str] | None = None,
        task_dependencies: Mapping[str, Sequence[str]] | None = None,
        limits: WorkforceLimits | None = None,
        existing_role_ids: Sequence[str] = (),
        role_identity_salt: str = "",
    ) -> RoleSynthesisResult:
        limits = limits or WorkforceLimits()
        if not isinstance(profile, MissionCapabilityProfile):
            raise WorkforceContractError("synthesis_profile_invalid")
        ordered_tasks = tuple(dict.fromkeys(str(item).strip() for item in task_ids if str(item).strip()))
        if not ordered_tasks:
            raise WorkforceContractError("synthesis_requires_mission_tasks")
        task_order = {task_id: index for index, task_id in enumerate(ordered_tasks)}
        matches_by_capability = {item.capability: item for item in matches}
        objectives = dict(task_objectives or {})
        dependencies = {
            str(key): tuple(str(value) for value in values)
            for key, values in (task_dependencies or {}).items()
        }
        existing = set(existing_role_ids)

        roles: list[RoleManifest] = []
        seen_roles: set[str] = set()
        reason_codes: list[str] = []
        for requirement in profile.requirements:
            match = matches_by_capability.get(requirement.capability)
            if match is None or match.support != "full":
                reason_codes.append(f"role_not_synthesized:{requirement.capability}")
                continue
            descriptor = match.best_descriptor
            if descriptor is None or not descriptor.selectable:
                reason_codes.append(f"role_descriptor_not_selectable:{requirement.capability}")
                continue
            task_id = self._task_for_requirement(requirement, ordered_tasks)
            if task_id is None:
                reason_codes.append(f"role_task_unavailable:{requirement.capability}")
                continue
            role = self._build_role(
                profile=profile,
                requirement=requirement,
                descriptor=descriptor,
                match=match,
                task_id=task_id,
                objective=objectives.get(task_id) or profile.objective,
                dependencies=dependencies.get(task_id, ()),
                limits=limits,
                priority=max(0, 100 - task_order.get(task_id, 0) * 10)
                + (10 if requirement.necessity == "required" else 0),
                role_identity_salt=role_identity_salt,
            )
            if role.role_id in seen_roles or role.role_id in existing:
                reason_codes.append(f"role_already_exists:{role.role_id}")
                continue
            seen_roles.add(role.role_id)
            roles.append(role)

        if gaps:
            for gap in gaps:
                if gap.blocking:
                    reason_codes.append(f"blocking_gap:{gap.capability}:{gap.kind}")

        selected, deferred, budget_reason = self._allocate(roles, limits)
        reason_codes.extend(budget_reason)
        return RoleSynthesisResult(
            roles=tuple(selected),
            deferred_roles=tuple(deferred),
            reason_codes=tuple(dict.fromkeys(reason_codes)),
            estimated_tokens=sum(item.estimated_tokens for item in selected),
        )

    @staticmethod
    def _task_for_requirement(
        requirement: CapabilityRequirement, ordered_tasks: Sequence[str]
    ) -> str | None:
        if requirement.task_ids:
            for task_id in requirement.task_ids:
                if task_id in ordered_tasks:
                    return task_id
        return ordered_tasks[0] if ordered_tasks else None

    @staticmethod
    def _build_role(
        *,
        profile: MissionCapabilityProfile,
        requirement: CapabilityRequirement,
        descriptor: CapabilityDescriptor,
        match: CapabilityMatch,
        task_id: str,
        objective: str,
        dependencies: Sequence[str],
        limits: WorkforceLimits,
        priority: int,
        role_identity_salt: str,
    ) -> RoleManifest:
        estimated_tokens = min(
            limits.max_role_tokens,
            max(100, int(limits.default_role_tokens)),
        )
        allowed_tools = (
            tuple(requirement.requested_tools)
            if requirement.requested_tools
            else ()
        )
        risk_class = _risk_max(requirement.risk_class, descriptor.risk_class)
        role_id = _role_id(
            mission_id=profile.mission_id,
            task_id=task_id,
            engine_id=descriptor.engine_id,
            capability=requirement.capability,
            salt=role_identity_salt,
        )
        label = _humanize(requirement.capability)
        return RoleManifest(
            role_id=role_id,
            mission_id=profile.mission_id,
            workspace_id=profile.workspace_id,
            scope_type=profile.scope_type,
            task_id=task_id,
            name=f"{label} specialist",
            objective=f"Supply evidence for {requirement.capability} on task {task_id}: {objective[:800]}",
            responsibilities=(
                f"Perform {requirement.capability} analysis for task {task_id}",
                "Return bounded findings, evidence references, limitations and unresolved questions",
                "Do not approve tasks, publish content, change credentials, or perform external actions",
            ),
            primary_capability=requirement.capability,
            required_capabilities=(requirement.capability,),
            engine_id=descriptor.engine_id,
            input_contract="kdo.director.mission-task-context.v1",
            output_contract="kdo.director.engine-contribution.v1",
            dependencies=tuple(str(item) for item in dependencies),
            estimated_tokens=estimated_tokens,
            max_seconds=limits.default_role_seconds,
            risk_class=risk_class,
            side_effect_class="advisory_only",
            allowed_tools=allowed_tools,
            authority_scope="advisory",
            trust_identity=descriptor.engine_id,
            evidence_refs=tuple(
                dict.fromkeys(list(requirement.evidence_refs) + list(descriptor.evidence_refs))
            ),
            confidence=min(requirement.confidence, match.confidence),
            priority=priority,
        )

    @staticmethod
    def _allocate(
        roles: Sequence[RoleManifest], limits: WorkforceLimits
    ) -> tuple[list[RoleManifest], list[RoleManifest], tuple[str, ...]]:
        ordered = sorted(
            roles,
            key=lambda item: (-item.priority, item.task_id, item.engine_id, item.primary_capability),
        )
        selected: list[RoleManifest] = []
        deferred: list[RoleManifest] = []
        per_task: dict[str, int] = {}
        tokens = 0
        reason_codes: list[str] = []
        for role in ordered:
            if len(selected) >= limits.max_roles:
                deferred.append(role)
                reason_codes.append("capacity_deferred:max_roles")
                continue
            if per_task.get(role.task_id, 0) >= limits.max_roles_per_task:
                deferred.append(role)
                reason_codes.append("capacity_deferred:max_roles_per_task")
                continue
            if tokens + role.estimated_tokens > limits.max_total_estimated_tokens:
                deferred.append(role)
                reason_codes.append("capacity_deferred:max_total_estimated_tokens")
                continue
            selected.append(role)
            per_task[role.task_id] = per_task.get(role.task_id, 0) + 1
            tokens += role.estimated_tokens
        return selected, deferred, tuple(dict.fromkeys(reason_codes))


__all__ = ["RoleSynthesisResult", "RoleSynthesizer", "WorkforceLimits"]
