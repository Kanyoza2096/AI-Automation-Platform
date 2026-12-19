"""The dispatch gate: enforced where a wave actually starts.

``context_assembly`` decides whether a wave *may* dispatch. A decision that is
only calculated is advice. This module is what the worker loop calls at the
dispatch boundary, before any durable claim exists, so a refused wave leaves no
partial state behind.

The policy it encodes:

* advisory-only roles participate. A role without a backing capability may
  analyse, review, challenge and recommend, but it cannot execute, and the
  limitation is recorded so it stays visible in the evidence;
* a reviewer veto never blocks dispatch. Internal analysis and preparation
  continue; the veto travels in ``publish_blockers`` to the publication gate,
  where it belongs;
* only conditions that make the wave itself impossible block it;
* an agent whose declared route requirement cannot fit its effective execution
  budget blocks the wave. Granting less than the adapter declared it needs
  truncates the adapter mid-attempt and turns a bounded failure into
  ``outcome_unknown`` (the 2026-12-17 incident class).
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

DISPATCH_GATE_SCHEMA = "kdo.director.dispatch-gate.v1"

REASON_NO_AGENTS = "wave_requires_at_least_one_agent"
REASON_TIMEOUT_INVALID = "wave_timeout_invalid"
REASON_TIMEOUT_EXCEEDS_MAX = "wave_timeout_exceeds_max_run_seconds"
REASON_DUPLICATE_AGENT = "wave_agent_duplicate"
REASON_AGENT_ID_REQUIRED = "wave_agent_id_required"
REASON_ROUTE_BUDGET_INSUFFICIENT = "wave_route_budget_insufficient"
REASON_ROUTE_BUDGET_INVALID = "wave_route_budget_invalid"

LIMITATION_NO_CAPABILITY = "no_backing_capability"
PUBLISH_BLOCKER_VETO = "reviewer_veto_unresolved"


def _positive_finite(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
        and float(value) > 0
    )


@dataclass(frozen=True)
class WaveAgent:
    agent_id: str
    capability: str = ""
    advisory_only: bool = False
    required_seconds: float | None = None
    budget_seconds: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "agent_id", str(self.agent_id or "").strip())
        object.__setattr__(self, "capability", str(self.capability or "").strip())

    @property
    def execution_authority(self) -> bool:
        return bool(self.capability) and not self.advisory_only


@dataclass(frozen=True)
class DispatchGateDecision:
    permitted: bool
    reason_codes: tuple[str, ...] = ()
    execution_agent_ids: tuple[str, ...] = ()
    advisory_agent_ids: tuple[str, ...] = ()
    capability_limitations: tuple[tuple[str, str], ...] = ()
    publish_blockers: tuple[str, ...] = ()
    route_limited_agent_ids: tuple[str, ...] = ()
    schema_version: str = DISPATCH_GATE_SCHEMA

    @property
    def publish_permitted(self) -> bool:
        return False

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "permitted": self.permitted,
            "reason_codes": list(self.reason_codes),
            "execution_agent_ids": list(self.execution_agent_ids),
            "advisory_agent_ids": list(self.advisory_agent_ids),
            "capability_limitations": [
                {"agent_id": agent_id, "limitation": limitation}
                for agent_id, limitation in self.capability_limitations
            ],
            "publish_blockers": list(self.publish_blockers),
            "route_limited_agent_ids": list(self.route_limited_agent_ids),
            "publish_permitted": self.publish_permitted,
            "authority": "advisory_only",
        }


def evaluate_dispatch_gate(
    *,
    agents: Sequence[WaveAgent],
    timeout_seconds: float,
    max_run_seconds: float,
    unresolved_veto_ids: Iterable[str] = (),
) -> DispatchGateDecision:
    """Decide whether this wave may start. Pure: no state, no side effects."""

    reasons: list[str] = []
    limitations: list[tuple[str, str]] = []
    execution_ids: list[str] = []
    advisory_ids: list[str] = []

    if not agents:
        reasons.append(REASON_NO_AGENTS)

    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(float(timeout_seconds))
        or timeout_seconds <= 0
    ):
        reasons.append(REASON_TIMEOUT_INVALID)
    elif float(timeout_seconds) > float(max_run_seconds):
        reasons.append(REASON_TIMEOUT_EXCEEDS_MAX)

    seen: set[str] = set()
    route_limited: list[str] = []
    wave_timeout_valid = _positive_finite(timeout_seconds)
    for agent in agents:
        if not agent.agent_id:
            reasons.append(REASON_AGENT_ID_REQUIRED)
            continue
        if agent.agent_id in seen:
            reasons.append(REASON_DUPLICATE_AGENT)
            continue
        seen.add(agent.agent_id)
        if agent.execution_authority:
            execution_ids.append(agent.agent_id)
        else:
            advisory_ids.append(agent.agent_id)
            if not agent.capability:
                limitations.append((agent.agent_id, LIMITATION_NO_CAPABILITY))
        if agent.required_seconds is None:
            continue
        effective_budget = (
            agent.budget_seconds if agent.budget_seconds is not None else timeout_seconds
        )
        if agent.budget_seconds is None and not wave_timeout_valid:
            # The invalid wave timeout is already reported; do not double-count.
            continue
        if not _positive_finite(agent.required_seconds) or not _positive_finite(effective_budget):
            reasons.append(REASON_ROUTE_BUDGET_INVALID)
            route_limited.append(agent.agent_id)
        elif float(agent.required_seconds) > float(effective_budget) + 1e-9:
            reasons.append(REASON_ROUTE_BUDGET_INSUFFICIENT)
            route_limited.append(agent.agent_id)

    publish_blockers: list[str] = []
    if any(str(veto).strip() for veto in unresolved_veto_ids or ()):
        # Recorded for the publication gate. Deliberately absent from reasons:
        # a veto must never stop internal work.
        publish_blockers.append(PUBLISH_BLOCKER_VETO)

    return DispatchGateDecision(
        permitted=not reasons,
        reason_codes=tuple(sorted(set(reasons))),
        execution_agent_ids=tuple(sorted(execution_ids)),
        advisory_agent_ids=tuple(sorted(advisory_ids)),
        capability_limitations=tuple(sorted(limitations)),
        publish_blockers=tuple(sorted(set(publish_blockers))),
        route_limited_agent_ids=tuple(sorted(set(route_limited))),
    )
