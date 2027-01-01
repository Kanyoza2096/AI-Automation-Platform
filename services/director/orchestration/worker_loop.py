"""Bounded advisory swarm wave runner.

Executes only agents already durably spawned in a workspace mission. This
module intentionally does not select tools, admit tasks, or grant authority.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import time
from typing import Any, Mapping, Sequence

from .admission_gate import AdmissionRequest, evaluate
from .contracts import contribution_outcome_code
from .dispatch_gate import WaveAgent
from .runtime import MissionOrchestrationRuntime, MissionTaskNotReady
from .state_machine import MissionTransitionRejected
from .workspace_authorization import WorkspaceAuthorizationDenied
from ..skills.contracts import MAX_SKILL_WAVE_SECONDS
from ...telemetry.tracing import boundary_span


MAX_AGENTS_PER_RUN = 4
MAX_RUN_SECONDS = 120.0

# execute_agent forwards the effective timeout to the adapter registry, which
# already bounds the adapter call itself. This outer guard bounds the whole
# advisory execution, including steps that have no timeout of their own
# (capacity-semaphore acquisition, durable writes, a provider call whose await
# never resolves). The small grace lets the runtime's own timeout path finish
# its uncertainty writes before the guard cancels it, so the richer
# outcome_unknown record wins. It stays well inside the colony claim lease,
# which is sized at timeout + 30s.
EXECUTION_GUARD_GRACE_SECONDS = 5.0

SKILL_WAVE_INTEGRATION_FLAG = "KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED"

logger = logging.getLogger(__name__)


def _skill_wave_integration_required() -> bool:
    return str(os.getenv(SKILL_WAVE_INTEGRATION_FLAG, "")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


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


def _wave_outcome_code(result: Mapping[str, Any]) -> str:
    """Map a wave receipt status onto a bounded span outcome code."""
    status = str((result or {}).get("status") or "").strip().lower()
    if status == "completed":
        return "completed"
    if status == "partial":
        return "partial"
    if status in {"needs_reconciliation", "outcome_unknown", "timeout"}:
        return "outcome_unknown"
    return "unknown"


async def run_spawned_wave(
    runtime: MissionOrchestrationRuntime,
    *,
    mission_id: str,
    workspace_id: str,
    agent_ids: Sequence[str],
    objectives: Mapping[str, str],
    inputs_by_agent: Mapping[str, Mapping[str, Any]] | None = None,
    dispatch_inputs_by_agent: Mapping[str, Mapping[str, Any]] | None = None,
    idempotency_prefix: str,
    correlation_id: str,
    timeout_seconds: float = MAX_RUN_SECONDS,
    director_id: str = "director",
    skill_wave_plan: Any | None = None,
    skill_input_bridge: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run a deterministic, bounded set of persisted spawned agents.

    The authenticated caller must establish workspace scope before invoking
    this helper. Every agent is re-read from the durable mission snapshot;
    only its persisted task/engine/capability assignment is trusted.

    ``inputs_by_agent`` is the durable request identity: it is fingerprinted and
    stored as ``input_sha256`` so a replay can be validated. Derived advisory
    context that may change between replays (for example peer blackboard notes)
    must be passed separately in ``dispatch_inputs_by_agent``. It is delivered
    to the adapter but excluded from the fingerprint, so a replay after the
    board changes still matches the original request.

    ``skill_wave_plan`` is an optional plan projected onto these exact agents.
    When supplied, it is validated before any durable admission and the wave
    executes in the plan's dependency groups. It never adds an agent, engine or
    authority; a plan that does not match the selected agents is rejected.
    """
    if not workspace_id or not mission_id:
        raise MissionTransitionRejected("workspace_mission_identity_required")
    idempotency_prefix = str(idempotency_prefix or "").strip()
    if not idempotency_prefix or len(idempotency_prefix) > 120:
        raise MissionTransitionRejected("worker_run_identity_invalid")
    if not correlation_id.strip() or len(correlation_id) > 128:
        raise MissionTransitionRejected("worker_run_correlation_invalid")
    if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(float(timeout_seconds)) or timeout_seconds <= 0):
        raise MissionTransitionRejected("worker_run_timeout_invalid")
    # A skill-bound wave may use the bounded skill-wave ceiling so a multi-step
    # chain fits without truncating any step. When a plan is supplied, its
    # effective budget (derived from the declared critical path) is the floor, so
    # a direct caller cannot accidentally shrink it below what the chain needs.
    # The legacy path stays at 120s.
    if skill_wave_plan is not None:
        wave_ceiling = MAX_SKILL_WAVE_SECONDS
        requested = float(timeout_seconds)
        planned = float(getattr(skill_wave_plan, "effective_budget_seconds", 0.0) or 0.0)
        requested = max(requested, planned) if planned > 0 else requested
        timeout = min(requested, wave_ceiling)
    else:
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
    if set(dispatch_inputs_by_agent or {}) - set(selected):
        raise MissionTransitionRejected(
            "worker_run_dispatch_inputs_outside_selected_agents"
        )

    lock = _mission_wave_lock(workspace_id, mission_id)
    if lock.locked():
        raise MissionTransitionRejected("worker_wave_already_running_for_mission")
    async with lock:
        # One span per bounded wave, the parent of every agent span. It carries
        # the existing correlation id only; no mission/task/workspace identity.
        with boundary_span(
            "director.wave",
            boundary="orchestration.wave",
            component="director",
            attributes={"kdo.correlation_id": correlation_id},
        ) as wave_span:
            result = await _run_wave_locked(
                runtime, mission_id=mission_id, workspace_id=workspace_id,
                selected=selected, objectives=objectives, inputs_by_agent=inputs_by_agent,
                dispatch_inputs_by_agent=dispatch_inputs_by_agent,
                idempotency_prefix=idempotency_prefix, correlation_id=correlation_id,
                timeout=timeout, director_id=director_id,
                skill_wave_plan=skill_wave_plan,
                skill_input_bridge=skill_input_bridge,
            )
            wave_span.outcome(_wave_outcome_code(result))
        return result


