"""Bounded adaptive allocation for Director specialist swarms.

``plan_swarm`` already bounds a roster by complexity, task coverage, per-task
diversity, concurrency and tokens. What it cannot do is use what the colony has
actually observed: a specialist that repeatedly returns weak artifacts ranks
exactly like one that returns strong ones, and a specialist with no history can
be starved forever by peers that happen to have one.

This module adds a *bounded, explainable and reversible* adaptive ranking layer
over that existing selector. It never changes the set of legal candidates, never
raises a limit, never spawns, never writes to a store and never grants authority.

Authority boundary (non-negotiable):

* allocation is advice. ``execution_authority_granted`` and
  ``grants_publish_authority`` are always ``False``;
* only *verified* and *graded-but-independent* signals may move a ranking, and a
  graded signal moves it by a strictly smaller weight than a verified one;
* unverified, self-produced, non-independent, stale, out-of-scope, duplicate,
  sample-less or malformed signals contribute exactly zero and are reported;
* the adaptive shift is clamped to ``max_priority_shift`` so it can never
  overwhelm the operator's base priority or the hard mission ceilings;
* disabling adaptation reproduces the deterministic ``plan_swarm`` result.

Nothing here calls a model, reads the network, or mutates mission state.
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Protocol

from .swarm_planning import SwarmCandidate, SwarmLimits, SwarmPlan, plan_swarm

ADAPTIVE_ALLOCATION_SCHEMA = "kdo.director.adaptive-allocation.v1"

TRUST_VERIFIED = "verified"
TRUST_GRADED = "graded"
TRUST_UNVERIFIED = "unverified"
TRUST_TIERS = frozenset({TRUST_VERIFIED, TRUST_GRADED, TRUST_UNVERIFIED})

# A graded (learning-label) signal is not verification and may only nudge the
# ranking. A verified signal may move it fully, but the total is still clamped.
VERIFIED_WEIGHT = 1.0
GRADED_WEIGHT = 0.3

# Confidence grows with the number of observations but never reaches 1.0, so a
# single lucky outcome cannot dominate an established record.
SAMPLE_PRIOR = 4.0
MAX_SAMPLE_COUNT = 1_000_000

# Reason codes (stable strings; tests and operators depend on them).
REASON_ADAPTATION_DISABLED = "adaptation_disabled"
REASON_EXPLORATION = "exploration_no_signal"
REASON_STARVATION = "starvation_guard"
REASON_RETRY_CAP = "retry_cap"
REASON_ENGINE_UNAVAILABLE = "engine_unavailable"
REASON_TIME_CAP = "time_cap"
REASON_SPEND_CAP = "spend_cap"
REASON_ENGINE_SELECTION_CAP = "engine_selection_cap"
REASON_SIGNAL_STALE = "signal_stale"
REASON_SIGNAL_SELF = "self_signal_ignored"
REASON_SIGNAL_NOT_INDEPENDENT = "signal_not_independent"
REASON_SIGNAL_UNVERIFIED = "unverified_signal_ignored"
REASON_SIGNAL_NO_SAMPLES = "signal_no_samples"
REASON_SIGNAL_DUPLICATE = "signal_duplicate_ignored"
REASON_SIGNAL_WORKSPACE = "signal_workspace_mismatch"
REASON_SIGNAL_MISSION = "signal_mission_mismatch"
REASON_SIGNAL_ENGINE = "signal_engine_mismatch"
REASON_SIGNAL_CAPABILITY = "signal_capability_mismatch"
REASON_SIGNAL_INVALID = "signal_invalid_dropped"
REASON_SIGNAL_LIMIT = "signal_limit_reached"


class AdaptiveAllocationError(ValueError):
    """An adaptive allocation input was malformed or unsafe."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _text(value: Any, *, name: str, limit: int = 200, allow_empty: bool = False) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw and not allow_empty:
        raise AdaptiveAllocationError(f"{name}_required")
    if len(raw) > limit:
        raise AdaptiveAllocationError(f"{name}_too_long")
    return raw


