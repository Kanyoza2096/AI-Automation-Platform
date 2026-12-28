"""Assemble everything a wave needs, in one place, without dispatching anything.

The modules this composes were built to be independent: a role plan validator, a
deadline planner, a precedent retriever, a blackboard, a learning ladder, an
output evaluator. Independent modules that nobody joins are nine unused files.
This is the join.

It is a pure function over durable inputs. It does not spawn agents, call a
provider, write to a store, or publish anything. What it produces is a decision
record: may this wave dispatch, and why not.

The separation that matters is preserved in the return type itself:

* ``dispatch_blockers`` - conditions that make the wave impossible or unsafe to
  start (an insufficient route budget, an invalid role plan);
* ``publish_blockers`` - conditions that make publishing impossible, which is
  always, because publishing belongs to the Action Kernel and an approval, and
  verification is unavailable;
* ``pending_decisions`` - questions the platform has not answered, recorded
  rather than guessed.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..workforce.role_plan import RolePlan, RolePlanValidation, validate_role_plan
from .deadlines import DeadlinePlan, RouteAttempt, plan_deadlines
from .precedent import (
    DEFAULT_LIMIT,
    PrecedentPack,
    PrecedentRecord,
    retrieve_precedents,
)

CONTEXT_SCHEMA = "kdo.director.mission-context.v1"

PUBLISH_BLOCKER_AUTHORITY = "publish_requires_action_kernel_and_approval"
PUBLISH_BLOCKER_VERIFICATION = "wp04_verification_evidence_unavailable"
PUBLISH_BLOCKER_VETO = "reviewer_veto_unresolved"
ROUTE_BLOCKER_AGENT_UNAVAILABLE = "agent_route_unavailable"

VETO_SCOPE_PUBLISH = "publish"
VETO_SCOPES = frozenset({VETO_SCOPE_PUBLISH})


class ContextAssemblyError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ReviewerVeto:
    """A reviewer's blocking decision, scoped to one protected action.

    A veto blocks publication of its own mission. It never blocks internal
    analysis or preparation, and it never reaches another mission.
    """

    veto_id: str
    mission_id: str
    workspace_id: str
    issued_by_role_id: str
    scope: str = VETO_SCOPE_PUBLISH
    resolved: bool = False
    task_id: str = ""
    rationale: str = ""

    def __post_init__(self) -> None:
        for name in ("veto_id", "mission_id", "workspace_id", "issued_by_role_id"):
            if not str(getattr(self, name) or "").strip():
                raise ContextAssemblyError(f"veto_{name}_required")
        if self.scope not in VETO_SCOPES:
            raise ContextAssemblyError("veto_scope_unknown")
        if not isinstance(self.resolved, bool):
            raise ContextAssemblyError("veto_resolved_flag_invalid")

    @property
    def blocks_publish(self) -> bool:
        return self.scope == VETO_SCOPE_PUBLISH and not self.resolved


@dataclass(frozen=True)
class MissionContextRequest:
    mission_id: str
    workspace_id: str
    brief: str
    route_attempts: tuple[RouteAttempt, ...]
    wave_budget_seconds: float
    route_blockers: tuple[str, ...] = ()
    sector: str = ""
    capabilities: tuple[str, ...] = ()
    role_plan: RolePlan | None = None
    verification_available: bool = False
    vetoes: tuple[ReviewerVeto, ...] = ()
    precedent_limit: int = DEFAULT_LIMIT
    persona_resolver: Callable[[str], bool] | None = field(default=None, compare=False, repr=False)
    require_route_attempts: bool = True

    def __post_init__(self) -> None:
        for name in ("mission_id", "workspace_id", "brief"):
            value = getattr(self, name)
            if not str(value or "").strip():
                raise ContextAssemblyError(f"context_{name}_required")
        if self.require_route_attempts and not self.route_attempts and not self.route_blockers:
            raise ContextAssemblyError("context_route_attempts_required")
        for blocker in self.route_blockers:
            if not isinstance(blocker, str) or not blocker.strip():
                raise ContextAssemblyError("context_route_blocker_invalid")
        if not isinstance(self.verification_available, bool):
            raise ContextAssemblyError("context_verification_flag_invalid")


@dataclass(frozen=True)
class MissionContext:
    mission_id: str
    workspace_id: str
    dispatch_blockers: tuple[str, ...] = ()
    publish_blockers: tuple[str, ...] = ()
    pending_decisions: tuple[str, ...] = ()
    role_plan_validation: RolePlanValidation | None = None
    deadline_plan: DeadlinePlan | None = None
    precedents: PrecedentPack | None = None
    unresolved_veto_ids: tuple[str, ...] = ()
    resolved_veto_ids: tuple[str, ...] = ()
    capability_limitations: tuple[tuple[str, str], ...] = ()
    advisory_role_ids: tuple[str, ...] = ()
    schema_version: str = CONTEXT_SCHEMA

    @property
    def dispatch_permitted(self) -> bool:
        return not self.dispatch_blockers

    @property
    def publish_permitted(self) -> bool:
        return False

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "workspace_id": self.workspace_id,
            "dispatch_permitted": self.dispatch_permitted,
            "publish_permitted": self.publish_permitted,
            "dispatch_blockers": list(self.dispatch_blockers),
            "publish_blockers": list(self.publish_blockers),
            "pending_decisions": list(self.pending_decisions),
            "role_plan": (
                self.role_plan_validation.to_operator_view() if self.role_plan_validation else None
            ),
            "deadlines": self.deadline_plan.to_operator_view() if self.deadline_plan else None,
            "precedents": self.precedents.to_operator_view() if self.precedents else None,
            "unresolved_veto_ids": list(self.unresolved_veto_ids),
            "resolved_veto_ids": list(self.resolved_veto_ids),
            "capability_limitations": [
                {"role_id": role_id, "limitation": limitation}
                for role_id, limitation in self.capability_limitations
            ],
            "advisory_role_ids": list(self.advisory_role_ids),
            "authority": "advisory_only",
        }


def assemble_mission_context(
    request: MissionContextRequest,
    *,
    memory: Sequence[PrecedentRecord] = (),
) -> MissionContext:
    """Compose the wave's inputs and report every reason it cannot proceed."""

    dispatch_blockers: list[str] = []
    pending_decisions: list[str] = []

    role_validation: RolePlanValidation | None = None
    if request.role_plan is not None:
        if request.role_plan.mission_id != request.mission_id:
            raise ContextAssemblyError("context_role_plan_mission_mismatch")
        if request.role_plan.workspace_id != request.workspace_id:
            raise ContextAssemblyError("context_role_plan_workspace_mismatch")
        role_validation = validate_role_plan(request.role_plan, persona_resolver=request.persona_resolver)
        if not role_validation.allowed:
            dispatch_blockers.extend(role_validation.reason_codes)


    deadline_plan: DeadlinePlan | None = None
    if request.route_attempts:
        deadline_plan = plan_deadlines(
            request.route_attempts, budget_seconds=request.wave_budget_seconds
        )
        if not deadline_plan.within_budget:
            dispatch_blockers.extend(deadline_plan.reason_codes)
    # A route the runtime could not resolve is a hard dispatch blocker; it
    # must never be dropped just because other routes resolved.
    dispatch_blockers.extend(request.route_blockers)

    precedents = retrieve_precedents(
        query=PrecedentRecord(
            mission_id=request.mission_id,
            workspace_id=request.workspace_id,
            brief=request.brief,
            sector=request.sector,
            capabilities=request.capabilities,
        ),
        memory=memory,
        limit=request.precedent_limit,
    )

    publish_blockers = [PUBLISH_BLOCKER_AUTHORITY]
    if not request.verification_available:
        publish_blockers.append(PUBLISH_BLOCKER_VERIFICATION)

    unresolved_veto_ids: list[str] = []
    resolved_veto_ids: list[str] = []
    for veto in request.vetoes:
        if veto.workspace_id != request.workspace_id:
            raise ContextAssemblyError("veto_workspace_mismatch")
        if veto.mission_id != request.mission_id:
            raise ContextAssemblyError("veto_mission_mismatch")
        if veto.blocks_publish:
            unresolved_veto_ids.append(veto.veto_id)
        else:
            resolved_veto_ids.append(veto.veto_id)

    if unresolved_veto_ids:
        # Publication only. Internal analysis and preparation continue, and
        # nothing here may remove this blocker: only a resolved veto clears it.
        publish_blockers.append(PUBLISH_BLOCKER_VETO)

    return MissionContext(
        mission_id=request.mission_id,
        workspace_id=request.workspace_id,
        dispatch_blockers=tuple(sorted(set(dispatch_blockers))),
        publish_blockers=tuple(sorted(set(publish_blockers))),
        pending_decisions=tuple(sorted(set(pending_decisions))),
        role_plan_validation=role_validation,
        deadline_plan=deadline_plan,
        precedents=precedents,
        unresolved_veto_ids=tuple(sorted(unresolved_veto_ids)),
        resolved_veto_ids=tuple(sorted(resolved_veto_ids)),
        capability_limitations=role_validation.capability_limitations if role_validation else (),
        advisory_role_ids=role_validation.advisory_role_ids if role_validation else (),
    )
