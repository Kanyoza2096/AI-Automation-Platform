"""Bounded advisory swarm wave runner.

Executes only agents already durably spawned in a workspace mission. This
module intentionally does not select tools, admit tasks, or grant authority.
"""
from __future__ import annotations

import asyncio
from typing import Any, Mapping, Sequence

from .runtime import MissionOrchestrationRuntime
from .state_machine import MissionTransitionRejected


MAX_AGENTS_PER_RUN = 4
MAX_RUN_SECONDS = 120.0

# Process-local guard: durable agent status/version transitions remain the cross-process
# protection. This guard additionally prevents overlapping wave requests in one worker.
_MISSION_WAVE_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def _mission_wave_lock(workspace_id: str, mission_id: str) -> asyncio.Lock:
    key = (workspace_id, mission_id)
    lock = _MISSION_WAVE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _MISSION_WAVE_LOCKS[key] = lock
    return lock


async def run_spawned_wave(
    runtime: MissionOrchestrationRuntime,
    *,
    mission_id: str,
    workspace_id: str,
    agent_ids: Sequence[str],
    objectives: Mapping[str, str],
    inputs_by_agent: Mapping[str, Mapping[str, Any]] | None = None,
    idempotency_prefix: str,
    correlation_id: str,
    timeout_seconds: float = MAX_RUN_SECONDS,
    director_id: str = "director",
) -> dict[str, Any]:
    """Run a deterministic, bounded set of persisted spawned agents.

    The authenticated caller must establish workspace scope before invoking
    this helper. Every agent is re-read from the durable mission snapshot;
    only its persisted task/engine/capability assignment is trusted.
    """
    if not workspace_id or not mission_id:
        raise MissionTransitionRejected("workspace_mission_identity_required")
    if not idempotency_prefix.strip() or len(idempotency_prefix) > 120:
        raise MissionTransitionRejected("worker_run_identity_invalid")
    if not correlation_id.strip() or len(correlation_id) > 128:
        raise MissionTransitionRejected("worker_run_correlation_invalid")
    if isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
        raise MissionTransitionRejected("worker_run_timeout_invalid")
    timeout = min(float(timeout_seconds), MAX_RUN_SECONDS)
    selected = [str(value).strip() for value in agent_ids if str(value).strip()]
    if len(selected) != len(set(selected)):
        raise MissionTransitionRejected("worker_run_duplicate_agent_ids")
    if not selected or len(selected) > MAX_AGENTS_PER_RUN:
        raise MissionTransitionRejected("worker_run_agent_count_out_of_range")

    if set(objectives or {}) != set(selected):
        raise MissionTransitionRejected("worker_run_objectives_must_match_selected_agents")
    if set(inputs_by_agent or {}) - set(selected):
        raise MissionTransitionRejected("worker_run_inputs_outside_selected_agents")

    lock = _mission_wave_lock(workspace_id, mission_id)
    if lock.locked():
        raise MissionTransitionRejected("worker_wave_already_running_for_mission")
    async with lock:
        return await _run_wave_locked(
            runtime, mission_id=mission_id, workspace_id=workspace_id,
            selected=selected, objectives=objectives, inputs_by_agent=inputs_by_agent,
            idempotency_prefix=idempotency_prefix, correlation_id=correlation_id,
            timeout=timeout, director_id=director_id,
        )


async def _run_wave_locked(
    runtime: MissionOrchestrationRuntime, *, mission_id: str, workspace_id: str,
    selected: list[str], objectives: Mapping[str, str],
    inputs_by_agent: Mapping[str, Mapping[str, Any]] | None,
    idempotency_prefix: str, correlation_id: str, timeout: float, director_id: str,
) -> dict[str, Any]:
    snapshot = await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
    agents = snapshot.state_snapshot.get("agents") or {}
    for agent_id in selected:
        agent = agents.get(agent_id) or {}
        if agent.get("status") != "spawned":
            raise MissionTransitionRejected("worker_run_requires_spawned_agents_only")
        if agent.get("task_id") not in set(snapshot.task_ids):
            raise MissionTransitionRejected("worker_run_agent_task_out_of_scope")
        objective = str((objectives or {}).get(agent_id) or "").strip()
        if not objective:
            raise MissionTransitionRejected("worker_run_objective_required_per_agent")

    semaphore = asyncio.Semaphore(MAX_AGENTS_PER_RUN)
    results: list[dict[str, Any]] = []

    async def execute(agent_id: str) -> dict[str, Any]:
        async with semaphore:
            try:
                contribution = await runtime.execute_agent(
                        mission_id=mission_id,
                        workspace_id=workspace_id,
                        agent_id=agent_id,
                        objective=str(objectives[agent_id]).strip()[:4000],
                        inputs=(inputs_by_agent or {}).get(agent_id) or {},
                        idempotency_prefix=f"{idempotency_prefix}:{agent_id}",
                        correlation_id=correlation_id,
                        timeout_seconds=timeout,
                        director_id=director_id,
                )
                return {
                    "agent_id": agent_id,
                    "status": contribution.status,
                    "summary": str(contribution.summary or "")[:2000],
                    "confidence": contribution.confidence,
                    "evidence_count": len(contribution.evidence or []),
                    "limitations": list(contribution.limitations or [])[:20],
                }
            except asyncio.TimeoutError:
                return {"agent_id": agent_id, "status": "timeout", "reason": "worker_run_timeout"}
            except Exception as exc:
                return {"agent_id": agent_id, "status": "failed", "reason": type(exc).__name__}

    results = await asyncio.gather(*(execute(agent_id) for agent_id in selected))
    final_snapshot = await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
    return {
        "mission_id": mission_id,
        "workspace_id": workspace_id,
        "status": "completed" if all(item["status"] == "completed" for item in results) else "partial",
        "results": results,
        "mission_version": final_snapshot.version,
        "authority": "advisory_only",
        "external_actions_permitted": False,
        "task_approval_or_verification_performed": False,
    }