def _capability(value: Any, *, name: str = "capability") -> str:
    raw = _text(value, name=name, limit=128)
    if not raw or not raw[0].islower():
        raise AdaptiveAllocationError(f"{name}_invalid")
    allowed = set("abcdefghijklmnopqrstuvwxyz0123456789_.:-")
    if any(char not in allowed for char in raw):
        raise AdaptiveAllocationError(f"{name}_invalid")
    return raw


def _finite(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AdaptiveAllocationError(f"{name}_invalid")
    number = float(value)
    if not math.isfinite(number):
        raise AdaptiveAllocationError(f"{name}_invalid")
    return number


def _non_negative_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AdaptiveAllocationError(f"{name}_invalid")
    return value


def _positive_int(value: Any, *, name: str) -> int:
    number = _non_negative_int(value, name=name)
    if number < 1:
        raise AdaptiveAllocationError(f"{name}_invalid")
    return number


def _parse_timestamp(value: Any, *, name: str) -> datetime:
    raw = _text(value, name=name, limit=64)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AdaptiveAllocationError(f"{name}_invalid") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class PerformanceSignal:
    """One observed performance signal, scoped to a workspace and capability.

    ``trust`` is the only field that decides how much weight the signal carries.
    A producer may *claim* ``verified``; the allocation layer still refuses to
    treat it as publish authority, and an operator-facing view always states
    that allocation is advisory.
    """

    capability: str
    engine_id: str
    workspace_id: str
    source: str
    trust: str
    score: float
    sample_count: int
    observed_at: str
    produced_by: str
    mission_id: str | None = None
    independent: bool = True
    reason_codes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "capability", _capability(self.capability))
        object.__setattr__(self, "engine_id", _text(self.engine_id, name="signal_engine_id", limit=100))
        object.__setattr__(self, "workspace_id", _text(self.workspace_id, name="signal_workspace_id", limit=128))
        if self.mission_id is not None:
            object.__setattr__(self, "mission_id", _text(self.mission_id, name="signal_mission_id", limit=128))
        object.__setattr__(self, "source", _text(self.source, name="signal_source", limit=80))
        if self.trust not in TRUST_TIERS:
            raise AdaptiveAllocationError("signal_trust_invalid")
        score = _finite(self.score, name="signal_score")
        if not 0.0 <= score <= 1.0:
            raise AdaptiveAllocationError("signal_score_out_of_range")
        object.__setattr__(self, "score", score)
        if isinstance(self.sample_count, bool) or not isinstance(self.sample_count, int):
            raise AdaptiveAllocationError("signal_sample_count_invalid")
        if self.sample_count < 0 or self.sample_count > MAX_SAMPLE_COUNT:
            raise AdaptiveAllocationError("signal_sample_count_out_of_range")
        object.__setattr__(self, "observed_at", _text(self.observed_at, name="signal_observed_at", limit=64))
        _parse_timestamp(self.observed_at, name="signal_observed_at")
        object.__setattr__(self, "produced_by", _text(self.produced_by, name="signal_produced_by", limit=100))
        if not isinstance(self.independent, bool):
            raise AdaptiveAllocationError("signal_independent_invalid")
        object.__setattr__(
            self,
            "reason_codes",
            tuple(str(code).strip()[:120] for code in self.reason_codes if str(code).strip())[:16],
        )


class PerformanceSignalProvider(Protocol):
    def signals_for(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        engine_id: str,
        capability: str,
    ) -> Sequence[PerformanceSignal]:
        ...


