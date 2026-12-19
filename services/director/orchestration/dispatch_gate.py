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
* only conditions that make the wave itself impossible block it.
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

LIMITATION_NO_CAPABILITY = "no_backing_capability"
PUBLISH_BLOCKER_VETO = "reviewer_veto_unresolved"


@dataclass(frozen=True)
class WaveAgent:
    agent_id: str
    capability: str = ""
    advisory_only: bool = False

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
    )
