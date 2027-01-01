"""Bounded, deterministic planning for Director-managed specialist swarms.

This module only validates a Director-proposed roster. It does not spawn agents,
invoke engines, grant tools, or perform external actions. Runtime persistence and
execution remain owned by the Director mission runtime.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Iterable, Mapping, Protocol, Sequence


class _Adapter(Protocol):
    capabilities: frozenset[str]


class _Registry(Protocol):
    def get(self, engine_id: str) -> _Adapter: ...


@dataclass(frozen=True)
class SwarmLimits:
    max_agents: int = 8
    max_parallel_agents: int = 4
    max_agents_per_task: int = 3
    max_total_estimated_tokens: int = 12000

    def __post_init__(self) -> None:
        for name in (
            "max_agents",
            "max_parallel_agents",
            "max_agents_per_task",
            "max_total_estimated_tokens",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name}_must_be_positive_integer")
        if self.max_parallel_agents > self.max_agents:
            raise ValueError("max_parallel_agents_cannot_exceed_max_agents")
        if self.max_agents_per_task > self.max_agents:
            raise ValueError("max_agents_per_task_cannot_exceed_max_agents")


@dataclass(frozen=True)
class SwarmCandidate:
    """A proposed worker assignment; never contains executable tool handles."""

    agent_id: str
    task_id: str
    engine_id: str
    capability: str
    role: str
    priority: int = 0
    estimated_tokens: int = 1500

    def __post_init__(self) -> None:
        for name in ("agent_id", "task_id", "engine_id", "capability", "role"):
            value = str(getattr(self, name) or "").strip()
            if not value or len(value) > 128:
                raise ValueError(f"swarm_candidate_{name}_invalid")
            object.__setattr__(self, name, value)
        if isinstance(self.priority, bool) or not isinstance(self.priority, int):
            raise ValueError("swarm_candidate_priority_must_be_integer")
        if (
            isinstance(self.estimated_tokens, bool)
            or not isinstance(self.estimated_tokens, int)
            or self.estimated_tokens < 0
        ):
            raise ValueError("swarm_candidate_estimated_tokens_invalid")


@dataclass(frozen=True)
class SwarmPlan:
    complexity_score: float
    target_agent_count: int
    selected: tuple[SwarmCandidate, ...]
    deferred: tuple[SwarmCandidate, ...]
    estimated_tokens: int
    max_parallel_agents: int
    rationale: tuple[str, ...] = ()


def plan_swarm(
    *,
    complexity_score: float,
    task_ids: Iterable[str],
    candidates: Sequence[SwarmCandidate],
    registry: _Registry,
    limits: SwarmLimits | None = None,
) -> SwarmPlan:
    """Validate and bound a Director-proposed roster against trusted adapters.

    Complexity is normalized to [0, 1]. It determines a target team size, while
    available candidates, task scope, adapter capabilities, per-task diversity,
    concurrency, and token ceilings determine the actual selected roster.
    """
    limits = limits or SwarmLimits()
    if (
        isinstance(complexity_score, bool)
        or not isinstance(complexity_score, (int, float))
        or not math.isfinite(float(complexity_score))
        or not 0.0 <= float(complexity_score) <= 1.0
    ):
        raise ValueError("swarm_complexity_score_out_of_range")

    ordered_tasks: list[str] = []
    for raw_task_id in task_ids:
        task_id = str(raw_task_id or "").strip()
        if task_id and task_id not in ordered_tasks:
            ordered_tasks.append(task_id)
    scoped_tasks = set(ordered_tasks)
    if not scoped_tasks:
        raise ValueError("swarm_requires_existing_mission_tasks")
    if len(candidates) > 64:
        raise ValueError("swarm_candidate_limit_exceeded")

    task_order = {task_id: index for index, task_id in enumerate(ordered_tasks)}
    complexity_target = max(
        1,
        min(limits.max_agents, math.ceil(float(complexity_score) * limits.max_agents)),
    )
    seen_agent_ids: set[str] = set()
    seen_assignments: set[tuple[str, str, str]] = set()
    validated: list[SwarmCandidate] = []

    for candidate in candidates:
        if not isinstance(candidate, SwarmCandidate):
            raise TypeError("swarm_candidates_must_be_typed_assignments")
        if candidate.agent_id in seen_agent_ids:
            raise ValueError("duplicate_swarm_agent_id")
        seen_agent_ids.add(candidate.agent_id)
        if candidate.task_id not in scoped_tasks:
            raise ValueError("swarm_candidate_task_out_of_mission_scope")
        assignment_key = (candidate.task_id, candidate.engine_id, candidate.capability)
        if assignment_key in seen_assignments:
            raise ValueError("duplicate_swarm_specialist_assignment")
        seen_assignments.add(assignment_key)
        adapter = registry.get(candidate.engine_id)
        if candidate.capability not in adapter.capabilities:
            raise ValueError("swarm_candidate_capability_not_registered")
        validated.append(candidate)

    # Cover the mission's earliest dependency-ordered tasks before spending
    # capacity on additional specialists for tasks already covered. Task IDs
    # are opaque identifiers and must never determine execution priority.
    # Stable sort preserves caller order for equal priority; engine IDs are
    # not a proxy for execution priority. Explicit input order makes replay ties durable.
    validated_with_order = list(enumerate(validated))
    validated_with_order.sort(
        key=lambda item: (
            task_order.get(item[1].task_id, len(task_order)),
            -item[1].priority,
            item[0],
        )
    )
    validated = [candidate for _, candidate in validated_with_order]
    coverage_candidates: list[SwarmCandidate] = []
    additional_candidates: list[SwarmCandidate] = []
    covered_tasks: set[str] = set()
    for candidate in validated:
        if candidate.task_id not in covered_tasks:
            coverage_candidates.append(candidate)
            covered_tasks.add(candidate.task_id)
        else:
            additional_candidates.append(candidate)

    coverage_floor = min(
        len(covered_tasks),
        limits.max_agents,
        limits.max_parallel_agents,
    )
    target = max(complexity_target, coverage_floor)
    ordered_candidates = coverage_candidates + additional_candidates

    per_task: dict[str, int] = {}
    selected: list[SwarmCandidate] = []
    deferred: list[SwarmCandidate] = []
    tokens = 0

    deferred_reasons = {
        "target_reached": 0,
        "parallel_cap": 0,
        "per_task_cap": 0,
        "token_cap": 0,
    }
    for candidate in ordered_candidates:
        task_count = per_task.get(candidate.task_id, 0)
        # Report the most specific binding constraint first; selection is unchanged.
        if len(selected) >= target:
            reason = "target_reached"
        elif task_count >= limits.max_agents_per_task:
            reason = "per_task_cap"
        elif tokens + candidate.estimated_tokens > limits.max_total_estimated_tokens:
            reason = "token_cap"
        elif len(selected) >= limits.max_parallel_agents:
            reason = "parallel_cap"
        else:
            reason = ""
        if reason:
            deferred.append(candidate)
            deferred_reasons[reason] += 1
            continue
        selected.append(candidate)
        per_task[candidate.task_id] = task_count + 1
        tokens += candidate.estimated_tokens

    rationale = [
        f"complexity_target:{complexity_target}",
        f"task_coverage_floor:{coverage_floor}",
        f"target_agent_count:{target}",
        f"candidate_pool:{len(validated)}",
        f"selected:{len(selected)}",
        f"deferred:{len(deferred)}",
    ]
    for reason in ("target_reached", "parallel_cap", "per_task_cap", "token_cap"):
        if deferred_reasons[reason]:
            rationale.append(f"deferred_{reason}:{deferred_reasons[reason]}")
    if deferred_reasons["target_reached"]:
        rationale.append("marginal_value_stop:target_reached")
    for reason, cap_name in (
        ("parallel_cap", "max_parallel_agents"),
        ("per_task_cap", "max_agents_per_task"),
        ("token_cap", "max_total_estimated_tokens"),
    ):
        if deferred_reasons[reason]:
            rationale.append(f"cap_hit:{cap_name}")

    return SwarmPlan(
        complexity_score=float(complexity_score),
        target_agent_count=target,
        selected=tuple(selected),
        deferred=tuple(deferred),
        estimated_tokens=tokens,
        max_parallel_agents=limits.max_parallel_agents,
        rationale=tuple(rationale),
    )


def partition_existing_candidates(
    candidates: Sequence[SwarmCandidate],
    existing_agents: Mapping[str, Mapping[str, object]],
) -> tuple[list[SwarmCandidate], list[str]]:
    """Separate exact persisted assignment replays from genuinely new agents.

    Reusing an agent ID is safe only when its immutable task/engine/capability
    assignment still matches. Conflicting reuse fails closed.
    """
    new_candidates: list[SwarmCandidate] = []
    reused_agent_ids: list[str] = []
    reusable_statuses = {"spawned", "running", "completed", "outcome_unknown"}
    safe_preinvoke_reasons = (
        "wave_deadline_exhausted",
        "skill_dependency_not_completed:",
        "skill_dependency_agent_missing:",
        "skill_dependency_not_run:",
    )
    for original_candidate in candidates:
        candidate = original_candidate
        existing = existing_agents.get(candidate.agent_id)
        if existing is None:
            new_candidates.append(candidate)
            continue
        if not isinstance(existing, Mapping):
            raise ValueError("swarm_candidate_existing_agent_record_invalid")

        # A worker-wave receipt can prove that a spawned identity was skipped
        # before execute_agent() invoked its adapter. The mission snapshot is
        # terminalized from that receipt before reassessment; retain the old
        # immutable identity and allocate at most one deterministic retry ID.
        existing_reason = str(existing.get("reason") or "").strip()
        safe_preinvoke_failure = (
            str(existing.get("status") or "") == "failed"
            and not isinstance(existing.get("contribution"), Mapping)
            and any(
                existing_reason == reason if not reason.endswith(":")
                else existing_reason.startswith(reason)
                for reason in safe_preinvoke_reasons
            )
        )
        if safe_preinvoke_failure:
            if (
                str(existing.get("task_id") or "") != candidate.task_id
                or str(existing.get("engine_id") or "") != candidate.engine_id
                or str(existing.get("capability") or "") != candidate.capability
                or str(existing.get("role") or "") != candidate.role
            ):
                raise ValueError("swarm_candidate_existing_agent_assignment_conflict")
            original_tokens = existing.get("estimated_tokens")
            if original_tokens is not None and int(original_tokens) != candidate.estimated_tokens:
                raise ValueError("swarm_candidate_existing_agent_budget_conflict")
            retry_agent_id = f"{candidate.agent_id[:112]}-retry1"
            candidate = replace(candidate, agent_id=retry_agent_id)
            existing = existing_agents.get(retry_agent_id)
            if existing is None:
                new_candidates.append(candidate)
                continue
            if not isinstance(existing, Mapping):
                raise ValueError("swarm_candidate_existing_agent_record_invalid")
            retry_reason = str(existing.get("reason") or "").strip()
            if (
                str(existing.get("status") or "") == "failed"
                and not isinstance(existing.get("contribution"), Mapping)
                and any(
                    retry_reason == reason if not reason.endswith(":")
                    else retry_reason.startswith(reason)
                    for reason in safe_preinvoke_reasons
                )
            ):
                raise ValueError("swarm_candidate_preinvoke_retry_exhausted")

        # A completed research agent with no usable evidence gets one bounded,
        # deterministic retry identity. The original record remains immutable.
        contribution = existing.get("contribution")
        contribution_status = (
            str(contribution.get("status") or "")
            if isinstance(contribution, Mapping) else ""
        )
        if (
            candidate.capability == "research.analyze"
            and str(existing.get("status") or "") == "completed"
            and contribution_status in {"unavailable", "partial"}
        ):
            if (
                str(existing.get("task_id") or "") != candidate.task_id
                or str(existing.get("engine_id") or "") != candidate.engine_id
                or str(existing.get("capability") or "") != candidate.capability
                or str(existing.get("role") or "") != candidate.role
            ):
                raise ValueError("swarm_candidate_existing_agent_assignment_conflict")
            original_tokens = existing.get("estimated_tokens")
            if original_tokens is not None and int(original_tokens) != candidate.estimated_tokens:
                raise ValueError("swarm_candidate_existing_agent_budget_conflict")
            retry_agent_id = f"{candidate.agent_id[:112]}-retry1"
            candidate = replace(candidate, agent_id=retry_agent_id)
            existing = existing_agents.get(retry_agent_id)
            if existing is None:
                new_candidates.append(candidate)
                continue
            if not isinstance(existing, Mapping):
                raise ValueError("swarm_candidate_existing_agent_record_invalid")

        if (
            str(existing.get("task_id") or "") != candidate.task_id
            or str(existing.get("engine_id") or "") != candidate.engine_id
            or str(existing.get("capability") or "") != candidate.capability
            or str(existing.get("role") or "") != candidate.role
            or str(existing.get("status") or "") not in reusable_statuses
        ):
            raise ValueError("swarm_candidate_existing_agent_assignment_conflict")
        existing_tokens = existing.get("estimated_tokens")
        if existing_tokens is not None and int(existing_tokens) != candidate.estimated_tokens:
            raise ValueError("swarm_candidate_existing_agent_budget_conflict")
        reused_agent_ids.append(candidate.agent_id)
    return new_candidates, reused_agent_ids