@dataclass(frozen=True)
class MissionAllocationLimits:
    """Hard per-mission ceilings for one adaptive allocation.

    ``None`` means "no ceiling configured" and is never treated as unlimited
    permission: it only means this layer adds no additional constraint beyond the
    caps already enforced by ``plan_swarm``.
    """

    max_agents: int = 8
    max_parallel_agents: int = 4
    max_agents_per_task: int = 3
    max_total_estimated_tokens: int = 12000
    max_total_cost_usd: float | None = None
    max_attempts_per_agent: int | None = None
    max_wall_seconds: float | None = None
    max_selections_per_engine: int | None = None
    max_priority_shift: int = 10
    signal_ttl_seconds: float | None = 86400.0
    exploration_bonus: int = 3
    starvation_step: int = 2
    starvation_bonus_cap: int = 5
    max_signals_per_candidate: int = 16

    def __post_init__(self) -> None:
        for name in ("max_agents", "max_parallel_agents", "max_agents_per_task", "max_total_estimated_tokens"):
            _positive_int(getattr(self, name), name=f"limits_{name}")
        if self.max_parallel_agents > self.max_agents:
            raise AdaptiveAllocationError("limits_max_parallel_exceeds_max_agents")
        if self.max_agents_per_task > self.max_agents:
            raise AdaptiveAllocationError("limits_max_per_task_exceeds_max_agents")
        if self.max_total_cost_usd is not None:
            cost = _finite(self.max_total_cost_usd, name="limits_max_total_cost_usd")
            if cost <= 0:
                raise AdaptiveAllocationError("limits_max_total_cost_usd_invalid")
        if self.max_attempts_per_agent is not None:
            _positive_int(self.max_attempts_per_agent, name="limits_max_attempts_per_agent")
        if self.max_wall_seconds is not None:
            seconds = _finite(self.max_wall_seconds, name="limits_max_wall_seconds")
            if seconds <= 0:
                raise AdaptiveAllocationError("limits_max_wall_seconds_invalid")
        if self.max_selections_per_engine is not None:
            _positive_int(self.max_selections_per_engine, name="limits_max_selections_per_engine")
        _non_negative_int(self.max_priority_shift, name="limits_max_priority_shift")
        if self.signal_ttl_seconds is not None:
            ttl = _finite(self.signal_ttl_seconds, name="limits_signal_ttl_seconds")
            if ttl <= 0:
                raise AdaptiveAllocationError("limits_signal_ttl_seconds_invalid")
        _non_negative_int(self.exploration_bonus, name="limits_exploration_bonus")
        _non_negative_int(self.starvation_step, name="limits_starvation_step")
        _non_negative_int(self.starvation_bonus_cap, name="limits_starvation_bonus_cap")
        _positive_int(self.max_signals_per_candidate, name="limits_max_signals_per_candidate")


@dataclass(frozen=True)
class SignalContribution:
    source: str
    trust: str
    applied_weight: float
    contribution: int
    observed_at: str
    reason_codes: tuple[str, ...] = ()

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "trust": self.trust,
            "applied_weight": round(self.applied_weight, 4),
            "contribution": self.contribution,
            "observed_at": self.observed_at,
            "reason_codes": list(self.reason_codes),
        }


@dataclass(frozen=True)
class AllocationScore:
    agent_id: str
    task_id: str
    engine_id: str
    capability: str
    base_priority: int
    adaptive_shift: int
    effective_priority: int
    usable_samples: int
    contributions: tuple[SignalContribution, ...] = ()
    reason_codes: tuple[str, ...] = ()

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "task_id": self.task_id,
            "engine_id": self.engine_id,
            "capability": self.capability,
            "base_priority": self.base_priority,
            "adaptive_shift": self.adaptive_shift,
            "effective_priority": self.effective_priority,
            "usable_samples": self.usable_samples,
            "reason_codes": list(self.reason_codes),
            "contributions": [item.to_operator_view() for item in self.contributions],
        }


