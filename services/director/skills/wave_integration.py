"""Bind a SkillPlan to the live bounded worker wave.

The planner can describe a dependency-aware capability DAG, but a plan that is
never consumed by the executor changes nothing. This module is the join between
the two:

* it resolves every persisted agent's task capability to a real ACTIVE skill
  bound to the exact native engine that agent is assigned to;
* it refuses to invent a step, engine or agent when no skill fits, and returns
  an explicit ``SkillWaveHold`` with the planner's ``SkillGap`` records;
* it orders the wave by the plan's dependency groups so a prerequisite runs
  before its dependants, while the existing ``run_spawned_wave`` remains the
  only executor, admission boundary and evidence writer.

Nothing here spawns an agent, grants execution authority or publishes. A
governed handoff step is never executable inside a wave; publication stays on
the existing Action Kernel / outbox path.
"""
from __future__ import annotations

import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .contracts import (
    ADAPTER_NATIVE,
    GAP_CONSTRAINT_VIOLATION,
    GAP_NO_ACTIVE_SKILL,
    GAP_SKILL_DISABLED,
    GAP_SKILL_UNTRUSTED,
    GAP_VERSION_INCOMPATIBLE,
    MAX_SKILL_WAVE_SECONDS,
    PLAN_PARTIAL,
    PLAN_READY,
    SKILL_WAVE_BUDGET_MARGIN_SECONDS,
    SkillConstraints,
    SkillGap,
    SkillPlan,
    SkillRequirement,
)
from .runtime_binding import WaveSkillExecutionGuard

SKILL_WAVE_SCHEMA = "kdo.director.skill-wave.v1"
SKILL_WAVE_INTEGRATION_FLAG = "KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED"

_UNSUPPORTED_GAP_KINDS = frozenset(
    {
        GAP_NO_ACTIVE_SKILL,
        GAP_SKILL_DISABLED,
        GAP_SKILL_UNTRUSTED,
        GAP_VERSION_INCOMPATIBLE,
        GAP_CONSTRAINT_VIOLATION,
    }
)


def skill_wave_integration_enabled() -> bool:
    """Opt-in rollout flag. Default off preserves the current worker path."""
    return str(os.getenv(SKILL_WAVE_INTEGRATION_FLAG, "")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class SkillWaveHold(Exception):
    """An explicit, operator-visible hold. Never a fabricated capability."""

    def __init__(
        self,
        reason: str,
        *,
        gaps: Sequence[SkillGap] = (),
        detail: str = "",
        task_id: str = "",
        plan: SkillPlan | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = str(reason or "skill_wave_hold")
        self.gaps = tuple(gaps)
        self.detail = str(detail or "")[:1000]
        self.task_id = str(task_id or "")[:128]
        self.plan = plan

    def to_operator_view(self) -> dict[str, Any]:
        reason_codes = [self.reason]
        for gap in self.gaps:
            reason_codes.extend(gap.reason_codes)
        return {
            "schema_version": SKILL_WAVE_SCHEMA,
            "status": "skill_gap_hold",
            "reason_codes": list(dict.fromkeys(reason_codes)),
            "detail": self.detail,
            "task_id": self.task_id,
            "gaps": [gap.to_operator_view() for gap in self.gaps],
            "plan": self.plan.to_operator_view() if self.plan is not None else None,
            "requires_operator_attention": True,
            "automatic_retry_permitted": False,
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "publish_permitted": False,
        }


@dataclass(frozen=True)
class WaveSkillPlan:
    """A plan projected onto the exact agents this wave will execute."""

    plan: SkillPlan
    step_by_agent: Mapping[str, Any]
    agent_by_step: Mapping[str, str]
    groups: tuple[tuple[str, ...], ...]
    execution_guard: WaveSkillExecutionGuard | None = field(
        default=None, compare=False, repr=False
    )
    requested_budget_seconds: float = 0.0
    effective_budget_seconds: float = 0.0
    budget_source: str = "requested"

    @property
    def publish_permitted(self) -> bool:
        return False

    @property
    def execution_authority_granted(self) -> bool:
        return False

    def step_for(self, agent_id: str) -> Any | None:
        return self.step_by_agent.get(agent_id)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "schema_version": SKILL_WAVE_SCHEMA,
            "plan_id": self.plan.plan_id,
            "plan_status": self.plan.status,
            "catalogue_fingerprint": self.plan.catalogue_fingerprint,
            "critical_path_seconds": self.plan.critical_path_seconds,
            "deadline_within_budget": self.plan.deadline_within_budget,
            "requested_budget_seconds": self.requested_budget_seconds,
            "effective_budget_seconds": self.effective_budget_seconds,
            "budget_source": self.budget_source,
            "steps": [
                {
                    **step.to_operator_view(),
                    "agent_id": self.agent_by_step.get(step.step_id, ""),
                }
                for step in self.plan.steps
            ],
            "groups": [list(group) for group in self.groups],
            "gaps": [gap.to_operator_view() for gap in self.plan.gaps],
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "publish_permitted": False,
        }


def _field(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _task_dependencies(tasks: Sequence[Any], selected_task_ids: set[str]) -> dict[str, tuple[str, ...]]:
    dependencies: dict[str, tuple[str, ...]] = {}
    for task in tasks:
        task_id = str(_field(task, "task_id") or "").strip()
        if not task_id or task_id not in selected_task_ids:
            continue
        raw = _field(task, "depends_on") or ()
        if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple, set, frozenset)):
            raw = ()
        dependencies[task_id] = tuple(
            str(item).strip()
            for item in raw
            if str(item).strip() and str(item).strip() in selected_task_ids
        )
    return dependencies


