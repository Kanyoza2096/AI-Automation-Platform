"""Unified admission gate: one decision, one reason-code vocabulary.

This module is the single entry point for deciding whether a mission wave may
dispatch. It composes the existing dispatch gate and mission context assembly
into one pure function with no side effects.

Every caller that needs to know "can this wave start?" imports from here.
No mission can bypass this gate.

Policy preserved from the existing modules:

* advisory-only roles participate; they cannot execute and the limitation is recorded;
* a reviewer veto never blocks dispatch -- it blocks only publishing;
* only conditions that make the wave itself impossible block it;
* an agent whose declared route requirement cannot fit its effective execution
  budget blocks the wave (prevents truncation mid-attempt -> outcome_unknown);
* publish_permitted is always False -- publishing belongs to the Action Kernel
  and an approval policy, never to the Director.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .context_assembly import (
    CONTEXT_SCHEMA as CONTEXT_SCHEMA_VERSION,
    MissionContext,
    MissionContextRequest,
    assemble_mission_context,
    PUBLISH_BLOCKER_AUTHORITY,
    PUBLISH_BLOCKER_VETO,
    PUBLISH_BLOCKER_VERIFICATION,
    ReviewerVeto,
)
from .deadlines import DeadlinePlan, RouteAttempt, plan_deadlines
from .dispatch_gate import (
    DISPATCH_GATE_SCHEMA as DISPATCH_GATE_SCHEMA_VERSION,
    DispatchGateDecision,
    WaveAgent,
    evaluate_dispatch_gate,
)

ADMISSION_SCHEMA = "kdo.director.admission.v1"

REASON_NO_AGENTS = "wave_requires_at_least_one_agent"
REASON_TIMEOUT_INVALID = "wave_timeout_invalid"
REASON_TIMEOUT_EXCEEDS_MAX = "wave_timeout_exceeds_max_run_seconds"
REASON_DUPLICATE_AGENT = "wave_agent_duplicate"
REASON_AGENT_ID_REQUIRED = "wave_agent_id_required"
REASON_ROUTE_BUDGET_INSUFFICIENT = "wave_route_budget_insufficient"
REASON_ROUTE_BUDGET_INVALID = "wave_route_budget_invalid"
REASON_ROUTE_AGENT_UNAVAILABLE = "agent_route_unavailable"
REASON_ROLE_PLAN_INVALID = "role_plan_invalid"
REASON_DEADLINE_EXCEEDED = "wave_deadline_exceeded"


@dataclass(frozen=True)
class AdmissionVerdict:
    """The result of a single admission evaluation."""

    allowed: bool
    dispatch_blockers: tuple[str, ...] = ()
    publish_blockers: tuple[str, ...] = ()
    pending_decisions: tuple[str, ...] = ()
    execution_agent_ids: tuple[str, ...] = ()
    advisory_agent_ids: tuple[str, ...] = ()
    capability_limitations: tuple[tuple[str, str], ...] = ()
    route_limited_agent_ids: tuple[str, ...] = ()
    unresolved_veto_ids: tuple[str, ...] = ()
    resolved_veto_ids: tuple[str, ...] = ()
    deadline_plan: DeadlinePlan | None = None
    role_plan_validation: Any | None = None
    precedents: Any | None = None
    schema_version: str = ADMISSION_SCHEMA

    @property
    def dispatch_permitted(self) -> bool:
        return self.allowed and not self.dispatch_blockers

    @property
    def publish_permitted(self) -> bool:
        return False

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "mission_id": getattr(self, "_mission_id", ""),
            "workspace_id": getattr(self, "_workspace_id", ""),
            "allowed": self.allowed,
            "dispatch_permitted": self.dispatch_permitted,
            "publish_permitted": self.publish_permitted,
            "dispatch_blockers": list(self.dispatch_blockers),
            "publish_blockers": list(self.publish_blockers),
            "pending_decisions": list(self.pending_decisions),
            "execution_agent_ids": list(self.execution_agent_ids),
            "advisory_agent_ids": list(self.advisory_agent_ids),
            "capability_limitations": [
                {"agent_id": agent_id, "limitation": limitation}
                for agent_id, limitation in self.capability_limitations
            ],
            "route_limited_agent_ids": list(self.route_limited_agent_ids),
            "unresolved_veto_ids": list(self.unresolved_veto_ids),
            "resolved_veto_ids": list(self.resolved_veto_ids),
            "schema_version": self.schema_version,
            "authority": "advisory_only",
        }


@dataclass(frozen=True)
class AdmissionRequest:
    """Everything needed to decide admission. Pure data, no side effects."""

    mission_id: str
    workspace_id: str
    brief: str
    agents: Sequence[WaveAgent]
    timeout_seconds: float
    max_run_seconds: float
    wave_budget_seconds: float
    route_attempts: tuple[RouteAttempt, ...] = ()
    route_blockers: tuple[str, ...] = ()
    route_chain_required: bool = True
    sector: str = ""
    capabilities: tuple[str, ...] = ()
    role_plan: Any | None = None
    verification_available: bool = False
    vetoes: tuple[ReviewerVeto, ...] = ()
    precedent_limit: int = 10
    persona_resolver: Any | None = field(default=None, compare=False, repr=False)
    unresolved_veto_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("mission_id", "workspace_id", "brief"):
            value = getattr(self, name)
            if not str(value or "").strip():
                raise ValueError(f"admission_{name}_required")


def evaluate(
    request: AdmissionRequest,
    *,
    memory: Sequence[Any] = (),
) -> AdmissionVerdict:
    """Single admission decision.

    Pure: no state, no side effects, no provider calls, no store writes.

    Returns an AdmissionVerdict. ``allowed`` is True only when every
    dispatch condition is satisfied. ``publish_permitted`` is always False.
    """

    context_request = MissionContextRequest(
        mission_id=request.mission_id,
        workspace_id=request.workspace_id,
        brief=request.brief,
        route_attempts=request.route_attempts,
        wave_budget_seconds=request.wave_budget_seconds,
        route_blockers=request.route_blockers,
        require_route_attempts=request.route_chain_required,
        sector=request.sector,
        capabilities=request.capabilities,
        role_plan=request.role_plan,
        verification_available=request.verification_available,
        vetoes=request.vetoes,
        precedent_limit=request.precedent_limit,
        persona_resolver=request.persona_resolver,
    )

    context = assemble_mission_context(context_request, memory=memory)

    gate_decision = evaluate_dispatch_gate(
        agents=request.agents,
        timeout_seconds=request.timeout_seconds,
        max_run_seconds=request.max_run_seconds,
        unresolved_veto_ids=request.unresolved_veto_ids or context.unresolved_veto_ids,
    )

    dispatch_blockers: list[str] = list(context.dispatch_blockers) + list(
        gate_decision.reason_codes
    )
    dispatch_blockers.extend(request.route_blockers)

    publish_blockers: list[str] = [PUBLISH_BLOCKER_AUTHORITY]
    if not request.verification_available:
        publish_blockers.append(PUBLISH_BLOCKER_VERIFICATION)
    if context.unresolved_veto_ids:
        publish_blockers.append(PUBLISH_BLOCKER_VETO)
    publish_blockers.extend(gate_decision.publish_blockers)

    capability_limitations: list[tuple[str, str]] = []
    if context.capability_limitations:
        capability_limitations.extend(context.capability_limitations)
    if gate_decision.capability_limitations:
        capability_limitations.extend(gate_decision.capability_limitations)

    allowed = not dispatch_blockers

    verdict = AdmissionVerdict(
        allowed=allowed,
        dispatch_blockers=tuple(sorted(set(dispatch_blockers))),
        publish_blockers=tuple(sorted(set(publish_blockers))),
        pending_decisions=context.pending_decisions,
        execution_agent_ids=gate_decision.execution_agent_ids,
        advisory_agent_ids=gate_decision.advisory_agent_ids,
        capability_limitations=tuple(sorted(set(capability_limitations))),
        route_limited_agent_ids=gate_decision.route_limited_agent_ids,
        unresolved_veto_ids=context.unresolved_veto_ids,
        resolved_veto_ids=context.resolved_veto_ids,
        deadline_plan=context.deadline_plan,
        role_plan_validation=context.role_plan_validation,
        precedents=context.precedents,
    )
    object.__setattr__(verdict, "_mission_id", request.mission_id)
    object.__setattr__(verdict, "_workspace_id", request.workspace_id)
    return verdict


__all__ = [
    "ADMISSION_SCHEMA",
    "REASON_NO_AGENTS",
    "REASON_TIMEOUT_INVALID",
    "REASON_TIMEOUT_EXCEEDS_MAX",
    "REASON_DUPLICATE_AGENT",
    "REASON_AGENT_ID_REQUIRED",
    "REASON_ROUTE_BUDGET_INSUFFICIENT",
    "REASON_ROUTE_BUDGET_INVALID",
    "REASON_ROUTE_AGENT_UNAVAILABLE",
    "REASON_ROLE_PLAN_INVALID",
    "REASON_DEADLINE_EXCEEDED",
    "AdmissionRequest",
    "AdmissionVerdict",
    "evaluate",
]