@dataclass(frozen=True)
class AdaptiveAllocationPlan:
    swarm_plan: SwarmPlan
    scores: tuple[AllocationScore, ...]
    selected_agent_ids: tuple[str, ...]
    deferred_agent_ids: tuple[str, ...]
    adaptation_enabled: bool
    reason_codes: tuple[str, ...] = ()
    schema_version: str = ADAPTIVE_ALLOCATION_SCHEMA

    @property
    def execution_authority_granted(self) -> bool:
        return False

    @property
    def grants_publish_authority(self) -> bool:
        return False

    @property
    def selected(self) -> tuple[SwarmCandidate, ...]:
        return self.swarm_plan.selected

    @property
    def deferred(self) -> tuple[SwarmCandidate, ...]:
        return self.swarm_plan.deferred

    @property
    def estimated_tokens(self) -> int:
        return self.swarm_plan.estimated_tokens

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "adaptation_enabled": self.adaptation_enabled,
            "selected_agent_ids": list(self.selected_agent_ids),
            "deferred_agent_ids": list(self.deferred_agent_ids),
            "estimated_tokens": self.estimated_tokens,
            "target_agent_count": self.swarm_plan.target_agent_count,
            "reason_codes": list(self.reason_codes),
            "rationale": list(self.swarm_plan.rationale),
            "scores": [item.to_operator_view() for item in self.scores],
            "authority": "advisory_only",
            "execution_authority_granted": self.execution_authority_granted,
            "grants_publish_authority": self.grants_publish_authority,
        }


def _signal_weight(
    signal: PerformanceSignal,
    *,
    candidate: SwarmCandidate,
    workspace_id: str,
    mission_id: str,
    now: datetime,
    ttl_seconds: float | None,
) -> tuple[float, tuple[str, ...]]:
    """Return (applied_weight, reasons). Zero weight is always reported."""

    if signal.workspace_id != workspace_id:
        return 0.0, (REASON_SIGNAL_WORKSPACE,)
    if signal.mission_id not in (None, mission_id):
        return 0.0, (REASON_SIGNAL_MISSION,)
    if signal.engine_id != candidate.engine_id:
        return 0.0, (REASON_SIGNAL_ENGINE,)
    if signal.capability != candidate.capability:
        return 0.0, (REASON_SIGNAL_CAPABILITY,)
    if signal.produced_by == candidate.engine_id:
        # A specialist cannot promote itself with its own completion report.
        return 0.0, (REASON_SIGNAL_SELF,)
    if not signal.independent:
        return 0.0, (REASON_SIGNAL_NOT_INDEPENDENT,)
    if signal.trust == TRUST_UNVERIFIED:
        return 0.0, (REASON_SIGNAL_UNVERIFIED,)
    if signal.sample_count <= 0:
        return 0.0, (REASON_SIGNAL_NO_SAMPLES,)
    if ttl_seconds is not None:
        observed = _parse_timestamp(signal.observed_at, name="signal_observed_at")
        if (now - observed).total_seconds() > ttl_seconds:
            return 0.0, (REASON_SIGNAL_STALE,)
    if signal.trust == TRUST_VERIFIED:
        return VERIFIED_WEIGHT, ()
    return GRADED_WEIGHT, ()