def _constraints(max_steps: int, *, allow_external_research: bool) -> SkillConstraints:
    bounded = max(1, min(int(max_steps), 8))
    return SkillConstraints(
        knowledge_base_only=not allow_external_research,
        allow_external_research=bool(allow_external_research),
        max_steps=bounded,
        max_parallel=bounded,
    )


def build_wave_skill_plan(
    service: Any,
    *,
    mission_id: str,
    workspace_id: str,
    agents: Mapping[str, Any],
    objectives: Mapping[str, str],
    inputs_by_agent: Mapping[str, Mapping[str, Any]],
    tasks: Sequence[Any] = (),
    budget_seconds: float = 120.0,
    max_budget_seconds: float = MAX_SKILL_WAVE_SECONDS,
    allow_external_research: bool = False,
) -> WaveSkillPlan:
    """Plan the exact skills this wave can execute, or raise ``SkillWaveHold``.

    ``agents`` is the persisted agent binding (``task_id``, ``engine_id``,
    ``capability``). A capability with no ACTIVE, native, workspace-visible
    skill is a hold, never a new agent. External research is excluded unless
    the caller explicitly opts in; the live KB-only path never does.

    ``budget_seconds`` is what the caller asked for. ``max_budget_seconds`` is
    the bounded ceiling a multi-step chain may use. The plan is composed against
    the ceiling so a chain whose declared per-step timeouts exceed the requested
    budget is not falsely rejected; ``effective_budget_seconds`` then records
    what the wave will actually run with. A chain that cannot fit the ceiling is
    an explicit hold, never a truncated step.
    """
    mission = str(mission_id or "").strip()
    workspace = str(workspace_id or "").strip()
    if not mission or not workspace:
        raise SkillWaveHold("skill_wave_scope_required")
    if not agents:
        raise SkillWaveHold("skill_wave_agents_required")
    if service is None or not callable(getattr(service, "plan", None)):
        raise SkillWaveHold("skill_wave_service_unavailable")

    requirements: list[SkillRequirement] = []
    selected_task_ids: set[str] = set()
    agent_binding: dict[str, tuple[str, str, str]] = {}
    for agent_id in sorted(agents):
        agent = agents[agent_id]
        task_id = str(_field(agent, "task_id") or "").strip()
        engine_id = str(_field(agent, "engine_id") or "").strip()
        capability = str(_field(agent, "capability") or "").strip()
        if not task_id:
            raise SkillWaveHold("skill_wave_agent_task_missing", detail=agent_id)
        if not capability:
            raise SkillWaveHold(
                "skill_wave_agent_capability_missing",
                detail=agent_id,
                task_id=task_id,
            )
        if not engine_id:
            raise SkillWaveHold(
                "skill_wave_agent_engine_missing",
                detail=agent_id,
                task_id=task_id,
            )
        agent_binding[agent_id] = (task_id, engine_id, capability)
        selected_task_ids.add(task_id)
        inputs = dict(inputs_by_agent.get(agent_id) or {})
        requirements.append(
            SkillRequirement(
                capability=capability,
                necessity="required",
                task_id=task_id,
                objective=str(objectives.get(agent_id) or "")[:2000],
                inputs=inputs,
                evidence_refs=(f"mission:{mission}", f"task:{task_id}"),
                origin="worker_wave",
            )
        )

    requested_budget = float(budget_seconds)
    ceiling_budget = float(max_budget_seconds)
    if not math.isfinite(requested_budget) or requested_budget <= 0:
        raise SkillWaveHold("skill_wave_budget_invalid")
    if not math.isfinite(ceiling_budget) or ceiling_budget <= 0:
        raise SkillWaveHold("skill_wave_budget_invalid")
    # Compose against the ceiling: the effective budget is decided after the
    # chain is known, so a valid chain is never rejected at the requested budget.
    planning_budget = max(requested_budget, ceiling_budget)
    constraints = _constraints(len(requirements), allow_external_research=allow_external_research)
    plan = service.plan(
        mission_id=mission,
        workspace_id=workspace,
        requirements=tuple(requirements),
        constraints=constraints,
        budget_seconds=planning_budget,
        objective=str(next(iter(objectives.values()), ""))[:2000],
        task_dependencies=_task_dependencies(tasks, selected_task_ids),
        expand_skill_dependencies=False,
    )

    if plan.status not in (PLAN_READY, PLAN_PARTIAL):
        blocking = tuple(gap for gap in plan.gaps if gap.blocking)
        unsupported = [gap for gap in blocking if gap.kind in _UNSUPPORTED_GAP_KINDS]
        reason = (
            "skill_wave_capability_unsupported"
            if unsupported or not plan.steps
            else "skill_wave_plan_blocked"
        )
        raise SkillWaveHold(
            reason,
            gaps=blocking or plan.gaps,
            detail=",".join(plan.reason_codes),
            plan=plan,
        )

    critical = float(plan.critical_path_seconds)
    required_with_margin = critical + SKILL_WAVE_BUDGET_MARGIN_SECONDS
    if required_with_margin <= requested_budget + 1e-9:
        effective_budget = requested_budget
        budget_source = "requested"
    elif required_with_margin <= ceiling_budget + 1e-9:
        # Every declared step needs time to execute after the plan is built,
        # durable claims are acquired, and the executor starts its monotonic
        # deadline. Apply the margin even when critical == requested_budget;
        # otherwise a step whose manifest timeout exactly equals the request is
        # skipped immediately as wave_deadline_exhausted.
        effective_budget = required_with_margin
        budget_source = "plan_critical_path"
    else:
        # The critical path may fit the ceiling while its required scheduling
        # margin does not. Hold explicitly instead of starting a wave that the
        # executor is guaranteed to truncate or skip.
        raise SkillWaveHold(
            "skill_wave_budget_exceeds_max",
            gaps=tuple(gap for gap in plan.gaps if gap.blocking),
            detail=(
                f"critical_path_{critical:g}s_plus_margin_"
                f"{SKILL_WAVE_BUDGET_MARGIN_SECONDS:g}s_exceeds_ceiling_{ceiling_budget:g}s"
            ),
            plan=plan,
        )

    steps_by_task: dict[str, list[Any]] = {}
    for step in plan.steps:
        steps_by_task.setdefault(step.task_id, []).append(step)

    step_by_agent: dict[str, Any] = {}
    agent_by_step: dict[str, str] = {}
    for agent_id, (task_id, engine_id, capability) in agent_binding.items():
        candidates = steps_by_task.get(task_id, [])
        if not candidates:
            raise SkillWaveHold(
                "skill_wave_step_missing",
                gaps=plan.gaps,
                detail=f"{agent_id}:{capability}",
                task_id=task_id,
                plan=plan,
            )
        matching = [
            step
            for step in candidates
            if step.capability == capability and step.engine_id == engine_id
        ]
        if not matching:
            raise SkillWaveHold(
                "skill_wave_skill_binding_mismatch",
                gaps=plan.gaps,
                detail=f"{agent_id}:{engine_id}:{capability}",
                task_id=task_id,
                plan=plan,
            )
        if len(matching) > 1:
            raise SkillWaveHold(
                "skill_wave_step_ambiguous",
                gaps=plan.gaps,
                detail=f"{agent_id}:{capability}",
                task_id=task_id,
                plan=plan,
            )
        step = matching[0]
        if step.adapter_kind != ADAPTER_NATIVE:
            raise SkillWaveHold(
                "skill_wave_step_not_native",
                gaps=plan.gaps,
                detail=f"{agent_id}:{step.adapter_kind}",
                task_id=task_id,
                plan=plan,
            )
        manifest = service.describe(workspace, step.skill_id, version=step.skill_version)
        if manifest is None:
            raise SkillWaveHold(
                "skill_wave_manifest_missing",
                gaps=plan.gaps,
                detail=f"{step.skill_id}@{step.skill_version}",
                task_id=task_id,
                plan=plan,
            )
        if manifest.binding.engine_id != engine_id or manifest.capability != capability:
            raise SkillWaveHold(
                "skill_wave_manifest_binding_mismatch",
                gaps=plan.gaps,
                detail=f"{agent_id}:{manifest.skill_id}",
                task_id=task_id,
                plan=plan,
            )
        step_by_agent[agent_id] = step
        agent_by_step[step.step_id] = agent_id

    if len(agent_by_step) != len(plan.steps):
        # A plan step with no spawned agent would require fabricating one.
        missing = [step.step_id for step in plan.steps if step.step_id not in agent_by_step]
        raise SkillWaveHold(
            "skill_wave_unspawned_step",
            gaps=plan.gaps,
            detail=",".join(missing),
            plan=plan,
        )

    groups: list[tuple[str, ...]] = []
    for group in plan.order:
        mapped: list[str] = []
        for step_id in group:
            agent_id = agent_by_step.get(step_id)
            if not agent_id:
                raise SkillWaveHold(
                    "skill_wave_unspawned_step",
                    gaps=plan.gaps,
                    detail=step_id,
                    plan=plan,
                )
            mapped.append(agent_id)
        groups.append(tuple(mapped))

    _validate_dependency_order(plan, step_by_agent, groups)
    wave_plan = WaveSkillPlan(
        plan=plan,
        step_by_agent=step_by_agent,
        agent_by_step=agent_by_step,
        groups=tuple(groups),
        requested_budget_seconds=requested_budget,
        effective_budget_seconds=effective_budget,
        budget_source=budget_source,
    )
    # The guard is the execution-time join: the live runtime calls it inside the
    # claimed-agent path before the adapter is invoked.
    return replace(
        wave_plan,
        execution_guard=WaveSkillExecutionGuard(service, wave_plan),
    )