def _sha256_json(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _adapter_route_requirement(adapter: Any) -> float | None:
    """Declared minimum seconds the adapter needs for one attempt chain.

    An adapter may declare an explicit ``route_chain`` (its provider fallback
    chain). Otherwise its authoritative ``timeout_seconds`` is the requirement.
    Returns ``None`` when no usable budget is declared, in which case the wave
    cannot make a route decision and leaves it to the adapter's own guard.
    """
    # A gateway with one shared absolute deadline must declare that total
    # budget directly. Summing its per-provider maximums would overstate the
    # required time because every fallback consumes the same remaining budget.
    shared_budget = getattr(adapter, "route_budget_seconds", None)
    if shared_budget is not None:
        try:
            number = float(shared_budget)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) and number > 0 else None

    chain = getattr(adapter, "route_chain", None)
    if chain:
        total = 0.0
        try:
            for attempt in chain:
                value = (
                    attempt.get("timeout_seconds")
                    if isinstance(attempt, Mapping)
                    else attempt
                )
                number = float(value)
                if not math.isfinite(number) or number <= 0:
                    return None
                total += number
        except (TypeError, ValueError):
            return None
        return round(total, 6) if total > 0 else None
    timeout = getattr(adapter, "timeout_seconds", None)
    try:
        number = float(timeout)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _agent_route_budget(runtime: Any, engine_id: str) -> tuple[float, float] | None:
    """Return ``(required_seconds, adapter_budget_seconds)`` for one engine.

    ``None`` when the runtime exposes no adapter registry (test doubles) or the
    engine is not registered; the runtime's own execute path then fails closed.
    """
    registry = getattr(runtime, "adapters", None)
    getter = getattr(registry, "get", None)
    if not callable(getter):
        return None
    try:
        adapter = getter(engine_id)
    except Exception:
        return None
    required = _adapter_route_requirement(adapter)
    if required is None:
        return None
    try:
        adapter_budget = float(getattr(adapter, "timeout_seconds"))
    except (AttributeError, TypeError, ValueError):
        return None
    if not math.isfinite(adapter_budget) or adapter_budget <= 0:
        return None
    return required, adapter_budget


def _skill_wave_groups(
    skill_wave_plan: Any | None, selected: Sequence[str]
) -> tuple[tuple[str, ...], ...] | None:
    """Validate that a skill plan covers exactly the selected agents.

    The plan is advisory composition, never an agent source. A step with no
    spawned agent, or an agent with no step, is rejected before admission.
    """
    if skill_wave_plan is None:
        if _skill_wave_integration_required():
            # The rollout flag is enabled but the executor was reached without a
            # bound plan. That would silently skip the execution guard, so fail
            # closed instead of running the legacy unguarded path.
            raise MissionTransitionRejected("worker_wave_skill_plan_required")
        return None
    if getattr(skill_wave_plan, "execution_guard", None) is None:
        # A plan that is not bound to an execution guard would only decorate the
        # wave with metadata and skip typed validation. Fail closed instead.
        raise MissionTransitionRejected("worker_wave_skill_guard_required")
    groups = getattr(skill_wave_plan, "groups", None)
    if not groups:
        raise MissionTransitionRejected("worker_wave_skill_plan_groups_required")
    flattened = [str(agent_id) for group in groups for agent_id in group]
    if sorted(flattened) != sorted(str(agent_id) for agent_id in selected):
        raise MissionTransitionRejected("worker_wave_skill_plan_agent_coverage_invalid")
    if len(flattened) != len(set(flattened)):
        raise MissionTransitionRejected("worker_wave_skill_plan_duplicate_agent")
    return tuple(tuple(str(agent_id) for agent_id in group) for group in groups)