def _score_candidate(
    candidate: SwarmCandidate,
    raw_signals: Sequence[Any],
    *,
    workspace_id: str,
    mission_id: str,
    limits: MissionAllocationLimits,
    now: datetime,
    adaptation_enabled: bool,
    prior_deferral_counts: Mapping[str, int],
) -> AllocationScore:
    reasons: list[str] = []
    contributions: list[SignalContribution] = []
    seen: set[tuple[Any, ...]] = set()
    points = 0.0
    usable_samples = 0
    processed = 0

    for raw in raw_signals:
        if processed >= limits.max_signals_per_candidate:
            reasons.append(REASON_SIGNAL_LIMIT)
            break
        processed += 1
        if not isinstance(raw, PerformanceSignal):
            contributions.append(
                SignalContribution(
                    source="unknown",
                    trust=TRUST_UNVERIFIED,
                    applied_weight=0.0,
                    contribution=0,
                    observed_at="",
                    reason_codes=(REASON_SIGNAL_INVALID,),
                )
            )
            reasons.append(REASON_SIGNAL_INVALID)
            continue

        dedupe_key = (
            raw.source,
            raw.trust,
            raw.engine_id,
            raw.capability,
            raw.observed_at,
            round(raw.score, 6),
            raw.sample_count,
        )
        if dedupe_key in seen:
            contributions.append(
                SignalContribution(
                    source=raw.source,
                    trust=raw.trust,
                    applied_weight=0.0,
                    contribution=0,
                    observed_at=raw.observed_at,
                    reason_codes=(REASON_SIGNAL_DUPLICATE,),
                )
            )
            reasons.append(REASON_SIGNAL_DUPLICATE)
            continue
        seen.add(dedupe_key)

        weight, signal_reasons = _signal_weight(
            raw,
            candidate=candidate,
            workspace_id=workspace_id,
            mission_id=mission_id,
            now=now,
            ttl_seconds=limits.signal_ttl_seconds,
        )
        contribution = 0
        if weight > 0.0:
            confidence = raw.sample_count / (raw.sample_count + SAMPLE_PRIOR)
            contribution = int(
                round(
                    weight
                    * confidence
                    * (raw.score - 0.5)
                    * 2.0
                    * float(limits.max_priority_shift)
                )
            )
            points += contribution
            usable_samples += raw.sample_count
        contributions.append(
            SignalContribution(
                source=raw.source,
                trust=raw.trust,
                applied_weight=weight,
                contribution=contribution,
                observed_at=raw.observed_at,
                reason_codes=signal_reasons,
            )
        )
        reasons.extend(signal_reasons)

    if not adaptation_enabled:
        return AllocationScore(
            agent_id=candidate.agent_id,
            task_id=candidate.task_id,
            engine_id=candidate.engine_id,
            capability=candidate.capability,
            base_priority=candidate.priority,
            adaptive_shift=0,
            effective_priority=candidate.priority,
            usable_samples=usable_samples,
            contributions=tuple(contributions),
            reason_codes=tuple(dict.fromkeys(reasons + [REASON_ADAPTATION_DISABLED])),
        )

    adaptive_points = int(round(points))
    adaptive_points = max(-limits.max_priority_shift, min(limits.max_priority_shift, adaptive_points))

    exploration = 0
    if usable_samples == 0:
        exploration = min(limits.exploration_bonus, limits.max_priority_shift)
        reasons.append(REASON_EXPLORATION)

    starvation = 0
    deferrals = int(prior_deferral_counts.get(candidate.agent_id, 0) or 0)
    if deferrals > 0:
        starvation = min(
            deferrals * limits.starvation_step,
            limits.starvation_bonus_cap,
            limits.max_priority_shift,
        )
        reasons.append(REASON_STARVATION)

    shift = adaptive_points + exploration + starvation
    shift = max(-limits.max_priority_shift, min(limits.max_priority_shift, shift))

    return AllocationScore(
        agent_id=candidate.agent_id,
        task_id=candidate.task_id,
        engine_id=candidate.engine_id,
        capability=candidate.capability,
        base_priority=candidate.priority,
        adaptive_shift=shift,
        effective_priority=candidate.priority + shift,
        usable_samples=usable_samples,
        contributions=tuple(contributions),
        reason_codes=tuple(dict.fromkeys(reasons)),
    )


def _swarm_limits(limits: MissionAllocationLimits) -> SwarmLimits:
    return SwarmLimits(
        max_agents=limits.max_agents,
        max_parallel_agents=limits.max_parallel_agents,
        max_agents_per_task=limits.max_agents_per_task,
        max_total_estimated_tokens=limits.max_total_estimated_tokens,
    )


def _plan_ordered(
    eligible: Sequence[SwarmCandidate],
    *,
    priorities: Mapping[str, int],
    task_ids: Sequence[str],
    registry: Any,
    limits: MissionAllocationLimits,
    complexity_score: float,
) -> SwarmPlan:
    # Pre-order so plan_swarm's stable (task_order, -priority, input_index) sort
    # resolves equal priorities by engine then agent id, deterministically.
    ordered = sorted(
        eligible,
        key=lambda item: (-priorities[item.agent_id], item.engine_id, item.agent_id),
    )
    replaced = [replace(candidate, priority=priorities[candidate.agent_id]) for candidate in ordered]
    return plan_swarm(
        complexity_score=complexity_score,
        task_ids=task_ids,
        candidates=replaced,
        registry=registry,
        limits=_swarm_limits(limits),
    )


