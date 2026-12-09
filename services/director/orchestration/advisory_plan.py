"""Bounded, advisory-only swarm planning.

This module decomposes an objective and selects a small set of persisted
specialists. It never spawns agents, admits tasks, issues decisions, or calls
the Action Kernel. A plan is input to the existing governed admission path.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence


MAX_PLAN_AGENTS = 4
MAX_PLAN_STEPS = 8
MAX_OBJECTIVE_CHARS = 4000


@dataclass(frozen=True)
class AdvisoryPlan:
    mission_id: str
    workspace_id: str
    objective: str
    complexity: str
    steps: tuple[Mapping[str, Any], ...]
    selected_agent_ids: tuple[str, ...]
    budgets: Mapping[str, Any]
    stop_criteria: tuple[str, ...]
    authority: str = "advisory_only"
    execution_authorized: bool = False
    decision_gate_required: bool = True
    action_kernel_required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "workspace_id": self.workspace_id,
            "objective": self.objective,
            "complexity": self.complexity,
            "steps": [dict(step) for step in self.steps],
            "selected_agent_ids": list(self.selected_agent_ids),
            "budgets": dict(self.budgets),
            "stop_criteria": list(self.stop_criteria),
            "authority": self.authority,
            "execution_authorized": self.execution_authorized,
            "decision_gate_required": self.decision_gate_required,
            "action_kernel_required": self.action_kernel_required,
        }


def _complexity(objective: str, required_capabilities: Sequence[str], agent_count: int) -> str:
    score = len(objective) // 200 + len(required_capabilities) + max(0, agent_count - 1)
    if score >= 5:
        return "high"
    if score >= 2:
        return "medium"
    return "low"


def build_advisory_swarm_plan(
    *,
    mission_id: str,
    workspace_id: str,
    objective: str,
    available_agents: Sequence[Mapping[str, Any]],
    required_capabilities: Sequence[str] = (),
    max_agents: int = MAX_PLAN_AGENTS,
    max_steps: int = MAX_PLAN_STEPS,
    budget_tokens: int = 50_000,
    deadline_seconds: float = 300.0,
) -> AdvisoryPlan:
    mission = str(mission_id or "").strip()
    workspace = str(workspace_id or "").strip()
    goal = str(objective or "").strip()
    if not mission or not workspace:
        raise ValueError("mission_id and workspace_id are required")
    if not goal:
        raise ValueError("objective is required")
    if len(goal) > MAX_OBJECTIVE_CHARS:
        raise ValueError("objective_too_large")
    if max_agents < 1 or max_agents > MAX_PLAN_AGENTS:
        raise ValueError("max_agents_out_of_range")
    if max_steps < 1 or max_steps > MAX_PLAN_STEPS:
        raise ValueError("max_steps_out_of_range")
    if budget_tokens < 1 or deadline_seconds <= 0:
        raise ValueError("budgets_must_be_positive")

    required = {str(cap).strip() for cap in required_capabilities if str(cap).strip()}
    eligible: list[Mapping[str, Any]] = []
    for agent in available_agents:
        if not isinstance(agent, Mapping):
            continue
        if str(agent.get("workspace_id") or "").strip() != workspace:
            continue
        agent_id = str(agent.get("agent_id") or "").strip()
        if not agent_id:
            continue
        caps = {str(cap).strip() for cap in agent.get("capabilities") or () if str(cap).strip()}
        if required and not required.issubset(caps):
            continue
        eligible.append(agent)
    eligible.sort(key=lambda row: str(row.get("agent_id") or ""))

    selected = eligible[: min(int(max_agents), int(max_steps))]
    if required and not selected:
        raise ValueError("no_eligible_specialist")

    steps = tuple(
        {
            "step": index,
            "agent_id": str(agent.get("agent_id")),
            "capability": str(agent.get("capability") or next(iter(required), "advisory_review")),
            "task": goal[:500],
            "advisory": True,
        }
        for index, agent in enumerate(selected, start=1)
    )
    return AdvisoryPlan(
        mission_id=mission,
        workspace_id=workspace,
        objective=goal,
        complexity=_complexity(goal, tuple(required), len(steps)),
        steps=steps,
        selected_agent_ids=tuple(str(agent.get("agent_id")) for agent in selected),
        budgets={
            "max_agents": min(int(max_agents), MAX_PLAN_AGENTS),
            "max_steps": min(int(max_steps), MAX_PLAN_STEPS),
            "max_tokens": int(budget_tokens),
            "deadline_seconds": float(deadline_seconds),
        },
        stop_criteria=(
            "all_advisory_steps_completed",
            "agent_or_mission_budget_exhausted",
            "deadline_reached",
            "governance_blocked",
            "reconciliation_required",
        ),
    )


__all__ = ["AdvisoryPlan", "build_advisory_swarm_plan"]
