"""Adaptive role composition for the admitted mission dispatch seam.

The scheduled Director already persists a model-assessed ``swarm_preview``
roster before admission and replays it at dispatch. This module lets the normal
``POST /missions/{id}/orchestration/swarm/assess`` dispatch path compose the
same bounded advisory roster from the *live* mission tasks and the authorised
capability catalogue instead, using the existing ``WorkforceRuntimeService``.

It adds no authority. Every candidate produced here is still re-authorised by
``runtime.spawn_swarm`` and the worker wave. Composition is constrained by:

* the live workspace-scoped adapter registry (via ``CapabilityCatalogue``),
* the persisted workspace admission policy,
* and the canonical per-task ``allowed_specialists`` pairs.

A workspace-wide policy grant never widens a task's specialist allowlist.
"""
from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .diagnostics import design_diagnostics

ADAPTIVE_DISPATCH_FLAG = "KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED"
HOLD_STATUS = "capability_gap_hold"

_TRUTHY = {"1", "true", "yes", "on"}


def adaptive_dispatch_enabled() -> bool:
    """Whether the adaptive dispatch seam may compose a machine roster.

    Default off. This only selects *how* the advisory roster is composed; it
    never grants task approval, publishing or external-action authority.
    """
    return (os.getenv(ADAPTIVE_DISPATCH_FLAG, "") or "").strip().lower() in _TRUTHY


def task_specialist_pairs(
    tasks: Sequence[Mapping[str, Any]],
) -> dict[str, frozenset[tuple[str, str]]]:
    """Project canonical per-task ``allowed_specialists`` into strict pairs.

    A task that declares no canonical pairs yields an empty set, which denies
    every adaptive role for that task. Missing task scope is never inferred
    from the workspace-wide policy.
    """
    pairs: dict[str, frozenset[tuple[str, str]]] = {}
    for item in tasks:
        if not isinstance(item, Mapping):
            continue
        task_id = str(item.get("task_id") or item.get("id") or "").strip()
        if not task_id:
            continue
        raw = item.get("allowed_specialists")
        scoped: set[tuple[str, str]] = set()
        if isinstance(raw, (list, tuple)):
            for pair in raw:
                if not isinstance(pair, Mapping):
                    continue
                engine_id = str(pair.get("engine_id") or "").strip()
                capability = str(pair.get("capability") or "").strip()
                if engine_id and capability:
                    scoped.add((engine_id, capability))
        pairs[task_id] = frozenset(scoped)
    return pairs


@dataclass(frozen=True)
class AdaptiveRosterComposition:
    """Result of adaptive composition. Never execution authority."""

    mission_id: str
    accepted: bool
    candidates: tuple[Any, ...] = ()
    reason_codes: tuple[str, ...] = ()
    design: Mapping[str, Any] = field(default_factory=dict)
    validation: Mapping[str, Any] = field(default_factory=dict)
    diagnostics: Mapping[str, Any] = field(default_factory=dict)
    task_pairs: Mapping[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)
    complexity_score: float = 0.4

    def hold_view(self) -> dict[str, Any]:
        return {
            "accepted": False,
            "mission_id": self.mission_id,
            "status": HOLD_STATUS,
            "roster_source": "adaptive",
            "spawn_recommended": False,
            "spawned_agents": [],
            "deferred_agents": [],
            "candidate_count": 0,
            "reason_codes": list(self.reason_codes),
            "requires_operator_attention": True,
            "design": dict(self.design),
            "validation": dict(self.validation),
            "diagnostics": dict(self.diagnostics),
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "external_action_authority_granted": False,
            "execution_started": False,
            "canonical_task_state_changed": False,
        }


async def compose_adaptive_roster(
    *,
    service: Any,
    mission_id: str,
    workspace_id: str,
    tasks: Sequence[Mapping[str, Any]],
    objective: str,
    success_criteria: Sequence[str] = (),
    constraints: Sequence[str] = (),
    actor_id: str,
    limits: Any | None = None,
) -> AdaptiveRosterComposition:
    """Compose a bounded advisory roster from the live mission and catalogue."""
    pairs = task_specialist_pairs(tasks)
    task_ids = [task_id for task_id in pairs]
    result = await service.design(
        mission_id=mission_id,
        workspace_id=workspace_id,
        task_ids=task_ids,
        objective=objective,
        success_criteria=success_criteria,
        constraints=constraints,
        tasks=tasks,
        actor_id=actor_id,
        identity_verified=True,
        limits=limits,
        allowed_pairs_by_task=pairs,
    )
    design_view = result.design.to_operator_view()
    validation_view = result.validation.to_operator_view()
    diagnostics = dict(
        design_diagnostics(
            profile=result.profile,
            design=result.design,
            validation=result.validation,
        )
    )
    diagnostics["adaptive_dispatch"] = {
        "flag": ADAPTIVE_DISPATCH_FLAG,
        "enabled": True,
    }
    reasons = tuple(
        dict.fromkeys(
            list(result.validation.reason_codes) + list(result.design.reason_codes)
        )
    )
    required = len(result.design.profile.required_capabilities)
    complexity = max(0.2, min(0.9, 0.2 + 0.1 * required))
    serialised_pairs = {
        task_id: tuple(sorted(values)) for task_id, values in pairs.items()
    }

    if not result.validation.allowed:
        return AdaptiveRosterComposition(
            mission_id=mission_id,
            accepted=False,
            reason_codes=reasons or ("adaptive_roster_not_validated",),
            design=design_view,
            validation=validation_view,
            diagnostics=diagnostics,
            task_pairs=serialised_pairs,
            complexity_score=complexity,
        )

    candidates = tuple(
        service.coordinator.candidates(result.design, validation=result.validation)
    )
    # Defence in depth: composition validation already enforces this, but the
    # machine dispatch boundary must not register a pair the task never allowed.
    for candidate in candidates:
        allowed = pairs.get(str(candidate.task_id)) or frozenset()
        if (candidate.engine_id, candidate.capability) not in allowed:
            return AdaptiveRosterComposition(
                mission_id=mission_id,
                accepted=False,
                reason_codes=("adaptive_roster_outside_task_specialist_scope",),
                design=design_view,
                validation=validation_view,
                diagnostics=diagnostics,
                task_pairs=serialised_pairs,
                complexity_score=complexity,
            )
    return AdaptiveRosterComposition(
        mission_id=mission_id,
        accepted=True,
        candidates=candidates,
        reason_codes=reasons,
        design=design_view,
        validation=validation_view,
        diagnostics=diagnostics,
        task_pairs=serialised_pairs,
        complexity_score=complexity,
    )


__all__ = [
    "ADAPTIVE_DISPATCH_FLAG",
    "AdaptiveRosterComposition",
    "HOLD_STATUS",
    "adaptive_dispatch_enabled",
    "compose_adaptive_roster",
    "task_specialist_pairs",
]