def _lowest_priority(candidates: Sequence[SwarmCandidate], priorities: Mapping[str, int]) -> SwarmCandidate:
    return min(candidates, key=lambda item: (priorities[item.agent_id], item.engine_id, item.agent_id))


def _overrepresented_engine(selected: Sequence[SwarmCandidate], cap: int) -> str | None:
    counts: dict[str, int] = {}
    for candidate in selected:
        counts[candidate.engine_id] = counts.get(candidate.engine_id, 0) + 1
    for engine_id in sorted(counts):
        if counts[engine_id] > cap:
            return engine_id
    return None


def allocate_swarm(
    *,
    candidates: Sequence[SwarmCandidate],
    task_ids: Sequence[str],
    registry: Any,
    complexity_score: float,
    limits: MissionAllocationLimits,
    signals: PerformanceSignalProvider | None = None,
    workspace_id: str,
    mission_id: str,
    now: datetime | None = None,
    adaptation_enabled: bool = True,
    availability_by_engine: Mapping[str, int] | None = None,
    attempts_by_agent: Mapping[str, int] | None = None,
    cost_by_agent: Mapping[str, float] | None = None,
    seconds_by_agent: Mapping[str, float] | None = None,
    prior_deferral_counts: Mapping[str, int] | None = None,
) -> AdaptiveAllocationPlan:
    """Rank and select a bounded specialist roster using observed signals.

    The returned ``swarm_plan`` is produced by ``plan_swarm`` so every existing
    coverage and capacity guarantee still holds. This function only decides the
    *ordering* (via a bounded priority shift) and applies the extra per-mission
    ceilings for retries, availability, wall time, spend and per-engine
    fairness. It never returns a candidate it was not given.
    """

    if not isinstance(limits, MissionAllocationLimits):
        raise AdaptiveAllocationError("allocation_limits_invalid")
    workspace_id = _text(workspace_id, name="workspace_id", limit=128)
    mission_id = _text(mission_id, name="mission_id", limit=128)
    if not isinstance(adaptation_enabled, bool):
        raise AdaptiveAllocationError("adaptation_enabled_invalid")

    ordered_tasks: list[str] = []
    for raw_task in task_ids:
        task_id = str(raw_task or "").strip()
        if task_id and task_id not in ordered_tasks:
            ordered_tasks.append(task_id)
    if not ordered_tasks:
        raise AdaptiveAllocationError("allocation_requires_task_scope")
    scoped_tasks = set(ordered_tasks)

    if len(candidates) > 64:
        raise AdaptiveAllocationError("allocation_candidate_limit_exceeded")
    seen_agents: set[str] = set()
    typed: list[SwarmCandidate] = []
    for candidate in candidates:
        if not isinstance(candidate, SwarmCandidate):
            raise AdaptiveAllocationError("allocation_candidates_must_be_typed")
        if candidate.agent_id in seen_agents:
            raise AdaptiveAllocationError("allocation_duplicate_agent_id")
        seen_agents.add(candidate.agent_id)
        if candidate.task_id not in scoped_tasks:
            raise AdaptiveAllocationError("allocation_candidate_task_out_of_scope")
        typed.append(candidate)

    reference_now = now or datetime.now(timezone.utc)
    if reference_now.tzinfo is None:
        reference_now = reference_now.replace(tzinfo=timezone.utc)
    reference_now = reference_now.astimezone(timezone.utc)
    prior_deferrals = dict(prior_deferral_counts or {})
    availability = dict(availability_by_engine or {})
    attempts = dict(attempts_by_agent or {})

    provider = signals if (signals is not None and adaptation_enabled) else None
    scores: dict[str, AllocationScore] = {}
    priorities: dict[str, int] = {}
    for candidate in typed:
        raw_signals: Sequence[Any] = ()
        if provider is not None:
            try:
                raw_signals = provider.signals_for(
                    workspace_id=workspace_id,
                    mission_id=mission_id,
                    engine_id=candidate.engine_id,
                    capability=candidate.capability,
                )
            except Exception:
                # A signal source failure must never block a mission. With no
                # usable signal the candidate falls back to exploration.
                raw_signals = ()
        score = _score_candidate(
            candidate,
            raw_signals,
            workspace_id=workspace_id,
            mission_id=mission_id,
            limits=limits,
            now=reference_now,
            adaptation_enabled=adaptation_enabled,
            prior_deferral_counts=prior_deferrals,
        )
        scores[candidate.agent_id] = score
        priorities[candidate.agent_id] = score.effective_priority

    # Hard per-candidate ceilings applied before selection. A candidate that
    # cannot legally run is deferred with a reason, never silently dropped.
    excluded: dict[str, str] = {}
    for candidate in typed:
        if limits.max_attempts_per_agent is not None:
            used = int(attempts.get(candidate.agent_id, 0) or 0)
            if used >= limits.max_attempts_per_agent:
                excluded[candidate.agent_id] = REASON_RETRY_CAP
                continue
        if candidate.engine_id in availability and availability[candidate.engine_id] <= 0:
            excluded[candidate.agent_id] = REASON_ENGINE_UNAVAILABLE
            continue
        if limits.max_wall_seconds is not None:
            seconds = float((seconds_by_agent or {}).get(candidate.agent_id, 0.0) or 0.0)
            if seconds > limits.max_wall_seconds:
                excluded[candidate.agent_id] = REASON_TIME_CAP

    plan: SwarmPlan | None = None
    for _ in range(len(typed) + 1):
        eligible = [candidate for candidate in typed if candidate.agent_id not in excluded]
        plan = _plan_ordered(
            eligible,
            priorities=priorities,
            task_ids=ordered_tasks,
            registry=registry,
            limits=limits,
            complexity_score=complexity_score,
        )
        if not plan.selected:
            break
        if limits.max_selections_per_engine is not None:
            engine = _overrepresented_engine(plan.selected, limits.max_selections_per_engine)
            if engine is not None:
                victim = _lowest_priority(
                    [item for item in plan.selected if item.engine_id == engine], priorities
                )
                excluded[victim.agent_id] = REASON_ENGINE_SELECTION_CAP
                continue
        if limits.max_total_cost_usd is not None and cost_by_agent is not None:
            total_cost = sum(float(cost_by_agent.get(item.agent_id, 0.0) or 0.0) for item in plan.selected)
            if total_cost > limits.max_total_cost_usd:
                victim = _lowest_priority(plan.selected, priorities)
                excluded[victim.agent_id] = REASON_SPEND_CAP
                continue
        break

    if plan is None:  # pragma: no cover - the loop always runs at least once
        raise AdaptiveAllocationError("allocation_plan_unavailable")
    selected_ids = tuple(item.agent_id for item in plan.selected)
    selected_set = set(selected_ids)
    deferred_extra = [
        candidate for candidate in typed
        if candidate.agent_id not in selected_set and candidate.agent_id in excluded
    ]
    deferred_extra.sort(key=lambda item: (-priorities[item.agent_id], item.engine_id, item.agent_id))
    deferred_ids = tuple(item.agent_id for item in plan.deferred) + tuple(
        item.agent_id for item in deferred_extra
    )

    reason_codes: list[str] = []
    for score in scores.values():
        reason_codes.extend(score.reason_codes)
    reason_codes.extend(excluded.values())
    if not adaptation_enabled:
        reason_codes.append(REASON_ADAPTATION_DISABLED)

    ordered_scores = tuple(
        replace(scores[candidate.agent_id], reason_codes=tuple(
            dict.fromkeys(scores[candidate.agent_id].reason_codes + (
                (excluded[candidate.agent_id],) if candidate.agent_id in excluded else ()
            ))
        ))
        for candidate in typed
    )
    return AdaptiveAllocationPlan(
        swarm_plan=plan,
        scores=ordered_scores,
        selected_agent_ids=selected_ids,
        deferred_agent_ids=deferred_ids,
        adaptation_enabled=adaptation_enabled,
        reason_codes=tuple(dict.fromkeys(reason_codes)),
    )


