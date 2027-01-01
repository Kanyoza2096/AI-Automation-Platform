"""Synchronize safe pre-invocation worker skips into the mission agent journal.

A worker-wave receipt is more precise than the mission snapshot for deciding
whether an adapter was invoked. Only explicit scheduler/skill deadline and
dependency skips are safe to terminalize automatically; uncertainty and
post-invocation failures remain untouched.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

logger = logging.getLogger(__name__)

_SAFE_PREINVOKE_STOP_REASONS = (
    "wave_deadline_exhausted",
    "skill_dependency_not_completed:",
    "skill_dependency_agent_missing:",
    "skill_dependency_not_run:",
)


def _is_proven_preinvoke_skip(value: Any) -> bool:
    reason = str(value or "").strip()
    return bool(reason) and any(
        reason == prefix if not prefix.endswith(":") else reason.startswith(prefix)
        for prefix in _SAFE_PREINVOKE_STOP_REASONS
    )


async def synchronize_preinvoke_failed_agents(
    runtime: Any,
    *,
    mission_id: str,
    workspace_id: str,
    director_id: str,
) -> list[str]:
    """Mark only provably uninvoked, still-spawned agents as failed.

    The durable worker-wave agent receipt is the evidence source. This function
    never changes an `outcome_unknown` agent, never retries an adapter, and
    never creates a worker or publish permission. It is safe to call before a
    new Director swarm assessment: the next assessment then sees the terminal
    agent and can create a fresh identity for any still-unfinished task.
    """
    store = getattr(runtime, "store", None)
    list_waves = getattr(store, "list_worker_waves", None)
    get_wave = getattr(store, "get_worker_wave", None)
    updater = getattr(runtime, "update_agent_status", None)
    if not callable(list_waves) or not callable(get_wave) or not callable(updater):
        raise RuntimeError("preinvoke_worker_wave_sync_store_contract_unavailable")

    waves = await list_waves(
        workspace_id=workspace_id,
        mission_id=mission_id,
        limit=100,
    )
    if not isinstance(waves, list):
        raise RuntimeError("preinvoke_worker_wave_sync_wave_list_invalid")

    synced: list[str] = []
    for wave_summary in waves:
        if not isinstance(wave_summary, Mapping):
            continue
        wave_id = str(wave_summary.get("wave_id") or "").strip()
        if not wave_id:
            continue
        detail = await get_wave(
            workspace_id=workspace_id,
            mission_id=mission_id,
            wave_id=wave_id,
        )
        if not isinstance(detail, Mapping):
            continue
        agents = detail.get("agents") or []
        if not isinstance(agents, list):
            continue
        for receipt in agents:
            if not isinstance(receipt, Mapping):
                continue
            agent_id = str(receipt.get("agent_id") or "").strip()
            stop_reason = str(receipt.get("stop_reason") or "").strip()
            if (
                not agent_id
                or str(receipt.get("status") or "").strip().lower() != "failed"
                or not _is_proven_preinvoke_skip(stop_reason)
            ):
                continue
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id,
                workspace_id=workspace_id,
            )
            state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, Mapping) else {}
            agents_in_snapshot = state.get("agents") or {}
            mission_agent = (
                agents_in_snapshot.get(agent_id)
                if isinstance(agents_in_snapshot, Mapping) else None
            )
            # Already synchronized (including idempotent replay), missing, and
            # any running/uncertain/completed agent must not be rewritten.
            if not isinstance(mission_agent, Mapping):
                continue
            if str(mission_agent.get("status") or "").strip().lower() != "spawned":
                continue
            await updater(
                mission_id=mission_id,
                workspace_id=workspace_id,
                agent_id=agent_id,
                status="failed",
                idempotency_key=f"worker-wave-preinvoke-sync:{wave_id}:{agent_id}",
                correlation_id=f"worker-wave-sync:{wave_id}"[:128],
                reason=stop_reason,
                director_id=director_id,
            )
            synced.append(agent_id)
            logger.info(
                "director_preinvoke_skipped_agent_synchronized mission=%s wave=%s agent=%s reason=%s",
                mission_id,
                wave_id,
                agent_id,
                stop_reason,
            )
    return synced


__all__ = ["synchronize_preinvoke_failed_agents"]