def _skill_dependency_block_reason(
    step: Any | None,
    step_by_agent: Mapping[str, Any],
    results_by_agent: Mapping[str, Mapping[str, Any]],
) -> str:
    if step is None:
        return ""
    agent_by_step = {item.step_id: agent_id for agent_id, item in step_by_agent.items()}
    for dependency_step_id in getattr(step, "depends_on", ()) or ():
        dependency_agent = agent_by_step.get(dependency_step_id)
        if dependency_agent is None:
            return f"skill_dependency_agent_missing:{dependency_step_id}"
        dependency_result = results_by_agent.get(dependency_agent)
        if dependency_result is None:
            return f"skill_dependency_not_run:{dependency_step_id}"
        if str(dependency_result.get("status") or "") != "completed":
            return f"skill_dependency_not_completed:{dependency_step_id}"
    return ""


async def _run_skill_groups(
    groups: Sequence[Sequence[str]],
    execute: Any,
    *,
    step_by_agent: Mapping[str, Any],
    timeout: float,
    required_by_agent: Mapping[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Run dependency groups in order inside one durable wave budget.

    A step is only started when the remaining budget covers its declared
    requirement. Otherwise it is skipped with an explicit reason; it is never
    truncated below its declaration, which is what produces ``outcome_unknown``.
    """
    deadline = time.monotonic() + float(timeout)
    requirements = required_by_agent or {}
    results_by_agent: dict[str, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    for group in groups:
        runnable: list[tuple[str, float]] = []
        for agent_id in group:
            block_reason = _skill_dependency_block_reason(
                step_by_agent.get(agent_id), step_by_agent, results_by_agent
            )
            if block_reason:
                result = await execute(agent_id, skip_reason=block_reason)
                results_by_agent[agent_id] = result
                ordered.append(result)
                continue
            remaining = deadline - time.monotonic()
            required = requirements.get(agent_id)
            if remaining <= 0 or (required is not None and remaining + 1e-9 < required):
                result = await execute(agent_id, skip_reason="wave_deadline_exhausted")
                results_by_agent[agent_id] = result
                ordered.append(result)
                continue
            runnable.append((agent_id, min(float(timeout), remaining)))
        if not runnable:
            continue
        group_results = await asyncio.gather(
            *(
                execute(agent_id, execution_timeout=execution_timeout)
                for agent_id, execution_timeout in runnable
            )
        )
        for item in group_results:
            results_by_agent[str(item.get("agent_id") or "")] = item
            ordered.append(item)
    return ordered


async def _record_agent_outcome_unknown(
    runtime: MissionOrchestrationRuntime,
    *,
    mission_id: str,
    workspace_id: str,
    wave_id: str,
    agent_id: str,
    agent_idempotency_prefix: str,
    correlation_id: str,
    director_id: str,
    stop_reason: str,
    result_summary: Mapping[str, Any],
) -> None:
    """Persist an uncertain outcome for one claimed agent.

    The wave-agent receipt is authoritative. The mission-agent lifecycle is
    advanced only from ``running``, which is the state execute_agent sets
    immediately before it may invoke an adapter; a ``spawned`` agent proves no
    adapter was called. Every write is best effort: the durable ``dispatching``
    claim is already held by the reconciliation RPC, so a failed write can never
    turn uncertainty into success or trigger a retry.
    """
    try:
        await runtime.store.finish_worker_wave_agent(
            workspace_id=workspace_id, mission_id=mission_id,
            wave_id=wave_id, agent_id=agent_id, status="outcome_unknown",
            result_summary=dict(result_summary), stop_reason=stop_reason,
        )
    except Exception:
        logger.warning(
            "director_worker_wave_uncertain_finish_failed mission=%s wave=%s agent=%s",
            mission_id, wave_id, agent_id, exc_info=True,
        )

    updater = getattr(runtime, "update_agent_status", None)
    if not callable(updater):
        return
    try:
        snapshot = await runtime.load_snapshot(
            mission_id=mission_id, workspace_id=workspace_id
        )
        agent = (snapshot.state_snapshot.get("agents") or {}).get(agent_id) or {}
        if agent.get("status") != "running":
            return
        await updater(
            mission_id=mission_id, workspace_id=workspace_id, agent_id=agent_id,
            status="outcome_unknown",
            idempotency_key=f"{agent_idempotency_prefix}:outcome-unknown",
            correlation_id=correlation_id,
            reason=stop_reason,
            director_id=director_id,
        )
    except Exception:
        logger.warning(
            "director_worker_wave_uncertain_agent_status_failed mission=%s agent=%s",
            mission_id, agent_id, exc_info=True,
        )


async def _run_wave_locked(
    runtime: MissionOrchestrationRuntime, *, mission_id: str, workspace_id: str,
    selected: list[str], objectives: Mapping[str, str],
    inputs_by_agent: Mapping[str, Mapping[str, Any]] | None,
    dispatch_inputs_by_agent: Mapping[str, Mapping[str, Any]] | None,
    idempotency_prefix: str, correlation_id: str, timeout: float, director_id: str,
    skill_wave_plan: Any | None = None,
    skill_input_bridge: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    skill_groups = _skill_wave_groups(skill_wave_plan, selected)
    skill_step_by_agent = (
        dict(getattr(skill_wave_plan, "step_by_agent", {}) or {})
        if skill_wave_plan is not None
        else {}
    )
    skill_guard = (
        getattr(skill_wave_plan, "execution_guard", None)
        if skill_wave_plan is not None
        else None
    )
    snapshot = await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
    agents = snapshot.state_snapshot.get("agents") or {}
    normalized_objectives: dict[str, str] = {}
    normalized_inputs: dict[str, Mapping[str, Any]] = {}
    dispatch_inputs: dict[str, Mapping[str, Any]] = {}
    reservations: list[dict[str, Any]] = []
    route_budgets: dict[str, tuple[float, float]] = {}

    for agent_id in selected:
        agent = agents.get(agent_id) or {}
        if not agent:
            raise MissionTransitionRejected("worker_run_agent_not_found")
        task_id = str(agent.get("task_id") or "")
        if task_id not in set(snapshot.task_ids):
            raise MissionTransitionRejected("worker_run_agent_task_out_of_scope")
        objective = str((objectives or {}).get(agent_id) or "").strip()[:4000]
        if not objective:
            raise MissionTransitionRejected("worker_run_objective_required_per_agent")
        raw_inputs = (inputs_by_agent or {}).get(agent_id) or {}
        bounded_inputs = runtime._bounded_input_mapping(raw_inputs)
        raw_dispatch = (dispatch_inputs_by_agent or {}).get(agent_id)
        dispatch_inputs[agent_id] = (
            bounded_inputs
            if raw_dispatch is None
            else runtime._bounded_input_mapping(raw_dispatch)
        )
        estimated_tokens = int(agent.get("estimated_tokens", 0) or 0)
        normalized_objectives[agent_id] = objective
        normalized_inputs[agent_id] = bounded_inputs
        route = _agent_route_budget(runtime, str(agent.get("engine_id") or ""))
        if route is not None:
            required_seconds, adapter_budget = route
            # The runtime never grants an adapter more than its own timeout, and
            # the wave deadline bounds the whole wave. Truncating an adapter below
            # its declared requirement is what produced the 2026-12-17 incident.
            route_budgets[agent_id] = (required_seconds, min(timeout, adapter_budget))
        reservations.append({
            "agent_id": agent_id,
            "task_id": task_id,
            "engine_id": str(agent.get("engine_id") or ""),
            "capability": str(agent.get("capability") or ""),
            "objective_sha256": _sha256_json(objective),
            "input_sha256": _sha256_json(bounded_inputs),
            "estimated_tokens": estimated_tokens,
        })

    fingerprint_payload = {
        "contract": "director-worker-wave/v1",
        "workspace_id": workspace_id,
        "mission_id": mission_id,
        "correlation_id": correlation_id,
        "agents": sorted(reservations, key=lambda item: item["agent_id"]),
        "timeout_seconds": timeout,
    }
    request_fingerprint = _sha256_json(fingerprint_payload)
    existing_wave = await runtime.store.find_worker_wave_by_idempotency_key(
        workspace_id=workspace_id,
        mission_id=mission_id,
        idempotency_key=idempotency_prefix,
    )
    if existing_wave is None:
        # Replay must return the stored receipt even if a dependency later regresses.
        for reservation in reservations:
            try:
                await runtime.ensure_task_dependencies_ready(
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    task_id=reservation["task_id"],
                )
            except MissionTaskNotReady as exc:
                raise MissionTransitionRejected(
                    f"worker_wave_dependency_not_ready:{exc}"
                ) from exc
    # A skill-bound wave runs under the bounded skill-wave ceiling; the legacy
    # path keeps the 120s cap. The gate must judge against the same ceiling the
    # wave was admitted under, or a valid long chain looks like a policy breach.
    max_run_seconds = MAX_SKILL_WAVE_SECONDS if skill_groups is not None else MAX_RUN_SECONDS
    admission_verdict = evaluate(
        AdmissionRequest(
            mission_id=mission_id,
            workspace_id=workspace_id,
            brief=" ".join(normalized_objectives.values())[:4000] or f"Mission {mission_id}",
            agents=tuple(
                WaveAgent(
                    agent_id=reservation["agent_id"],
                    capability=reservation.get("capability") or "",
                    required_seconds=(route_budgets.get(reservation["agent_id"]) or (None, None))[0],
                    budget_seconds=(route_budgets.get(reservation["agent_id"]) or (None, None))[1],
                )
                for reservation in reservations
            ),
            timeout_seconds=timeout,
            max_run_seconds=max_run_seconds,
            wave_budget_seconds=timeout,
            # This worker has authoritative per-agent adapter budgets, not the
            # ordered provider fallback chain. The dispatch gate validates the
            # former; route-chain deadline planning remains required when a
            # caller supplies actual RouteAttempt records.
            route_chain_required=False,
        )
    )
    if existing_wave is None and not admission_verdict.dispatch_permitted:
        # Enforced at the boundary, before any durable claim exists: a refused
        # wave leaves no partial state and no replayable receipt.
        detail = ",".join(admission_verdict.dispatch_blockers)
        if admission_verdict.route_limited_agent_ids:
            detail += "|route_limited=" + ",".join(admission_verdict.route_limited_agent_ids)
        raise MissionTransitionRejected("worker_wave_dispatch_blocked:" + detail)
    admission = await runtime.store.admit_worker_wave(
        workspace_id=workspace_id,
        mission_id=mission_id,
        idempotency_key=idempotency_prefix,
        request_fingerprint=request_fingerprint,
        correlation_id=correlation_id,
        agents=reservations,
    )
    wave_id = str(admission["wave_id"])
    if admission.get("replayed"):
        # A retry of the HTTP request must never redispatch an existing wave.
        persisted = await runtime.store.get_worker_wave(
            workspace_id=workspace_id, mission_id=mission_id, wave_id=wave_id,
        )
        persisted_summary = (persisted or {}).get("result_summary")
        persisted_summary = (
            persisted_summary if isinstance(persisted_summary, Mapping) else {}
        )
        stored_results = persisted_summary.get("results")
        results = (
            [dict(item) for item in stored_results[:MAX_AGENTS_PER_RUN] if isinstance(item, Mapping)]
            if isinstance(stored_results, list)
            else []
        )
        stored_version = persisted_summary.get("mission_version")
        mission_version = (
            stored_version
            if isinstance(stored_version, int)
            and not isinstance(stored_version, bool)
            and stored_version >= 0
            else snapshot.version
        )
        return {
            "mission_id": mission_id,
            "workspace_id": workspace_id,
            "wave_id": wave_id,
            "status": str((persisted or {}).get("status") or admission.get("status") or "unknown"),
            "results": results,
            "replayed": True,
            "mission_version": mission_version,
            "authority": "advisory_only",
            "external_actions_permitted": False,
            "task_approval_or_verification_performed": False,
            "skill_plan": (
                dict(persisted_summary.get("skill_plan"))
                if isinstance(persisted_summary.get("skill_plan"), Mapping)
                else None
            ),
        }

    semaphore = asyncio.Semaphore(MAX_AGENTS_PER_RUN)

    async def execute(
        agent_id: str,
        *,
        execution_timeout: float | None = None,
        skip_reason: str | None = None,
    ) -> dict[str, Any]:
        step = skill_step_by_agent.get(agent_id)
        skill_meta = (
            {
                "skill_step_id": step.step_id,
                "skill_id": step.skill_id,
                "skill_version": step.skill_version,
            }
            if step is not None
            else {}
        )
        async with semaphore:
            claim = await runtime.store.claim_worker_wave_agent(
                workspace_id=workspace_id, mission_id=mission_id,
                wave_id=wave_id, agent_id=agent_id,
            )
            if not claim.get("claimed"):
                return {
                    "agent_id": agent_id,
                    "status": "not_started",
                    "reason": "durable_agent_claim_not_acquired",
                    **skill_meta,
                }
            if skip_reason:
                # This branch is reached before execute_agent(), so the native
                # adapter has not been invoked. Persist both sides of the
                # lifecycle: the wave receipt and the mission agent record.
                # Leaving the mission agent as "spawned" would make a later
                # Director assessment reuse an identity already reserved by
                # this terminal wave, causing agent_already_reserved.
                await runtime.store.finish_worker_wave_agent(
                    workspace_id=workspace_id, mission_id=mission_id,
                    wave_id=wave_id, agent_id=agent_id, status="failed",
                    result_summary={
                        "status": "not_started",
                        "reason": skip_reason,
                        "adapter_invoked": False,
                        **skill_meta,
                    },
                    stop_reason=skip_reason,
                )
                updater = getattr(runtime, "update_agent_status", None)
                if callable(updater):
                    try:
                        await updater(
                            mission_id=mission_id,
                            workspace_id=workspace_id,
                            agent_id=agent_id,
                            status="failed",
                            idempotency_key=(
                                f"wave:{wave_id}:"
                                f"{hashlib.sha256(agent_id.encode('utf-8')).hexdigest()[:32]}:"
                                "not-started"
                            ),
                            correlation_id=correlation_id,
                            reason=skip_reason,
                            director_id=director_id,
                        )
                    except Exception:
                        # The durable wave receipt still proves the adapter was
                        # not called. The assessment boundary has a second,
                        # idempotent synchronization path before it reuses the
                        # mission roster.
                        logger.exception(
                            "director_worker_wave_not_started_agent_sync_failed "
                            "mission=%s wave=%s agent=%s reason=%s",
                            mission_id, wave_id, agent_id, skip_reason,
                        )
                return {
                    "agent_id": agent_id,
                    "status": "failed",
                    "reason": skip_reason,
                    "adapter_invoked": False,
                    **skill_meta,
                }
            effective_timeout = timeout if execution_timeout is None else execution_timeout
            route = route_budgets.get(agent_id)
            if route is not None:
                # The wave deadline is not the adapter's execution budget.
                # Pass the route's admitted budget through to execute_agent so
                # the timeout receipt reports the same bound the gate approved.
                effective_timeout = min(float(effective_timeout), float(route[1]))
            agent_idempotency_prefix = (
                f"wave:{wave_id}:{hashlib.sha256(agent_id.encode('utf-8')).hexdigest()[:32]}"
            )
            guard_timeout = float(effective_timeout) + EXECUTION_GUARD_GRACE_SECONDS
            try:
                execute_kwargs: dict[str, Any] = {
                    "mission_id": mission_id,
                    "workspace_id": workspace_id,
                    "agent_id": agent_id,
                    "objective": normalized_objectives[agent_id],
                    "inputs": dispatch_inputs[agent_id],
                    "idempotency_prefix": agent_idempotency_prefix,
                    "correlation_id": correlation_id,
                    "timeout_seconds": effective_timeout,
                    "director_id": director_id,
                }
                if skill_guard is not None:
                    execute_kwargs["skill_guard"] = skill_guard
                # One span per agent execution, a child of the wave span. The
                # adapter span nests inside it. Classification is by exception
                # type only; the message is never exported.
                with boundary_span(
                    "director.agent.execute",
                    boundary="orchestration.agent",
                    component="director",
                    attributes={"kdo.correlation_id": correlation_id},
                ) as agent_span:
                    try:
                        contribution = await asyncio.wait_for(
                            runtime.execute_agent(**execute_kwargs), timeout=guard_timeout
                        )
                    except BaseException as exc:  # noqa: BLE001 - span bookkeeping, re-raised
                        agent_span.outcome_from_exception(exc)
                        raise
                    agent_span.outcome(contribution_outcome_code(contribution))
            except asyncio.TimeoutError:
                # The adapter may already have reached a provider. A timeout is
                # never evidence of success or of no side effect, so the agent
                # is recorded as outcome_unknown for operator reconciliation and
                # is never retried automatically.
                stop_reason = "adapter_timeout_outcome_requires_reconciliation"
                result_summary = {
                    "status": "timeout",
                    "reason": "worker_run_timeout",
                    "timeout_seconds": effective_timeout,
                    "reconciliation_required": True,
                    "automatic_retry_permitted": False,
                }
                await _record_agent_outcome_unknown(
                    runtime, mission_id=mission_id, workspace_id=workspace_id,
                    wave_id=wave_id, agent_id=agent_id,
                    agent_idempotency_prefix=agent_idempotency_prefix,
                    correlation_id=correlation_id, director_id=director_id,
                    stop_reason=stop_reason, result_summary=result_summary,
                )
                return {
                    "agent_id": agent_id, "status": "timeout",
                    "reason": "worker_run_timeout",
                    "reconciliation_required": True,
                    "automatic_retry_permitted": False,
                    **skill_meta,
                }
            except asyncio.CancelledError:
                # Client disconnect or process shutdown is not proof that the
                # adapter did no work. Record the same uncertainty, but never
                # swallow the cancellation: shield the write, then re-raise.
                persist_task = asyncio.ensure_future(
                    _record_agent_outcome_unknown(
                        runtime, mission_id=mission_id, workspace_id=workspace_id,
                        wave_id=wave_id, agent_id=agent_id,
                        agent_idempotency_prefix=agent_idempotency_prefix,
                        correlation_id=correlation_id, director_id=director_id,
                        stop_reason=(
                            "worker_run_cancelled_outcome_requires_reconciliation"
                        ),
                        result_summary={
                            "status": "cancelled",
                            "reason": "worker_run_cancelled",
                            "timeout_seconds": effective_timeout,
                            "reconciliation_required": True,
                            "automatic_retry_permitted": False,
                        },
                    )
                )
                try:
                    await asyncio.shield(persist_task)
                except asyncio.CancelledError:
                    await asyncio.wait([persist_task])
                    raise
                raise
            except WorkspaceAuthorizationDenied as exc:
                # The claim exists, but policy denied execution before any
                # agent event or adapter invocation. This is a known non-success.
                await runtime.store.finish_worker_wave_agent(
                    workspace_id=workspace_id, mission_id=mission_id,
                    wave_id=wave_id, agent_id=agent_id, status="failed",
                    result_summary={"error_type": type(exc).__name__, "reason": exc.reason},
                    stop_reason=f"workspace_authorization_denied:{exc.reason}",
                )
                return {"agent_id": agent_id, "status": "failed", "reason": exc.reason, **skill_meta}
            except MissionTransitionRejected as exc:
                # A deterministic runtime/policy rejection is a known non-success.
                reason = str(exc)[:200] or type(exc).__name__
                await runtime.store.finish_worker_wave_agent(
                    workspace_id=workspace_id, mission_id=mission_id,
                    wave_id=wave_id, agent_id=agent_id, status="failed",
                    result_summary={"error_type": type(exc).__name__, "reason": reason},
                    stop_reason=f"advisory_agent_rejected:{reason}",
                )
                return {"agent_id": agent_id, "status": "failed", "reason": reason, **skill_meta}
            except Exception as exc:
                # Once a durable claim exists, an adapter/runtime exception may
                # occur after provider dispatch. Preserve uncertainty; never
                # relabel it as a confirmed failure or permit automatic replay.
                await runtime.store.finish_worker_wave_agent(
                    workspace_id=workspace_id, mission_id=mission_id,
                    wave_id=wave_id, agent_id=agent_id, status="outcome_unknown",
                    result_summary={"error_type": type(exc).__name__},
                    stop_reason=f"advisory_adapter_outcome_unknown:{type(exc).__name__}",
                )
                return {"agent_id": agent_id, "status": "outcome_unknown", "reason": type(exc).__name__, **skill_meta}

            skill_execution = None
            source_metadata = getattr(contribution, "source_metadata", None)
            if isinstance(source_metadata, Mapping):
                raw_skill_execution = source_metadata.get("skill_execution")
                if isinstance(raw_skill_execution, Mapping):
                    skill_execution = dict(raw_skill_execution)
            status = "completed" if contribution.status == "completed" else "failed"
            stop_reason = None if status == "completed" else "advisory_contribution_not_completed"
            if skill_execution is not None and not bool(skill_execution.get("output_valid", True)):
                # The adapter returned, but its output violated the skill's
                # declared output contract. Record it as a failed step; never
                # retry and never treat it as a usable contribution.
                status = "failed"
                stop_reason = "skill_output_schema_invalid:" + ",".join(
                    str(item) for item in (skill_execution.get("reason_codes") or ())
                )
            summary = {
                "status": status,
                "contribution_status": contribution.status,
                "summary": str(contribution.summary or "")[:2000],
                "confidence": contribution.confidence,
                "evidence_count": len(contribution.evidence or []),
                "limitations": list(contribution.limitations or [])[:20],
                **skill_meta,
                **({"skill_execution": skill_execution} if skill_execution is not None else {}),
            }
            try:
                # Evidence/outcome persistence boundary. A child of the wave
                # span (the agent span has already closed); success means the
                # durable acknowledgement landed.
                with boundary_span(
                    "director.outcome.persist",
                    boundary="persistence.outcome",
                    component="director",
                    attributes={"kdo.correlation_id": correlation_id},
                ) as persist_span:
                    try:
                        await runtime.store.finish_worker_wave_agent(
                            workspace_id=workspace_id, mission_id=mission_id,
                            wave_id=wave_id, agent_id=agent_id,
                            status=status, result_summary=summary,
                            stop_reason=stop_reason,
                        )
                    except BaseException as exc:  # noqa: BLE001 - re-raised unchanged
                        persist_span.outcome_from_exception(exc)
                        raise
                    persist_span.outcome("ok")
            except Exception:
                # The adapter returned, but durable acknowledgement is uncertain.
                # Leave the persisted claim unresolved for reconciliation; never
                # relabel it failed or invoke the adapter a second time.
                return {"agent_id": agent_id, "status": "outcome_unknown",
                        "reason": "durable_result_acknowledgement_unknown", **summary}
            return {"agent_id": agent_id, "status": status, **summary}

    if skill_groups is None:
        results = await asyncio.gather(*(execute(agent_id) for agent_id in selected))
    else:
        # The declared floor for each step is the larger of its adapter route
        # requirement and its skill manifest timeout. A step is skipped rather
        # than truncated when the remaining wave budget cannot cover it.
        required_by_agent: dict[str, float] = {}
        for agent_id in selected:
            floor = 0.0
            route = route_budgets.get(agent_id)
            if route is not None:
                floor = max(floor, float(route[0]))
            step = skill_step_by_agent.get(agent_id)
            step_timeout = getattr(step, "timeout_seconds", None)
            if step_timeout is not None:
                floor = max(floor, float(step_timeout))
            if floor > 0:
                required_by_agent[agent_id] = floor
        results = await _run_skill_groups(
            skill_groups,
            execute,
            step_by_agent=skill_step_by_agent,
            timeout=timeout,
            required_by_agent=required_by_agent,
        )
    final_snapshot = await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
    route_budget_view = [
        {
            "agent_id": agent_id,
            "required_seconds": required_seconds,
            "effective_budget_seconds": effective_budget,
        }
        for agent_id, (required_seconds, effective_budget) in sorted(route_budgets.items())
    ]
    wave_summary = {
        "results": results,
        "mission_version": final_snapshot.version,
        "wave_budget_seconds": timeout,
        "wave_budget_ceiling_seconds": max_run_seconds,
        "authority": "advisory_only",
        "external_actions_permitted": False,
        "advisory_agent_ids": list(admission_verdict.advisory_agent_ids),
        "capability_limitations": [
            {"agent_id": agent_id, "limitation": limitation}
            for agent_id, limitation in admission_verdict.capability_limitations
        ],
        "route_budget": route_budget_view,
    }
    if skill_wave_plan is not None and callable(getattr(skill_wave_plan, "to_operator_view", None)):
        wave_summary["skill_plan"] = skill_wave_plan.to_operator_view()
    if skill_input_bridge is not None:
        wave_summary["skill_input_bridge"] = dict(skill_input_bridge)
    finalized = await runtime.store.finalize_worker_wave(
        workspace_id=workspace_id, mission_id=mission_id,
        wave_id=wave_id, result_summary=wave_summary,
    )
    return {
        "mission_id": mission_id,
        "workspace_id": workspace_id,
        "wave_id": wave_id,
        "status": finalized.get("status", "needs_reconciliation"),
        "results": results,
        "mission_version": final_snapshot.version,
        "replayed": False,
        "wave_budget_seconds": timeout,
        "wave_budget_ceiling_seconds": max_run_seconds,
        "authority": "advisory_only",
        "external_actions_permitted": False,
        "task_approval_or_verification_performed": False,
        "advisory_agent_ids": list(admission_verdict.advisory_agent_ids),
        "capability_limitations": [
            {"agent_id": agent_id, "limitation": limitation}
            for agent_id, limitation in admission_verdict.capability_limitations
        ],
        "route_budget": route_budget_view,
        **(
            {"skill_plan": skill_wave_plan.to_operator_view()}
            if skill_wave_plan is not None and callable(getattr(skill_wave_plan, "to_operator_view", None))
            else {}
        ),
        **({"skill_input_bridge": dict(skill_input_bridge)} if skill_input_bridge is not None else {}),
    }