@dataclass
class InMemoryPerformanceSignalStore:
    """Bounded, workspace-partitioned store for validated performance signals.

    Used by operators and by other subsystems that have already produced a
    validated signal. It performs no verification and grants no authority; a
    signal recorded here is only as trustworthy as its declared ``trust`` tier,
    which the allocation layer independently re-checks.
    """

    max_signals: int = 10_000
    _signals: list[PerformanceSignal] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        if isinstance(self.max_signals, bool) or not isinstance(self.max_signals, int) or self.max_signals < 1:
            raise AdaptiveAllocationError("signal_store_max_signals_invalid")

    def record(self, signal: PerformanceSignal) -> None:
        if not isinstance(signal, PerformanceSignal):
            raise AdaptiveAllocationError("signal_store_signal_invalid")
        self._signals.append(signal)
        overflow = len(self._signals) - self.max_signals
        if overflow > 0:
            del self._signals[:overflow]

    def signals_for(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        engine_id: str,
        capability: str,
    ) -> Sequence[PerformanceSignal]:
        return tuple(
            signal
            for signal in self._signals
            if signal.workspace_id == workspace_id
            and signal.engine_id == engine_id
            and signal.capability == capability
            and signal.mission_id in (None, mission_id)
        )

    def __len__(self) -> int:
        return len(self._signals)


