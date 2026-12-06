"""Read-only swarm contribution summary for Mission Control projections."""
from __future__ import annotations

from typing import Any, Mapping


def summarize_swarm(state: Mapping[str, Any]) -> dict[str, Any]:
    """Summarize advisory agents and contributions without changing authority."""
    agents = state.get("agents") if isinstance(state.get("agents"), Mapping) else {}
    task_results = (
        state.get("task_results") if isinstance(state.get("task_results"), Mapping) else {}
    )

    agent_statuses: dict[str, int] = {}
    for agent in agents.values():
        if not isinstance(agent, Mapping):
            continue
        status = str(agent.get("status") or "unknown")
        agent_statuses[status] = agent_statuses.get(status, 0) + 1

    contribution_statuses: dict[str, int] = {}
    tasks_with_contributions: set[str] = set()
    evidence_refs: set[str] = set()
    contribution_count = 0
    for task_id, result in task_results.items():
        if not isinstance(result, Mapping):
            continue
        contributions = result.get("agent_contributions") or []
        if not isinstance(contributions, list):
            continue
        for contribution in contributions:
            if not isinstance(contribution, Mapping):
                continue
            contribution_count += 1
            tasks_with_contributions.add(str(task_id))
            status = str(contribution.get("status") or "unknown")
            contribution_statuses[status] = contribution_statuses.get(status, 0) + 1
            for ref in contribution.get("evidence_refs") or []:
                text = str(ref).strip()
                if text:
                    evidence_refs.add(text)

    return {
        "agent_count": len(agents),
        "agent_status_counts": dict(sorted(agent_statuses.items())),
        "contribution_count": contribution_count,
        "contribution_status_counts": dict(sorted(contribution_statuses.items())),
        "tasks_with_contributions": sorted(tasks_with_contributions),
        "evidence_ref_count": len(evidence_refs),
        "advisory_only": True,
        "execution_authority_granted": False,
    }
