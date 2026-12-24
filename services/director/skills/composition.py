"""Dependency-aware skill planning for an admitted Director mission.

The planner turns capability requirements into a bounded DAG of skill steps. It
discovers only ACTIVE, trusted, version-compatible skills and never fabricates a
capability. When nothing fits it returns a structured ``SkillGap`` with a
proposal. It does not execute anything.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .contracts import (
    GAP_DEADLINE_EXCEEDED,
    GAP_DEPENDENCY_CYCLE,
    GAP_DEPENDENCY_MISSING,
    GAP_NO_ACTIVE_SKILL,
    GAP_SIDE_EFFECT_NOT_EXECUTABLE,
    GAP_SKILL_DISABLED,
    PLAN_BLOCKED,
    PLAN_PARTIAL,
    PLAN_READY,
    PLAN_UNSUPPORTED,
    SkillConstraints,
    SkillGap,
    SkillGapProposal,
    SkillManifest,
    SkillPlan,
    SkillPlanStep,
    SkillRequirement,
    version_tuple,
)
from .registry import SkillRegistry

_UNSUPPORTED_GAP_KINDS = frozenset({GAP_NO_ACTIVE_SKILL, GAP_SKILL_DISABLED, "skill_untrusted", "skill_version_incompatible"})
_INJECTABLE_INPUTS = frozenset({"content", "summary", "source_material", "topic", "brief"})


class SkillPlanningError(ValueError):
    """A plan request was malformed."""


@dataclass(frozen=True)
class SkillPlanRequest:
    mission_id: str
    workspace_id: str
    requirements: tuple[SkillRequirement, ...]
    constraints: SkillConstraints = field(default_factory=SkillConstraints)
    budget_seconds: float = 120.0
    objective: str = ""
    task_dependencies: Mapping[str, Sequence[str]] = field(default_factory=dict)
    available_engines: frozenset[str] | None = None
    expand_skill_dependencies: bool = True

    def __post_init__(self) -> None:
        for name in ("mission_id", "workspace_id"):
            if not str(getattr(self, name) or "").strip():
                raise SkillPlanningError(f"skill_plan_{name}_required")
        if not isinstance(self.requirements, tuple) or not self.requirements:
            raise SkillPlanningError("skill_plan_requirements_required")
        if any(not isinstance(item, SkillRequirement) for item in self.requirements):
            raise SkillPlanningError("skill_plan_requirement_invalid")
        if not isinstance(self.constraints, SkillConstraints):
            raise SkillPlanningError("skill_plan_constraints_invalid")
        if not isinstance(self.expand_skill_dependencies, bool):
            raise SkillPlanningError("skill_plan_expand_dependencies_invalid")
        try:
            budget = float(self.budget_seconds)
        except (TypeError, ValueError):
            raise SkillPlanningError("skill_plan_budget_invalid") from None
        if budget <= 0:
            raise SkillPlanningError("skill_plan_budget_invalid")
        object.__setattr__(self, "budget_seconds", budget)
        deps = dict(self.task_dependencies or {})
        normalized: dict[str, tuple[str, ...]] = {}
        for key, value in deps.items():
            normalized[str(key)] = tuple(str(item) for item in (value or ()) if str(item).strip())
        object.__setattr__(self, "task_dependencies", normalized)
        if self.available_engines is not None:
            object.__setattr__(self, "available_engines", frozenset(str(item) for item in self.available_engines))


def _stable(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _plan_id(request: SkillPlanRequest, registry: SkillRegistry, manifests: Sequence[SkillManifest]) -> str:
    payload = {
        "mission_id": request.mission_id,
        "workspace_id": request.workspace_id,
        "catalogue": registry.catalogue_fingerprint(request.workspace_id),
        "constraints": request.constraints.to_operator_view(),
        "budget_seconds": request.budget_seconds,
        "expand_skill_dependencies": request.expand_skill_dependencies,
        "requirements": [
            {
                "capability": item.capability,
                "necessity": item.necessity,
                "task_id": item.task_id,
                "inputs": dict(item.inputs),
            }
            for item in request.requirements
        ],
        "skills": sorted(f"{item.skill_id}@{item.version}" for item in manifests),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return "skillplan_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _agent_id(mission_id: str, manifest: SkillManifest, task_id: str) -> str:
    return "agent_" + _stable(f"{mission_id}|{manifest.skill_id}@{manifest.version}|{task_id}")[:16]


def _merge_inputs(target: dict[str, Any], incoming: Mapping[str, Any]) -> None:
    for key, value in incoming.items():
        if key not in target or target[key] in (None, "", [], {}):
            target[key] = value


def _missing_required_inputs(
    manifest: SkillManifest,
    inputs: Mapping[str, Any],
    *,
    has_dependencies: bool,
) -> tuple[str, ...]:
    missing: list[str] = []
    for field in manifest.inputs.fields:
        if not field.required:
            continue
        value = inputs.get(field.name)
        present = value is not None and (not isinstance(value, str) or value.strip())
        if present:
            continue
        if has_dependencies and field.name in _INJECTABLE_INPUTS:
            continue
        missing.append(field.name)
    return tuple(missing)


def _gap(
    capability: str,
    *,
    kind: str,
    reason: str,
    blocking: bool,
    task_id: str = "",
    next_steps: Sequence[str] = (),
) -> SkillGap:
    return SkillGap(
        capability=capability,
        kind=kind,
        blocking=blocking,
        reason_codes=(reason,),
        proposal=SkillGapProposal(
            capability=capability,
            safe_next_steps=tuple(next_steps) or (
                "Inspect the capability proposal; register a real bound skill or hold the mission.",
                "Do not invent a tool, permission or publishing path.",
            ),
        ),
        task_id=task_id,
    )


def _topological_groups(steps: Sequence[SkillPlanStep]) -> tuple[tuple[str, ...], ...]:
    by_id = {step.step_id: step for step in steps}
    indegree = {step.step_id: len(set(step.depends_on)) for step in steps}
    dependents: dict[str, list[str]] = {step.step_id: [] for step in steps}
    for step in steps:
        for dependency in set(step.depends_on):
            if dependency in dependents:
                dependents[dependency].append(step.step_id)
    ready = sorted(step_id for step_id, count in indegree.items() if count == 0)
    groups: list[tuple[str, ...]] = []
    seen = 0
    while ready:
        groups.append(tuple(ready))
        seen += len(ready)
        next_ready: list[str] = []
        for step_id in ready:
            for dependent in dependents[step_id]:
                indegree[dependent] -= 1
                if indegree[dependent] == 0:
                    next_ready.append(dependent)
        ready = sorted(set(next_ready))
    if seen != len(steps):
        raise SkillPlanningError(GAP_DEPENDENCY_CYCLE)
    return tuple(groups)


def _partition(groups: Sequence[Sequence[str]], max_parallel: int) -> tuple[tuple[str, ...], ...]:
    partitioned: list[tuple[str, ...]] = []
    for group in groups:
        items = list(group)
        for start in range(0, len(items), max_parallel):
            partitioned.append(tuple(items[start : start + max_parallel]))
    return tuple(partitioned)


def _critical_path(steps: Sequence[SkillPlanStep], groups: Sequence[Sequence[str]]) -> float:
    by_id = {step.step_id: step for step in steps}
    distance: dict[str, float] = {}
    for group in groups:
        for step_id in group:
            step = by_id[step_id]
            base = max((distance.get(dep, 0.0) for dep in step.depends_on), default=0.0)
            distance[step_id] = base + float(step.timeout_seconds)
    return round(max(distance.values(), default=0.0), 6)


class SkillPlanner:
    """Compose a capability DAG from the registry without executing it."""

    def __init__(self, registry: SkillRegistry, *, runtime_version: str | None = None) -> None:
        if not isinstance(registry, SkillRegistry):
            raise SkillPlanningError("skill_planner_registry_invalid")
        self.registry = registry
        self.runtime_version = runtime_version or registry.runtime_version

    def plan(self, request: SkillPlanRequest) -> SkillPlan:
        if not isinstance(request, SkillPlanRequest):
            raise SkillPlanningError("skill_plan_request_invalid")
        constraints = request.constraints
        gaps: list[SkillGap] = []
        selected: dict[tuple[str, str], SkillManifest] = {}
        inputs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        task_by_key: dict[tuple[str, str], str] = {}
        requirement_by_key: dict[tuple[str, str], SkillRequirement] = {}
        selection_reason: dict[tuple[str, str], str] = {}
        fallback_by_key: dict[tuple[str, str], str] = {}

        def add_manifest(
            manifest: SkillManifest,
            requirement: SkillRequirement,
            *,
            reason: str,
            fallback: str = "",
        ) -> None:
            key = manifest.key
            selected.setdefault(key, manifest)
            merged = inputs_by_key.setdefault(key, {})
            _merge_inputs(merged, requirement.inputs)
            task_by_key.setdefault(key, requirement.task_id)
            requirement_by_key.setdefault(key, requirement)
            selection_reason.setdefault(key, reason)
            if fallback:
                fallback_by_key.setdefault(key, fallback)

        # 1. Resolve each explicit requirement.
        for requirement in request.requirements:
            resolution = self.registry.resolve(
                requirement,
                request.workspace_id,
                constraints=constraints,
                available_engines=request.available_engines,
                runtime_version=self.runtime_version,
            )
            if resolution.selected is not None:
                add_manifest(
                    resolution.selected,
                    requirement,
                    reason=(
                        f"selected ACTIVE {resolution.selected.trust_level} skill "
                        f"{resolution.selected.skill_id}@{resolution.selected.version}"
                    ),
                    fallback=resolution.fallback.skill_id if resolution.fallback else "",
                )
                continue
            if resolution.gap is not None:
                gaps.append(resolution.gap)

        # 2. Add declared skill dependencies (requires_skills), propagating
        #    the parent's inputs so a brand-scoped requirement can satisfy a
        #    Knowledge Base dependency without the caller repeating it.
        #    A live worker wave sets ``expand_skill_dependencies=False`` because
        #    every dependency is already a persisted task with its own agent;
        #    re-expanding it here would fabricate an unspawned step.
        queue = list(selected.values()) if request.expand_skill_dependencies else []
        while queue:
            manifest = queue.pop(0)
            parent_requirement = requirement_by_key[manifest.key]
            parent_inputs = inputs_by_key[manifest.key]
            for reference in manifest.requires_skills:
                dependency = self.registry.resolve_reference(
                    reference,
                    request.workspace_id,
                    constraints=constraints,
                    available_engines=request.available_engines,
                    runtime_version=self.runtime_version,
                )
                if dependency is None:
                    gaps.append(
                        _gap(
                            manifest.capability,
                            kind=GAP_DEPENDENCY_MISSING,
                            reason=f"skill_dependency_unresolved:{reference}",
                            blocking=parent_requirement.blocking,
                            task_id=parent_requirement.task_id,
                            next_steps=(
                                f"Register an ACTIVE skill matching {reference}.",
                                "Re-plan after the dependency is validated; do not substitute an unbound tool.",
                            ),
                        )
                    )
                    continue
                if dependency.key in selected:
                    _merge_inputs(inputs_by_key[dependency.key], parent_inputs)
                    continue
                dependency_inputs = {
                    field.name: parent_inputs[field.name]
                    for field in dependency.inputs.fields
                    if field.name in parent_inputs
                }
                dependency_requirement = SkillRequirement(
                    capability=dependency.capability,
                    necessity=parent_requirement.necessity,
                    task_id=parent_requirement.task_id,
                    objective=parent_requirement.objective,
                    inputs=dependency_inputs,
                    evidence_refs=parent_requirement.evidence_refs,
                    origin="skill_dependency",
                )
                add_manifest(
                    dependency,
                    dependency_requirement,
                    reason=f"declared dependency of {manifest.skill_id}@{manifest.version}",
                )
                queue.append(dependency)

        # 3. Build steps.
        steps: list[SkillPlanStep] = []
        for key, manifest in selected.items():
            requirement = requirement_by_key[key]
            inputs = dict(inputs_by_key.get(key, {}))
            selected_producers = {
                artifact
                for item in selected.values()
                for artifact in item.produces_artifacts
            }
            has_dependencies = bool(
                (request.expand_skill_dependencies and manifest.requires_skills)
                or (set(manifest.consumes_artifacts) & selected_producers)
            )
            missing = _missing_required_inputs(manifest, inputs, has_dependencies=has_dependencies)
            if missing:
                gaps.append(
                    _gap(
                        manifest.capability,
                        kind=GAP_DEPENDENCY_MISSING,
                        reason="required_input_unavailable:" + ",".join(missing),
                        blocking=requirement.blocking,
                        task_id=requirement.task_id,
                        next_steps=(
                            "Supply the required input from the admitted task or a producer step.",
                            "Do not fabricate the missing field.",
                        ),
                    )
                )
                continue
            if manifest.requires_governed_handoff and not constraints.permits(manifest):
                gaps.append(
                    _gap(
                        manifest.capability,
                        kind=GAP_SIDE_EFFECT_NOT_EXECUTABLE,
                        reason="governed_handoff_excluded_by_constraints",
                        blocking=requirement.blocking,
                        task_id=requirement.task_id,
                        next_steps=(
                            "Publishing is a governed handoff, not a skill execution step.",
                            "Use the existing publish handoff route and approval policy.",
                        ),
                    )
                )
                continue
            step_id = "step_" + _stable(f"{key[0]}@{key[1]}|{requirement.task_id}|{request.mission_id}")[:16]
            steps.append(
                SkillPlanStep(
                    step_id=step_id,
                    skill_id=manifest.skill_id,
                    skill_version=manifest.version,
                    engine_id=manifest.binding.engine_id,
                    capability=manifest.capability,
                    adapter_kind=manifest.binding.adapter_kind,
                    side_effect_class=manifest.side_effect_class,
                    advisory_only=manifest.advisory_only,
                    role=manifest.name,
                    task_id=requirement.task_id,
                    depends_on=(),
                    inputs=inputs,
                    consumes=manifest.consumes_artifacts,
                    produces=manifest.produces_artifacts,
                    expected_evidence=manifest.expected_evidence,
                    timeout_seconds=float(manifest.timeout_seconds),
                    agent_id=_agent_id(request.mission_id, manifest, requirement.task_id),
                    parallel_group=0,
                    selection_reason=selection_reason.get(key, ""),
                    fallback_skill_id=fallback_by_key.get(key, ""),
                )
            )

        by_manifest = {step.skill_id + "@" + step.skill_version: step for step in steps}
        dependencies: dict[str, set[str]] = {step.step_id: set() for step in steps}

        # 4. Declared dependency edges.
        for key, manifest in selected.items():
            step = by_manifest.get(f"{manifest.skill_id}@{manifest.version}")
            if step is None:
                continue
            for reference in manifest.requires_skills:
                dependency = self.registry.resolve_reference(
                    reference,
                    request.workspace_id,
                    constraints=constraints,
                    available_engines=request.available_engines,
                    runtime_version=self.runtime_version,
                )
                if dependency is None:
                    continue
                dependency_step = by_manifest.get(f"{dependency.skill_id}@{dependency.version}")
                if dependency_step is not None:
                    dependencies[step.step_id].add(dependency_step.step_id)

        # 5. Artifact edges. The first producer wins deterministically.
        producers: dict[str, str] = {}
        for step in sorted(steps, key=lambda item: item.step_id):
            for artifact in step.produces:
                producers.setdefault(artifact, step.step_id)
        for step in steps:
            for artifact in step.consumes:
                producer = producers.get(artifact)
                if producer and producer != step.step_id:
                    dependencies[step.step_id].add(producer)

        # 6. Task dependency edges.
        task_to_steps: dict[str, list[str]] = {}
        for step in steps:
            if step.task_id:
                task_to_steps.setdefault(step.task_id, []).append(step.step_id)
        for step in steps:
            for dependency_task in request.task_dependencies.get(step.task_id, ()):
                for dependency_step in task_to_steps.get(dependency_task, ()):  # type: ignore[arg-type]
                    if dependency_step != step.step_id:
                        dependencies[step.step_id].add(dependency_step)

        steps = [
            SkillPlanStep(
                step_id=step.step_id,
                skill_id=step.skill_id,
                skill_version=step.skill_version,
                engine_id=step.engine_id,
                capability=step.capability,
                adapter_kind=step.adapter_kind,
                side_effect_class=step.side_effect_class,
                advisory_only=step.advisory_only,
                role=step.role,
                task_id=step.task_id,
                depends_on=tuple(sorted(dependencies[step.step_id])),
                inputs=step.inputs,
                consumes=step.consumes,
                produces=step.produces,
                expected_evidence=step.expected_evidence,
                timeout_seconds=step.timeout_seconds,
                agent_id=step.agent_id,
                parallel_group=step.parallel_group,
                selection_reason=step.selection_reason,
                fallback_skill_id=step.fallback_skill_id,
            )
            for step in steps
        ]

        # 7. Ordering, parallelism, critical path.
        order: tuple[tuple[str, ...], ...] = ()
        critical = 0.0
        if steps:
            try:
                groups = _topological_groups(steps)
            except SkillPlanningError:
                gaps.append(
                    _gap(
                        next(iter(selected.values())).capability,
                        kind=GAP_DEPENDENCY_CYCLE,
                        reason="skill_dependency_cycle",
                        blocking=True,
                    )
                )
                groups = ()
            if groups:
                order = _partition(groups, constraints.max_parallel)
                critical = _critical_path(steps, groups)
                group_index = {step_id: index for index, group in enumerate(order) for step_id in group}
                steps = [
                    SkillPlanStep(
                        step_id=step.step_id,
                        skill_id=step.skill_id,
                        skill_version=step.skill_version,
                        engine_id=step.engine_id,
                        capability=step.capability,
                        adapter_kind=step.adapter_kind,
                        side_effect_class=step.side_effect_class,
                        advisory_only=step.advisory_only,
                        role=step.role,
                        task_id=step.task_id,
                        depends_on=step.depends_on,
                        inputs=step.inputs,
                        consumes=step.consumes,
                        produces=step.produces,
                        expected_evidence=step.expected_evidence,
                        timeout_seconds=step.timeout_seconds,
                        agent_id=step.agent_id,
                        parallel_group=group_index[step.step_id],
                        selection_reason=step.selection_reason,
                        fallback_skill_id=step.fallback_skill_id,
                    )
                    for step in steps
                ]
            else:
                # The plan is BLOCKED by a cycle. Keep the steps visible for
                # inspection in one non-executable group; order must still
                # account for every step exactly once.
                order = (tuple(sorted(step.step_id for step in steps)),)

        if steps and critical > request.budget_seconds + 1e-9:
            gaps.append(
                _gap(
                    steps[0].capability,
                    kind=GAP_DEADLINE_EXCEEDED,
                    reason=f"critical_path_{critical:g}s_exceeds_budget_{request.budget_seconds:g}s",
                    blocking=True,
                    next_steps=(
                        "Extend the mission budget or reduce the required capability chain.",
                        "Do not silently truncate an adapter timeout; that creates outcome_unknown.",
                    ),
                )
            )

        blocking = tuple(item for item in gaps if item.blocking)
        if blocking and not steps:
            status = PLAN_UNSUPPORTED if all(item.kind in _UNSUPPORTED_GAP_KINDS for item in blocking) else PLAN_BLOCKED
        elif blocking:
            status = PLAN_BLOCKED
        elif not steps:
            status = PLAN_BLOCKED
        elif any(not item.blocking for item in gaps):
            status = PLAN_PARTIAL
        else:
            status = PLAN_READY

        reason_codes = tuple(
            dict.fromkeys(
                [reason for reason in selection_reason.values() if reason]
                + [code for gap in gaps for code in gap.reason_codes]
                + ([status.lower()] if status else [])
            )
        )
        manifests = tuple(selected[key] for key in sorted(selected, key=lambda item: (item[0], version_tuple(item[1]))))
        return SkillPlan(
            plan_id=_plan_id(request, self.registry, manifests),
            mission_id=request.mission_id,
            workspace_id=request.workspace_id,
            status=status,
            steps=tuple(sorted(steps, key=lambda item: (item.parallel_group, item.step_id))),
            order=order,
            gaps=tuple(gaps),
            constraints=constraints,
            budget_seconds=request.budget_seconds,
            critical_path_seconds=critical,
            deadline_within_budget=critical <= request.budget_seconds + 1e-9,
            catalogue_fingerprint=self.registry.catalogue_fingerprint(request.workspace_id),
            reason_codes=reason_codes,
        )


__all__ = ["SkillPlanRequest", "SkillPlanner", "SkillPlanningError"]