def _validate_dependency_order(
    plan: SkillPlan,
    step_by_agent: Mapping[str, Any],
    groups: Sequence[Sequence[str]],
) -> None:
    group_index: dict[str, int] = {}
    for index, group in enumerate(groups):
        for agent_id in group:
            group_index[agent_id] = index
    for agent_id, step in step_by_agent.items():
        for dependency_step_id in step.depends_on:
            dependency_agent = next(
                (
                    candidate
                    for candidate, candidate_step in step_by_agent.items()
                    if candidate_step.step_id == dependency_step_id
                ),
                None,
            )
            if dependency_agent is None:
                raise SkillWaveHold(
                    "skill_wave_dependency_agent_missing",
                    detail=f"{agent_id}:{dependency_step_id}",
                    task_id=step.task_id,
                    plan=plan,
                )
            if group_index[dependency_agent] >= group_index[agent_id]:
                raise SkillWaveHold(
                    "skill_wave_dependency_order_invalid",
                    detail=f"{dependency_agent}->{agent_id}",
                    task_id=step.task_id,
                    plan=plan,
                )


__all__ = [
    "SKILL_WAVE_INTEGRATION_FLAG",
    "SKILL_WAVE_SCHEMA",
    "SkillWaveHold",
    "WaveSkillPlan",
    "build_wave_skill_plan",
    "skill_wave_integration_enabled",
]
