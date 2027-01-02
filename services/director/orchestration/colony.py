"""Bounded adaptive swarm colony.

The Director admits a mission and owns its authority. The colony only decides
*how* an already-admitted mission is executed by agents the Director has already
spawned:

* dependency-aware allocation - an agent whose upstream task has an open blocker
  is deferred instead of stalling the whole wave;
* capability matching - an agent must hold the capability its task and engine
  declare, checked before a claim exists;
* duplicate-work prevention - one atomic, expiring claim per ``task:capability``
  work key, plus a durable finding check;
* shared discoveries and blockers - results are published to a mission-scoped,
  workspace-scoped blackboard the next wave reads as context;
* bounded concurrency - never more than four agents in one wave;
* safe cancellation - claims are released in ``finally`` even when the wave is
  cancelled.

Every publication is advisory. Nothing here approves a task, verifies work,
grants capability, publishes content or bypasses the Action Kernel.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .blackboard_coordination import (
    BlackboardCoordinator,
    CoordinationAgent,
    CoordinationArtifact,
    CoordinationSignal,
    CoordinationSnapshot,
    build_peer_context,
)
from .runtime import MissionOrchestrationRuntime
from .state_machine import MissionTransitionRejected
from .stigmergy import Trace, WorkFrontier, build_work_frontier
from .worker_loop import (
    MAX_AGENTS_PER_RUN,
    MAX_RUN_SECONDS,
    _sha256_json,
    run_spawned_wave,
)
from ..skills.contracts import MAX_SKILL_WAVE_SECONDS

logger = logging.getLogger(__name__)

COLONY_SCHEMA = "kdo.director.colony-allocation.v1"
MAX_PARALLEL_AGENTS = MAX_AGENTS_PER_RUN
DEFAULT_CLAIM_LEASE_SECONDS = 180
MAX_COLONY_CONTEXT_CHARS = 900

BLOCKING_TASK_STATUSES = frozenset({"failed", "cancelled", "blocked"})

#: Which stigmergy verb a capability performs. A capability absent from this table
#: binds no verb, so its agents are never *preferred* by the frontier - they stay
#: eligible in the historical order. `content_publish` is deliberately absent:
#: publishing is not a coordination step and must never enter the grammar.
#:
#: There is no capability for `critique` or `verdict` today. That is not an
#: oversight in this table; it is the measured gap the frontier will report as a
#: recruitment request, which is how the missing reviewer becomes visible.
CAPABILITY_VERBS: Mapping[str, str] = {
    "knowledge_base": "source",
    "knowledge_base_only": "source",
    "content_intelligence": "source",
    "content_drafting": "draft",
    "content_engine": "draft",
}

ALLOCATION_MODES = frozenset({"planned", "stigmergic"})

REASON_AGENT_NOT_SPAWNED = "colony_agent_not_spawned"
REASON_TASK_UNKNOWN = "colony_agent_task_unknown"
REASON_CAPABILITY_TASK_MISMATCH = "colony_capability_task_mismatch"
REASON_ENGINE_UNKNOWN = "colony_capability_engine_unknown"
REASON_CAPABILITY_UNSUPPORTED = "colony_capability_not_supported"
REASON_UPSTREAM_BLOCKER = "colony_upstream_blocker_open"
REASON_DEPENDENCY_FAILED = "colony_dependency_failed"
REASON_WORK_ALREADY_RECORDED = "colony_work_already_recorded"
REASON_WORK_CLAIMED = "colony_work_claimed_elsewhere"
REASON_DUPLICATE_IN_WAVE = "colony_duplicate_work_in_wave"
REASON_CONCURRENCY_LIMIT = "colony_wave_concurrency_limit"

STATUS_NO_DISPATCH = "no_dispatch"
STATUS_WORK_IN_PROGRESS = "colony_work_in_progress"
STATUS_SKILL_GAP_HOLD = "skill_gap_hold"

SKILL_WAVE_INTEGRATION_FLAG = "KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED"


class ColonyError(ValueError):
    def __init__(self, reason: str, *, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _text(value: Any, *, name: str, limit: int, allow_empty: bool = False) -> str:
    text = "" if value is None else str(value).strip()
    if not text and not allow_empty:
        raise ColonyError(f"{name}_required")
    if len(text) > limit:
        raise ColonyError(f"{name}_too_long")
    return text


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _parse_timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class ColonyTask:
    task_id: str
    capability: str = ""
    depends_on: tuple[str, ...] = ()
    status: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_id", _text(self.task_id, name="task_id", limit=128))
        object.__setattr__(self, "capability", str(self.capability or "").strip()[:120])
        dependencies = []
        for value in self.depends_on or ():
            item = str(value or "").strip()[:128]
            if item and item not in dependencies:
                dependencies.append(item)
        object.__setattr__(self, "depends_on", tuple(dependencies[:50]))
        object.__setattr__(self, "status", str(self.status or "").strip().lower()[:32])


@dataclass(frozen=True)
class ColonyAgent:
    agent_id: str
    task_id: str
    capability: str
    engine_id: str = ""
    status: str = "spawned"
    estimated_tokens: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "agent_id", _text(self.agent_id, name="agent_id", limit=128))
        object.__setattr__(self, "task_id", _text(self.task_id, name="task_id", limit=128))
        object.__setattr__(self, "capability", _text(self.capability, name="capability", limit=120))
        object.__setattr__(self, "engine_id", str(self.engine_id or "").strip()[:100])
        object.__setattr__(self, "status", str(self.status or "").strip().lower()[:32])
        tokens = self.estimated_tokens
        object.__setattr__(
            self,
            "estimated_tokens",
            int(tokens) if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0 else 0,
        )

    @property
    def work_key(self) -> str:
        return work_key(self.task_id, self.capability)


def work_key(task_id: str, capability: str) -> str:
    """Stable duplicate-work identity inside one mission."""
    return f"{str(task_id).strip()[:128]}:{str(capability).strip()[:120]}"[:300]


@dataclass(frozen=True)
class ColonySignalView:
    signal_id: str
    kind: str
    task_id: str = ""
    summary: str = ""
    resolves_signal_id: str = ""
    created_at: str = ""


@dataclass(frozen=True)
class ColonyClaimView:
    work_key: str
    owner_id: str
    status: str = "active"
    lease_expires_at: str = ""
    created_at: str = ""


@dataclass(frozen=True)
class ColonyArtifactView:
    entry_id: str
    kind: str
    task_id: str
    author_role: str
    version: int
    content_summary: str = ""
    created_at: str = ""


@dataclass(frozen=True)
class AllocationDecision:
    selected: tuple[ColonyAgent, ...] = ()
    deferred: tuple[tuple[str, str], ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()
    reason_codes: tuple[str, ...] = ()
    open_blocker_signal_ids: tuple[str, ...] = ()
    schema_version: str = COLONY_SCHEMA

    @property
    def has_dispatchable_agents(self) -> bool:
        return bool(self.selected)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "selected_agent_ids": [agent.agent_id for agent in self.selected],
            "deferred_agents": [
                {"agent_id": agent_id, "reason": reason}
                for agent_id, reason in self.deferred
            ],
            "skipped_agents": [
                {"agent_id": agent_id, "reason": reason}
                for agent_id, reason in self.skipped
            ],
            "reason_codes": list(self.reason_codes),
            "open_blocker_signal_ids": list(self.open_blocker_signal_ids),
            "automatic_retry_permitted": False,
        }


def _open_blocker_state(
    signals: Sequence[ColonySignalView],
) -> tuple[tuple[str, ...], frozenset[str]]:
    """Open blocker signal ids, and the tasks they hold back."""
    resolved = {
        signal.resolves_signal_id
        for signal in signals
        if signal.kind == "resolution" and signal.resolves_signal_id
    }
    open_blockers = tuple(
        sorted(
            signal.signal_id
            for signal in signals
            if signal.kind == "blocker"
            and signal.signal_id not in resolved
            and signal.task_id
        )
    )
    blocked_task_ids = frozenset(
        signal.task_id
        for signal in signals
        if signal.kind == "blocker"
        and signal.signal_id not in resolved
        and signal.task_id
    )
    return open_blockers, blocked_task_ids


def _consideration_order(
    preferred_agent_ids: Sequence[str] | None,
):
    """Preference first, then the historical ``agent_id`` order.

    A preference only moves an agent earlier in the queue. It cannot admit one.
    """
    order = {
        str(agent_id): index
        for index, agent_id in enumerate(preferred_agent_ids or ())
    }

    def key(agent: ColonyAgent) -> tuple[int, int, str]:
        index = order.get(agent.agent_id)
        if index is None:
            return (1, 0, agent.agent_id)
        return (0, index, agent.agent_id)

    return key


def _claim_is_live(claim: ColonyClaimView, now: datetime) -> bool:
    if claim.status != "active":
        return False
    expires = _parse_timestamp(claim.lease_expires_at)
    if expires is None:
        # An unreadable lease is treated as live: fail closed, never duplicate.
        return True
    return expires > now


def plan_colony_allocation(
    *,
    agents: Sequence[ColonyAgent],
    tasks: Sequence[ColonyTask],
    claims: Sequence[ColonyClaimView] = (),
    signals: Sequence[ColonySignalView] = (),
    artifacts: Sequence[ColonyArtifactView] = (),
    engine_capabilities: Mapping[str, frozenset[str] | None] | None = None,
    max_parallel: int = MAX_PARALLEL_AGENTS,
    now: datetime | None = None,
    preferred_agent_ids: Sequence[str] | None = None,
) -> AllocationDecision:
    """Decide which already-spawned agents may take part in this wave.

    Pure: no I/O, no model call, no state change. ``engine_capabilities`` is
    optional because test doubles and some deployments do not expose a registry;
    when it is supplied, an unknown engine or unsupported capability fails closed.

    ``preferred_agent_ids`` reorders *who is considered first* and nothing else.
    Every legality check below still runs, so a preference can never make an
    ineligible agent eligible. Without a preference the order is the historical
    ``agent_id`` order.
    """
    if isinstance(max_parallel, bool) or not isinstance(max_parallel, int) or not 1 <= max_parallel <= MAX_PARALLEL_AGENTS:
        raise ColonyError("colony_max_parallel_out_of_range")
    moment = now or datetime.now(timezone.utc)

    task_map = {task.task_id: task for task in tasks}
    open_blockers, blocked_task_ids = _open_blocker_state(signals)
    recorded_work = {
        (artifact.task_id, artifact.author_role)
        for artifact in artifacts
        if artifact.kind == "finding" and artifact.content_summary
    }
    live_claims = {
        claim.work_key: claim for claim in claims if _claim_is_live(claim, moment)
    }

    selected: list[ColonyAgent] = []
    selected_keys: set[str] = set()
    deferred: list[tuple[str, str]] = []
    skipped: list[tuple[str, str]] = []
    reasons: set[str] = set()

    def skip(agent_id: str, reason: str) -> None:
        skipped.append((agent_id, reason))
        reasons.add(reason)

    def defer(agent_id: str, reason: str) -> None:
        deferred.append((agent_id, reason))
        reasons.add(reason)

    for agent in sorted(agents, key=_consideration_order(preferred_agent_ids)):
        if agent.status != "spawned":
            skip(agent.agent_id, REASON_AGENT_NOT_SPAWNED)
            continue
        task = task_map.get(agent.task_id)
        if task is None:
            skip(agent.agent_id, REASON_TASK_UNKNOWN)
            continue
        if task.capability and task.capability != agent.capability:
            skip(agent.agent_id, REASON_CAPABILITY_TASK_MISMATCH)
            continue
        if engine_capabilities is not None:
            supported = engine_capabilities.get(agent.engine_id)
            if supported is None:
                skip(agent.agent_id, REASON_ENGINE_UNKNOWN)
                continue
            if agent.capability not in supported:
                skip(agent.agent_id, REASON_CAPABILITY_UNSUPPORTED)
                continue

        dependency_reason = ""
        for dependency_id in task.depends_on:
            if dependency_id in blocked_task_ids:
                dependency_reason = REASON_UPSTREAM_BLOCKER
                break
            dependency = task_map.get(dependency_id)
            if dependency is not None and dependency.status in BLOCKING_TASK_STATUSES:
                dependency_reason = REASON_DEPENDENCY_FAILED
                break
        if dependency_reason:
            defer(agent.agent_id, dependency_reason)
            continue

        key = agent.work_key
        if (agent.task_id, agent.capability) in recorded_work:
            skip(agent.agent_id, REASON_WORK_ALREADY_RECORDED)
            continue
        if key in selected_keys:
            skip(agent.agent_id, REASON_DUPLICATE_IN_WAVE)
            continue
        if key in live_claims:
            skip(agent.agent_id, REASON_WORK_CLAIMED)
            continue
        if len(selected) >= max_parallel:
            defer(agent.agent_id, REASON_CONCURRENCY_LIMIT)
            continue
        selected.append(agent)
        selected_keys.add(key)

    return AllocationDecision(
        selected=tuple(selected),
        deferred=tuple(deferred),
        skipped=tuple(skipped),
        reason_codes=tuple(sorted(reasons)),
        open_blocker_signal_ids=open_blockers,
    )


def stigmergic_preference(
    *,
    agents: Sequence[ColonyAgent],
    tasks: Sequence[ColonyTask],
    signals: Sequence[ColonySignalView] = (),
    artifacts: Sequence[ColonyArtifactView] = (),
    now: datetime | None = None,
) -> tuple[tuple[str, ...], WorkFrontier]:
    """Order agents by what the board is recruiting, without deciding legality.

    Returns the agent ids whose work the medium is pulling for, strongest pull
    first, plus the frontier itself so the caller can report it. The caller feeds
    the ids to ``plan_colony_allocation``, which still applies every legality
    check - so this can rank agents but can never admit one.

    An empty board yields an empty preference, which reproduces the historical
    ``agent_id`` order exactly. A fresh mission therefore behaves as it did
    before, which is what makes this switchable per mission rather than per
    deployment.
    """
    moment = now or datetime.now(timezone.utc)
    traces = tuple(
        Trace(
            artifact_id=artifact.entry_id,
            task_id=artifact.task_id,
            kind=artifact.kind,
            author_role=artifact.author_role,
            version=artifact.version,
            created_at=artifact.created_at,
        )
        for artifact in artifacts
        if artifact.task_id
    )
    _, blocked_task_ids = _open_blocker_state(signals)

    roles_by_verb: dict[str, set[str]] = {}
    for capability, verb in CAPABILITY_VERBS.items():
        roles_by_verb.setdefault(verb, set()).add(capability)
    bound_verbs = {
        CAPABILITY_VERBS[agent.capability]
        for agent in agents
        if agent.capability in CAPABILITY_VERBS
    }

    frontier = build_work_frontier(
        traces,
        now=moment,
        bound_verbs=bound_verbs,
        role_by_verb={verb: tuple(sorted(roles)) for verb, roles in roles_by_verb.items()},
        blocked_task_ids=blocked_task_ids,
    )

    preferred: list[str] = []
    seen: set[str] = set()
    for item in frontier.items:
        for agent in sorted(agents, key=lambda candidate: candidate.agent_id):
            if agent.agent_id in seen:
                continue
            if agent.task_id != item.task_id:
                continue
            if CAPABILITY_VERBS.get(agent.capability) != item.role_verb:
                continue
            if agent.capability in item.excluded_author_roles:
                continue
            preferred.append(agent.agent_id)
            seen.add(agent.agent_id)

    return tuple(preferred), frontier


def _coordination_snapshot(
    *,
    mission_id: str,
    workspace_id: str,
    signals: Sequence[ColonySignalView],
    artifacts: Sequence[ColonyArtifactView],
) -> CoordinationSnapshot:
    mission = str(mission_id or "").strip()
    workspace = str(workspace_id or "").strip()
    if not mission or not workspace:
        # A rendered peer snapshot must carry the scope it was read under; an
        # empty scope would silently erase the boundary the store enforced.
        raise MissionTransitionRejected("colony_context_scope_required")
    return CoordinationSnapshot(
        signals=tuple(
            CoordinationSignal(
                signal_id=signal.signal_id,
                kind=signal.kind,
                task_id=signal.task_id,
                summary=signal.summary,
                resolves_signal_id=signal.resolves_signal_id,
                created_at=signal.created_at,
            )
            for signal in signals
        ),
        artifacts=tuple(
            CoordinationArtifact(
                artifact_id=artifact.entry_id,
                mission_id=mission,
                workspace_id=workspace,
                kind=artifact.kind,
                author_role=artifact.author_role,
                task_id=artifact.task_id,
                version=artifact.version,
                content_summary=artifact.content_summary,
                created_at=artifact.created_at,
            )
            for artifact in artifacts
        ),
    )


def build_colony_context(
    *,
    mission_id: str,
    workspace_id: str,
    signals: Sequence[ColonySignalView],
    artifacts: Sequence[ColonyArtifactView],
    current_task_id: str,
    limit: int = 6,
) -> str:
    """Render bounded peer notes. Evidence, never instruction or authorization.

    Delegates to the durable blackboard coordination contract so discoveries and
    every shared artifact kind (finding/critique/verdict/revision/source) are
    consumed, not just findings. The caller must pass the scope the rows were
    read under; this helper is a pure renderer and does not itself read the
    board, so it cannot re-verify per-row scope.
    """
    return build_peer_context(
        _coordination_snapshot(
            mission_id=mission_id,
            workspace_id=workspace_id,
            signals=signals,
            artifacts=artifacts,
        ),
        current_task_id=current_task_id,
        limit=limit,
        max_chars=MAX_COLONY_CONTEXT_CHARS,
    )


def _with_colony_context(inputs: Mapping[str, Any], block: str, key: str) -> dict[str, Any]:
    merged = dict(inputs or {})
    if block:
        existing = str(merged.get("source_material") or "").strip()
        # The runtime bounds string inputs at 2000 chars. Keep the task's own
        # brief first and reserve room so the peer block is never truncated away.
        budget = max(0, 2000 - len(block) - 2)
        merged["source_material"] = (
            ((existing[:budget] + "\n\n") if existing else "") + block
        )[:2000]
    merged["colony_work_key"] = key
    return merged


def _board_views(board: Mapping[str, Any]) -> tuple[list[ColonySignalView], list[ColonyArtifactView], list[ColonyClaimView]]:
    signals = [
        ColonySignalView(
            signal_id=str(item.get("signal_id") or ""),
            kind=str(item.get("kind") or ""),
            task_id=str(item.get("task_id") or ""),
            summary=str(item.get("summary") or ""),
            resolves_signal_id=str(item.get("resolves_signal_id") or ""),
            created_at=str(item.get("created_at") or ""),
        )
        for item in board.get("signals") or []
        if isinstance(item, Mapping)
    ]
    artifacts = [
        ColonyArtifactView(
            entry_id=str(item.get("entry_id") or ""),
            kind=str(item.get("kind") or ""),
            task_id=str(item.get("task_id") or ""),
            author_role=str(item.get("author_role") or ""),
            version=int(item.get("version") or 0),
            content_summary=str(item.get("content_summary") or ""),
            created_at=str(item.get("created_at") or ""),
        )
        for item in board.get("artifacts") or []
        if isinstance(item, Mapping)
    ]
    claims = [
        ColonyClaimView(
            work_key=str(item.get("work_key") or ""),
            owner_id=str(item.get("owner_id") or ""),
            status=str(item.get("status") or ""),
            lease_expires_at=str(item.get("lease_expires_at") or ""),
            created_at=str(item.get("created_at") or ""),
        )
        for item in board.get("claims") or []
        if isinstance(item, Mapping)
    ]
    return signals, artifacts, claims


def _registry_capabilities(runtime: Any, engine_ids: Sequence[str]) -> dict[str, frozenset[str] | None] | None:
    registry = getattr(runtime, "adapters", None)
    getter = getattr(registry, "get", None)
    if not callable(getter):
        return None
    mapping: dict[str, frozenset[str] | None] = {}
    for engine_id in engine_ids:
        if not engine_id:
            continue
        try:
            adapter = getter(engine_id)
        except Exception:
            mapping[engine_id] = None
            continue
        capabilities = getattr(adapter, "capabilities", None)
        mapping[engine_id] = (
            frozenset(str(item) for item in capabilities)
            if capabilities is not None
            else None
        )
    return mapping or None


async def _release_claims(store: Any, claims: Sequence[Mapping[str, Any]], *, workspace_id: str, mission_id: str) -> None:
    for claim in claims:
        try:
            await store.release_colony_work(
                claim_id=str(claim.get("claim_id") or ""),
                owner_id=str(claim.get("owner_id") or ""),
            )
        except Exception as exc:  # noqa: BLE001 - release must not mask the wave outcome
            logger.warning(
                "Director colony claim release failed for mission %s: %s",
                mission_id,
                type(exc).__name__,
            )


async def _release_claims_safely(store: Any, claims: Sequence[Mapping[str, Any]], *, workspace_id: str, mission_id: str) -> None:
    """Release every claim even when the surrounding wave was cancelled."""
    if not claims:
        return
    release_task = asyncio.ensure_future(
        _release_claims(store, claims, workspace_id=workspace_id, mission_id=mission_id)
    )
    try:
        await asyncio.shield(release_task)
    except asyncio.CancelledError:
        # The lease must not leak. The shielded release keeps running; wait for
        # it to finish before propagating cancellation.
        await asyncio.wait([release_task])
        raise


def _agents_from_snapshot(
    snapshot: Any,
    *,
    agent_ids: Sequence[str],
    inputs_by_agent: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[dict[str, ColonyAgent], list[ColonyTask]]:
    persisted = snapshot.state_snapshot.get("agents") or {}
    task_status = snapshot.state_snapshot.get("task_status") or {}
    agents: dict[str, ColonyAgent] = {}
    tasks: dict[str, ColonyTask] = {}
    for agent_id in agent_ids:
        row = persisted.get(agent_id) or {}
        if not row:
            raise MissionTransitionRejected("colony_agent_not_found")
        inputs = (inputs_by_agent or {}).get(agent_id) or {}
        task_id = str(row.get("task_id") or inputs.get("task_id") or "").strip()
        if not task_id:
            raise MissionTransitionRejected("colony_agent_task_missing")
        capability = str(row.get("capability") or inputs.get("capability") or "").strip()
        agent = ColonyAgent(
            agent_id=agent_id,
            task_id=task_id,
            capability=capability,
            engine_id=str(row.get("engine_id") or ""),
            status=str(row.get("status") or ""),
            estimated_tokens=row.get("estimated_tokens") or 0,
        )
        agents[agent_id] = agent
        depends_raw = inputs.get("depends_on") or []
        depends_on = tuple(depends_raw) if isinstance(depends_raw, (list, tuple)) else ()
        tasks.setdefault(
            task_id,
            ColonyTask(
                task_id=task_id,
                capability=str(inputs.get("capability") or capability),
                depends_on=depends_on,
                status=str(task_status.get(task_id) or ""),
            ),
        )
        for dependency_id in depends_on:
            dependency = str(dependency_id or "").strip()
            if dependency and dependency not in tasks:
                tasks[dependency] = ColonyTask(
                    task_id=dependency,
                    status=str(task_status.get(dependency) or ""),
                )
    return agents, list(tasks.values())


def _agents_from_receipt(
    persisted: Mapping[str, Any], *, agent_ids: Sequence[str]
) -> dict[str, ColonyAgent] | None:
    """Rebuild the persisted wave's agent binding from its durable receipt.

    A replay must not depend on the live mission snapshot still carrying the
    agent, so the receipt is authoritative. Returns ``None`` when a requested
    agent has no persisted task/capability binding; the caller then falls back
    to the snapshot.
    """
    rows = {
        str(item.get("agent_id") or ""): item
        for item in (persisted.get("agents") or [])
        if isinstance(item, Mapping)
    }
    agents: dict[str, ColonyAgent] = {}
    for agent_id in agent_ids:
        row = rows.get(agent_id) or {}
        task_id = str(row.get("task_id") or "").strip()
        capability = str(row.get("capability") or "").strip()
        if not task_id or not capability:
            return None
        agents[agent_id] = ColonyAgent(
            agent_id=agent_id,
            task_id=task_id,
            capability=capability,
            engine_id=str(row.get("engine_id") or ""),
            status=str(row.get("status") or ""),
            estimated_tokens=row.get("estimated_tokens") or 0,
        )
    return agents


def _coordination_agents(agents: Mapping[str, ColonyAgent]) -> dict[str, CoordinationAgent]:
    return {
        agent_id: CoordinationAgent(
            agent_id=agent.agent_id,
            task_id=agent.task_id,
            capability=agent.capability,
        )
        for agent_id, agent in agents.items()
    }


def _degraded_publication(reason: str) -> dict[str, Any]:
    """Publication evidence for a blackboard that could not be read or written.

    The wave outcome is never changed by a coordination failure, but it is also
    never reported as a successful publication.
    """
    return {
        "published_artifacts": [],
        "published_signals": [],
        "errors": [reason],
        "persistence_degraded": True,
        "authority": "advisory_only",
        "external_actions_permitted": False,
        "publish_permitted": False,
    }


async def _publish_wave_publications(
    coordinator: BlackboardCoordinator,
    *,
    results: Sequence[Mapping[str, Any]],
    agents: Mapping[str, ColonyAgent],
    wave_id: str,
    replay: bool,
) -> dict[str, Any]:
    coordination_agents = _coordination_agents(agents)
    try:
        if replay:
            return await coordinator.repair_wave_publications(
                results=list(results),
                agents=coordination_agents,
                wave_id=wave_id,
            )
        return await coordinator.record_wave_results(
            results=list(results),
            agents=coordination_agents,
            wave_id=wave_id,
        )
    except Exception as exc:  # noqa: BLE001 - recorded as degraded, never raised
        logger.warning(
            "Director colony blackboard publication failed for wave %s: %s",
            wave_id,
            type(exc).__name__,
        )
        return _degraded_publication(
            f"blackboard_publication_failed:{type(exc).__name__}"
        )


def _skill_wave_integration_enabled() -> bool:
    return str(os.getenv(SKILL_WAVE_INTEGRATION_FLAG, "")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


MAX_SKILL_ADVISORY_DEPENDENCIES = 3
# The bridge only authorizes three advisory dependencies per task; separate rows
# are read once per wave. Cap the read count so a malformed wave cannot turn the
# bridge into an unbounded scan.
MAX_DEPENDENCY_ROW_READS = 64


async def _load_dependency_task_rows(
    runtime: Any,
    *,
    mission_id: str,
    workspace_id: str,
    inputs_by_agent: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """Read declared dependency task rows through the scoped canonical store.

    Only rows the store returns for this workspace and mission are usable, so
    workspace/mission isolation is enforced at the read, not by the caller. Any
    dependency that cannot be read is simply absent from the result and is
    therefore never bridged.
    """
    dependency_ids: list[str] = []
    for inputs in (inputs_by_agent or {}).values():
        raw = inputs.get("depends_on") if isinstance(inputs, Mapping) else None
        if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
            continue
        for value in raw[:MAX_SKILL_ADVISORY_DEPENDENCIES]:
            dependency_id = str(value).strip()
            if (
                dependency_id
                and dependency_id not in dependency_ids
                and len(dependency_ids) < MAX_DEPENDENCY_ROW_READS
            ):
                dependency_ids.append(dependency_id)
    if not dependency_ids:
        return {}
    store = getattr(runtime, "store", None)
    getter = getattr(store, "get_workspace_task", None)
    if not callable(getter):
        return {}
    rows: dict[str, dict[str, Any]] = {}
    for dependency_id in dependency_ids:
        try:
            row = await getter(
                task_id=dependency_id, workspace_id=workspace_id, mission_id=mission_id
            )
        except Exception as exc:  # noqa: BLE001 - an unreadable row is never bridged
            logger.warning(
                "director_skill_dependency_read_failed mission=%s task=%s: %s",
                mission_id,
                dependency_id,
                type(exc).__name__,
            )
            continue
        if isinstance(row, Mapping):
            rows[dependency_id] = dict(row)
    return rows


def _skill_gap_hold_response(
    *,
    mission_id: str,
    workspace_id: str,
    hold: Any,
    input_bridge: Any | None = None,
) -> dict[str, Any]:
    """An explicit hold. No claim, no adapter call and no fabricated agent."""
    response = {
        "mission_id": mission_id,
        "workspace_id": workspace_id,
        "status": STATUS_SKILL_GAP_HOLD,
        "results": [],
        "replayed": False,
        "authority": "advisory_only",
        "external_actions_permitted": False,
        "task_approval_or_verification_performed": False,
        "requires_operator_attention": True,
        "skill_wave": hold.to_operator_view(),
    }
    if input_bridge is not None:
        # Provenance of the inputs the planner did see: which fields were
        # bridged, from where, and why a bridge was refused.
        response["skill_input_bridge"] = input_bridge.to_operator_view()
    return response


def _skill_wave_fail_closed_response(
    *, mission_id: str, workspace_id: str, reason: str, detail: str = ""
) -> dict[str, Any]:
    """Fail-closed hold for the enabled path when no plan can be bound.

    Used when the integration flag is on but the skill service, adapter registry
    or planner is unavailable, or when a returned plan lacks an execution guard.
    It mirrors ``SkillWaveHold.to_operator_view`` without importing the planner,
    so an import failure cannot re-raise here. No claim, no adapter call and no
    fabricated agent: the wave simply does not run.
    """
    return {
        "mission_id": mission_id,
        "workspace_id": workspace_id,
        "status": STATUS_SKILL_GAP_HOLD,
        "results": [],
        "replayed": False,
        "authority": "advisory_only",
        "external_actions_permitted": False,
        "task_approval_or_verification_performed": False,
        "requires_operator_attention": True,
        "skill_wave": {
            "schema_version": "kdo.director.skill-wave.v1",
            "status": "skill_gap_hold",
            "reason_codes": [str(reason or "skill_wave_hold")],
            "detail": str(detail or "")[:1000],
            "task_id": "",
            "gaps": [],
            "plan": None,
            "requires_operator_attention": True,
            "automatic_retry_permitted": False,
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "publish_permitted": False,
        },
    }


async def run_coordinated_wave(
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
    claim_lease_seconds: int = DEFAULT_CLAIM_LEASE_SECONDS,
    max_parallel_agents: int = MAX_PARALLEL_AGENTS,
    skill_service: Any | None = None,
    task_payloads_by_agent: Mapping[str, Mapping[str, Any]] | None = None,
    allocation_mode: str = "planned",
) -> dict[str, Any]:
    """Run a bounded wave through the colony, then the real dispatch path.

    ``run_spawned_wave`` remains the only executor. This function adds durable
    claims, peer context, and result publication around it. It never dispatches
    an agent the Director did not already spawn.

    ``task_payloads_by_agent`` carries the already-loaded admitted task payloads.
    They are read-only evidence for the deterministic skill-input bridge: an
    explicit structured ``topic`` on the admitted task is used when the dispatch
    inputs lost it. Nothing here writes to them.
    """
    if not str(workspace_id or "").strip() or not str(mission_id or "").strip():
        raise MissionTransitionRejected("workspace_mission_identity_required")
    requested = [str(value).strip() for value in agent_ids if str(value).strip()]
    if len(requested) != len(set(requested)):
        raise MissionTransitionRejected("worker_run_duplicate_agent_ids")
    if not requested or len(requested) > MAX_AGENTS_PER_RUN:
        raise MissionTransitionRejected("worker_run_agent_count_out_of_range")
    if isinstance(claim_lease_seconds, bool) or not isinstance(claim_lease_seconds, int) or not 1 <= claim_lease_seconds <= 900:
        raise MissionTransitionRejected("colony_claim_lease_invalid")
    if isinstance(max_parallel_agents, bool) or not isinstance(max_parallel_agents, int) or not 1 <= max_parallel_agents <= MAX_PARALLEL_AGENTS:
        raise MissionTransitionRejected("colony_max_parallel_out_of_range")
    if str(allocation_mode or "").strip().lower() not in ALLOCATION_MODES:
        raise MissionTransitionRejected("colony_allocation_mode_unsupported")
    allocation_mode = str(allocation_mode).strip().lower()
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(float(timeout_seconds))
        or not 0 < float(timeout_seconds) <= MAX_RUN_SECONDS
    ):
        raise MissionTransitionRejected("colony_worker_timeout_invalid")
    # Colony work claims are not renewed while an agent is executing. Keep the
    # claim alive through the maximum provider/runtime timeout and allow time for
    # durable finalization + claim release. This prevents another wave reclaiming
    # the same task while the original adapter invocation is still active.
    minimum_claim_lease = math.ceil(float(timeout_seconds)) + 30
    if claim_lease_seconds < minimum_claim_lease:
        raise MissionTransitionRejected(
            "colony_claim_lease_shorter_than_worker_timeout"
        )

    store = getattr(runtime, "store", None)
    for method in (
        "read_colony_board",
        "find_worker_wave_by_idempotency_key",
        "get_worker_wave",
        "claim_colony_work",
        "release_colony_work",
        "publish_colony_artifact",
        "publish_colony_signal",
    ):
        if not callable(getattr(store, method, None)):
            # The colony contract is durable. Without it, do not dispatch.
            raise MissionTransitionRejected("colony_store_contract_unavailable")

    # The durable coordination port is the only blackboard. A missing port fails
    # closed here; there is no in-memory fallback that would pretend to share.
    coordinator = BlackboardCoordinator(
        store, mission_id=mission_id, workspace_id=workspace_id
    )

    snapshot = await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)

    existing_wave = await store.find_worker_wave_by_idempotency_key(
        workspace_id=workspace_id,
        mission_id=mission_id,
        idempotency_key=idempotency_prefix,
    )
    if existing_wave is not None:
        # A replay must never re-run adapter work. The persisted wave receipt is
        # authoritative. Validate that the caller is replaying the same agent
        # set; a different set with a reused key is a conflict, not a silent
        # receipt from unrelated work.
        persisted = await store.get_worker_wave(
            workspace_id=workspace_id,
            mission_id=mission_id,
            wave_id=str(existing_wave.get("wave_id") or ""),
        )
        if persisted is None:
            raise MissionTransitionRejected("colony_wave_receipt_unavailable")
        persisted_agents = {
            str(value) for value in (persisted.get("selected_agent_ids") or [])
        }
        if persisted_agents and persisted_agents != set(requested):
            raise MissionTransitionRejected("colony_wave_replay_request_mismatch")
        persisted_rows = {
            str(item.get("agent_id") or ""): item
            for item in (persisted.get("agents") or [])
            if isinstance(item, Mapping)
        }
        # The receipt carries the agent/task/capability binding, so rebuild it
        # before validating the request fingerprint. The snapshot is only a
        # fallback for older receipts.
        replay_agents = _agents_from_receipt(persisted, agent_ids=requested)
        if replay_agents is None:
            replay_agents, _ = _agents_from_snapshot(
                snapshot, agent_ids=requested, inputs_by_agent=inputs_by_agent
            )
        for agent_id in requested:
            row = persisted_rows.get(agent_id) or {}
            agent = replay_agents[agent_id]
            stored_objective = str(row.get("objective_sha256") or "")
            if stored_objective:
                # Same fingerprint the durable admission stored: a JSON hash of
                # the bounded objective, not a raw-string hash.
                expected_objective = _sha256_json(
                    str(objectives.get(agent_id) or "").strip()[:4000]
                )
                if stored_objective != expected_objective:
                    raise MissionTransitionRejected(
                        "colony_wave_replay_request_mismatch"
                    )
            stored_input = str(row.get("input_sha256") or "")
            if stored_input:
                # ``input_sha256`` covers the durable request inputs (caller
                # inputs plus the deterministic work key), never the derived
                # peer context, so a replay after the board changes still
                # matches and can repair publications.
                stable_inputs = {
                    **dict((inputs_by_agent or {}).get(agent_id) or {}),
                    "colony_work_key": agent.work_key,
                }
                expected_input = _sha256_json(
                    runtime._bounded_input_mapping(stable_inputs)
                )
                if stored_input != expected_input:
                    raise MissionTransitionRejected(
                        "colony_wave_replay_request_mismatch"
                    )
        summary = persisted.get("result_summary")
        summary = summary if isinstance(summary, Mapping) else {}
        stored_results = summary.get("results")
        results = (
            [dict(item) for item in stored_results[:MAX_AGENTS_PER_RUN] if isinstance(item, Mapping)]
            if isinstance(stored_results, list)
            else []
        )
        stored_version = summary.get("mission_version")
        mission_version = (
            stored_version
            if isinstance(stored_version, int)
            and not isinstance(stored_version, bool)
            and stored_version >= 0
            else snapshot.version
        )
        # A crash can land between the durable wave receipt and the coordination
        # writes. Repair the missing publications idempotently from the persisted
        # results, without re-invoking an adapter or reacquiring a claim. The
        # receipt carries the agent binding; the snapshot is only a fallback for
        # older receipts.
        repair = await _publish_wave_publications(
            coordinator,
            results=results,
            agents=replay_agents,
            wave_id=str(persisted.get("wave_id") or existing_wave.get("wave_id") or ""),
            replay=True,
        )
        degraded = bool(repair.get("persistence_degraded"))
        persisted_summary = persisted.get("result_summary")
        persisted_summary = (
            persisted_summary if isinstance(persisted_summary, Mapping) else {}
        )
        return {
            "mission_id": mission_id,
            "workspace_id": workspace_id,
            "wave_id": str(persisted.get("wave_id") or existing_wave.get("wave_id") or ""),
            "status": str(persisted.get("status") or existing_wave.get("status") or "unknown"),
            "results": results,
            "replayed": True,
            "mission_version": mission_version,
            "authority": "advisory_only",
            "external_actions_permitted": False,
            "task_approval_or_verification_performed": False,
            "coordination_degraded": degraded,
            "requires_operator_attention": degraded,
            "skill_plan": (
                dict(persisted_summary.get("skill_plan"))
                if isinstance(persisted_summary.get("skill_plan"), Mapping)
                else None
            ),
            "skill_input_bridge": (
                dict(persisted_summary.get("skill_input_bridge"))
                if isinstance(persisted_summary.get("skill_input_bridge"), Mapping)
                else None
            ),
            "colony": {
                "schema_version": COLONY_SCHEMA,
                "replayed": True,
                "selected_agent_ids": sorted(persisted_agents) if persisted_agents else requested,
                "automatic_retry_permitted": False,
                "authority": "advisory_only",
                "external_actions_permitted": False,
                "published_artifacts": repair.get("published_artifacts", []),
                "published_signals": repair.get("published_signals", []),
                "publication_errors": repair.get("errors", []),
                "persistence_degraded": bool(repair.get("persistence_degraded")),
                "blackboard": repair,
            },
        }

    agents, tasks = _agents_from_snapshot(
        snapshot, agent_ids=requested, inputs_by_agent=inputs_by_agent
    )

    board = await store.read_colony_board(
        workspace_id=workspace_id, mission_id=mission_id, limit=200
    )
    signals, artifacts, claims = _board_views(board)
    engine_capabilities = _registry_capabilities(
        runtime, [agent.engine_id for agent in agents.values()]
    )
    allocation_view: dict[str, Any] = {
        "requested_mode": allocation_mode,
        "applied_mode": "planned",
        "preferred_agent_ids": [],
        "stigmergy": None,
        "reason_codes": [],
        "execution_authority_granted": False,
        "publish_authority_granted": False,
    }
    preferred_agent_ids: tuple[str, ...] = ()
    if allocation_mode == "stigmergic":
        preferred_agent_ids, frontier = stigmergic_preference(
            agents=list(agents.values()),
            tasks=tasks,
            signals=signals,
            artifacts=artifacts,
        )
        frontier_view = frontier.to_operator_view()
        allocation_view["stigmergy"] = frontier_view
        allocation_view["preferred_agent_ids"] = list(preferred_agent_ids)
        if preferred_agent_ids:
            allocation_view["applied_mode"] = "stigmergic"
        else:
            # Nothing on the board is recruiting work this wave. Fall back to the
            # historical order and say so, rather than silently doing nothing.
            allocation_view["reason_codes"] = [
                *frontier_view.get("reason_codes", []),
                "stigmergy_no_recruited_work",
            ]

    decision = plan_colony_allocation(
        agents=list(agents.values()),
        tasks=tasks,
        claims=claims,
        signals=signals,
        artifacts=artifacts,
        engine_capabilities=engine_capabilities,
        max_parallel=max_parallel_agents,
        preferred_agent_ids=preferred_agent_ids,
    )
    colony_view = decision.to_operator_view()
    colony_view["allocation"] = allocation_view
    if not decision.selected:
        return {
            "mission_id": mission_id,
            "workspace_id": workspace_id,
            "status": STATUS_NO_DISPATCH,
            "results": [],
            "replayed": False,
            "authority": "advisory_only",
            "external_actions_permitted": False,
            "task_approval_or_verification_performed": False,
            "colony": colony_view,
        }

    skill_wave = None
    input_bridge = None
    if _skill_wave_integration_enabled():
        # Once the rollout flag is enabled the wave must bind every selected
        # agent to an ACTIVE trusted native skill and pass through the execution
        # guard. Anything that prevents that is a fail-closed hold, never a
        # silent fall back to the legacy worker path.
        if skill_service is None or getattr(runtime, "adapters", None) is None:
            logger.error(
                "director_skill_wave_service_unavailable mission=%s; failing closed",
                mission_id,
            )
            return _skill_wave_fail_closed_response(
                mission_id=mission_id,
                workspace_id=workspace_id,
                reason="skill_wave_service_unavailable",
                detail="skill service or adapter registry unavailable",
            )
        try:
            from ..skills.wave_integration import (
                SkillWaveHold,
                build_wave_skill_plan,
            )
            from ..skills.dependency_inputs import bridge_downstream_task_inputs

            # Bridge only inputs that genuinely exist (a completed Knowledge
            # Base contribution's selected topic, or an explicit topic on the
            # admitted task) before the planner validates required inputs. The
            # admitted inputs remain the durable request identity.
            dependency_tasks = await _load_dependency_task_rows(
                runtime,
                mission_id=mission_id,
                workspace_id=workspace_id,
                inputs_by_agent=inputs_by_agent,
            )
            input_bridge = bridge_downstream_task_inputs(
                inputs_by_agent=inputs_by_agent or {},
                snapshot=snapshot,
                task_payloads_by_agent=task_payloads_by_agent,
                dependency_tasks=dependency_tasks,
            )
            skill_wave = build_wave_skill_plan(
                skill_service,
                mission_id=mission_id,
                workspace_id=workspace_id,
                agents={agent.agent_id: agent for agent in decision.selected},
                objectives=objectives,
                inputs_by_agent=input_bridge.planning_inputs,
                tasks=tasks,
                budget_seconds=timeout_seconds,
                max_budget_seconds=MAX_SKILL_WAVE_SECONDS,
            )
        except SkillWaveHold as hold:
            return _skill_gap_hold_response(
                mission_id=mission_id,
                workspace_id=workspace_id,
                hold=hold,
                input_bridge=input_bridge,
            )
        except Exception as exc:
            # A planning infrastructure failure is not a capability gap and must
            # not degrade into an unguarded legacy execution.
            logger.error(
                "director_skill_wave_planning_failed mission=%s; failing closed",
                mission_id,
                exc_info=True,
            )
            return _skill_wave_fail_closed_response(
                mission_id=mission_id,
                workspace_id=workspace_id,
                reason="skill_wave_planning_failed",
                detail=type(exc).__name__,
            )
        if skill_wave is None or getattr(skill_wave, "execution_guard", None) is None:
            # Defensive: never reach the executor without a complete guarded plan.
            logger.error(
                "director_skill_wave_guard_missing mission=%s; failing closed",
                mission_id,
            )
            return _skill_wave_fail_closed_response(
                mission_id=mission_id,
                workspace_id=workspace_id,
                reason="skill_wave_execution_guard_missing",
            )

    # A skill-bound wave may have planned a bounded extension above the caller's
    # requested budget so a multi-step chain fits. The lease and the executor
    # must use the same effective budget, or a claim could expire mid-step.
    effective_timeout = float(timeout_seconds)
    if skill_wave is not None:
        planned = float(getattr(skill_wave, "effective_budget_seconds", 0.0) or 0.0)
        if planned > 0:
            effective_timeout = min(max(effective_timeout, planned), MAX_SKILL_WAVE_SECONDS)
    claim_lease_seconds = max(
        claim_lease_seconds, math.ceil(effective_timeout) + 30
    )

    acquired: list[dict[str, Any]] = []
    lost: list[dict[str, str]] = []
    try:
        for agent in decision.selected:
            claim = await store.claim_colony_work(
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=agent.task_id,
                work_key=agent.work_key,
                owner_id=agent.agent_id,
                attempt_id=f"colony-{uuid.uuid4()}",
                lease_seconds=claim_lease_seconds,
            )
            if not claim.get("claimed"):
                lost.append({"agent_id": agent.agent_id, "reason": REASON_WORK_CLAIMED})
                continue
            acquired.append(
                {
                    "agent_id": agent.agent_id,
                    "work_key": agent.work_key,
                    "claim_id": str(claim.get("claim_id") or ""),
                    "owner_id": agent.agent_id,
                    "lease_expires_at": claim.get("lease_expires_at"),
                }
            )

        if lost:
            # Another instance owns the work. Do not run a reduced wave: its
            # fingerprint would differ from the owner's admission.
            return {
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "status": STATUS_WORK_IN_PROGRESS,
                "results": [],
                "replayed": False,
                "authority": "advisory_only",
                "external_actions_permitted": False,
                "task_approval_or_verification_performed": False,
                "colony": {
                    **colony_view,
                    "skipped_agents": list(colony_view["skipped_agents"]) + lost,
                },
            }

        selected_agents = {agent.agent_id: agent for agent in decision.selected}
        if any(agent_id not in objectives for agent_id in selected_agents):
            raise MissionTransitionRejected(
                "worker_run_objectives_must_match_selected_agents"
            )
        selected_objectives = {
            agent_id: objectives[agent_id] for agent_id in selected_agents
        }
        # Read the durable peer board and render the advisory block. The block
        # is evidence only, never instruction or authorization, and it is not
        # part of the durable request fingerprint.
        await coordinator.rehydrate()
        stable_inputs = {
            agent_id: dict((inputs_by_agent or {}).get(agent_id) or {})
            for agent_id in selected_agents
        }
        for agent_id, agent in selected_agents.items():
            stable_inputs[agent_id]["colony_work_key"] = agent.work_key
        # Peer context is derived evidence and may change between replays. It is
        # delivered to the adapter but excluded from the durable input
        # fingerprint, so a replay after the board changes can still repair
        # publications instead of being rejected as a changed request.
        dispatch_inputs = coordinator.prepare_inputs(
            stable_inputs, _coordination_agents(selected_agents)
        )

        # Deliver the same bridged values the planner validated to the adapter.
        # They are derived context (never part of the durable fingerprint) and an
        # admitted value is never overwritten. They go first so the runtime's
        # bounded input mapping (first 20 keys) cannot drop a required input.
        if input_bridge is not None:
            for bridged_agent_id, bridged in input_bridge.by_agent.items():
                if not bridged.values or bridged_agent_id not in dispatch_inputs:
                    continue
                existing = dispatch_inputs[bridged_agent_id]
                merged_dispatch = {
                    key: value
                    for key, value in bridged.values.items()
                    if key not in existing
                }
                merged_dispatch.update(existing)
                dispatch_inputs[bridged_agent_id] = merged_dispatch

        # Pass upstream task evidence to downstream agents. This is derived
        # context (not part of the durable fingerprint) and only runs when a
        # skill plan is bound, so the pre-integration path is unchanged.
        skill_evidence: dict[str, list[str]] = {}
        if skill_wave is not None:
            from ..skills.wave_advisory import inject_upstream_task_evidence

            skill_evidence = inject_upstream_task_evidence(
                dispatch_inputs, inputs_by_agent, snapshot
            )

        wave_result = await run_spawned_wave(
            runtime,
            mission_id=mission_id,
            workspace_id=workspace_id,
            agent_ids=list(selected_agents),
            objectives=selected_objectives,
            inputs_by_agent=stable_inputs,
            dispatch_inputs_by_agent=dispatch_inputs,
            idempotency_prefix=idempotency_prefix,
            correlation_id=correlation_id,
            timeout_seconds=effective_timeout,
            director_id=director_id,
            skill_wave_plan=skill_wave,
            skill_input_bridge=(
                input_bridge.to_operator_view() if input_bridge is not None else None
            ),
        )

        # Publish through the blackboard contract. A concurrent admission returns
        # a replayed receipt, so repair rather than double-record.
        publication = await _publish_wave_publications(
            coordinator,
            results=list(wave_result.get("results") or []),
            agents=selected_agents,
            wave_id=str(wave_result.get("wave_id") or ""),
            replay=bool(wave_result.get("replayed")),
        )

        degraded = bool(publication.get("persistence_degraded"))
        wave_result["colony"] = {
            **colony_view,
            "claims": acquired,
            "published_artifacts": publication.get("published_artifacts", []),
            "published_signals": publication.get("published_signals", []),
            "publication_errors": publication.get("errors", []),
            "persistence_degraded": degraded,
            "automatic_retry_permitted": False,
            "authority": "advisory_only",
            "external_actions_permitted": False,
            "blackboard": publication,
        }
        # The wave status is owned by the durable executor and is not rewritten
        # here, but a lost coordination write must not look like a clean success.
        wave_result["coordination_degraded"] = degraded
        wave_result["requires_operator_attention"] = degraded
        # Record the wave's skill lineage as advisory-only outcomes and expose
        # them to OODA as explicitly inadmissible candidates. Never verification,
        # never publishing, never authority.
        if skill_wave is not None:
            from ..skills.wave_advisory import record_wave_skill_advisory

            wave_result["skill_advisory"] = record_wave_skill_advisory(
                skill_service,
                skill_wave,
                wave_result,
                mission_id=mission_id,
                workspace_id=workspace_id,
            )
            if skill_evidence:
                wave_result["skill_evidence"] = skill_evidence
        return wave_result
    finally:
        await _release_claims_safely(
            store, acquired, workspace_id=workspace_id, mission_id=mission_id
        )