class LearningGateSignalProvider:
    """Expose verified ``AdaptiveLearningGate`` updates as performance signals.

    The gate only admits canonical, independent, evidence-backed verified
    observations, so a value it holds is a *verified* signal. The key convention
    is ``engine:<engine_id>:<capability>``. If a key has no update, no signal is
    produced (absence is not evidence of failure).
    """

    def __init__(self, gate: Any, *, source: str = "adaptive_learning_gate") -> None:
        self._gate = gate
        self._source = _text(source, name="signal_source", limit=80)

    def signals_for(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        engine_id: str,
        capability: str,
    ) -> Sequence[PerformanceSignal]:
        key = f"engine:{engine_id}:{capability}"
        updates = getattr(self._gate, "updates", ())
        latest = None
        for update in updates:
            if getattr(update, "workspace_id", None) != workspace_id:
                continue
            if getattr(update, "key", None) != key:
                continue
            if getattr(update, "rolled_back", False):
                continue
            if latest is None or str(getattr(update, "applied_at", "")) >= str(getattr(latest, "applied_at", "")):
                latest = update
        if latest is None:
            return ()
        return (
            PerformanceSignal(
                capability=capability,
                engine_id=engine_id,
                workspace_id=workspace_id,
                mission_id=None,
                source=self._source,
                trust=TRUST_VERIFIED,
                score=float(getattr(latest, "new_value", 0.0) or 0.0),
                sample_count=int(getattr(latest, "sample_count", 0) or 0),
                observed_at=str(getattr(latest, "applied_at", "")),
                produced_by="adaptive_learning_gate",
                independent=True,
            ),
        )


__all__ = [
    "ADAPTIVE_ALLOCATION_SCHEMA",
    "AdaptiveAllocationError",
    "AdaptiveAllocationPlan",
    "AllocationScore",
    "GRADED_WEIGHT",
    "InMemoryPerformanceSignalStore",
    "LearningGateSignalProvider",
    "MissionAllocationLimits",
    "PerformanceSignal",
    "PerformanceSignalProvider",
    "SignalContribution",
    "TRUST_GRADED",
    "TRUST_UNVERIFIED",
    "TRUST_VERIFIED",
    "VERIFIED_WEIGHT",
    "allocate_swarm",
]
