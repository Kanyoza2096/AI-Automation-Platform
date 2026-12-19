"""Plan-level composition layer over the existing workforce role contracts.

``RoleManifest`` already describes one composed specialist bound to a registered
capability. What it does not describe is the *plan*: which roles exist together,
which persona each one runs under, whether a role may veto another role's output,
and which artifacts flow between them.

This module adds that layer additively. It never modifies ``RoleManifest``,
never spawns anything, and never grants authority: a veto is a producer-side
quality gate that blocks mission completion, never a publish authorisation.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

ROLE_PLAN_SCHEMA = "kdo.workforce.role-plan.v1"
MAX_ROLES_PER_PLAN = 5


class RolePlanRejected(ValueError):
    """A role plan that cannot be composed safely."""

    def __init__(self, reason: str, *, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _text(value: Any, *, name: str, limit: int = 200, allow_empty: bool = False) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw and not allow_empty:
        raise RolePlanRejected(f"{name}_required")
    if len(raw) > limit:
        raise RolePlanRejected(f"{name}_too_long")
    return raw


def _artifact_kinds(value: Sequence[str], *, name: str) -> tuple[str, ...]:
    kinds: list[str] = []
    for item in value:
        kind = _text(item, name=name, limit=64).lower()
        if kind not in kinds:
            kinds.append(kind)
    return tuple(kinds)


@dataclass(frozen=True)
class RolePlanEntry:
    """One role in a plan, referencing an already-validated ``RoleManifest``.

    ``advisory_only`` mirrors the manifest flag and is kept here so the plan can
    be validated without loading every manifest.
    """

    role_id: str
    persona_ref: str = ""
    capability_ref: str = ""
    may_veto: bool = False
    consumes: tuple[str, ...] = ()
    produces: tuple[str, ...] = ()
    advisory_only: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "role_id", _text(self.role_id, name="role_plan_role_id", limit=128))
        object.__setattr__(
            self, "persona_ref", _text(self.persona_ref, name="role_plan_persona_ref", limit=200, allow_empty=True)
        )
        object.__setattr__(
            self,
            "capability_ref",
            _text(self.capability_ref, name="role_plan_capability_ref", limit=128, allow_empty=True),
        )
        for flag in ("may_veto", "advisory_only"):
            if not isinstance(getattr(self, flag), bool):
                raise RolePlanRejected(f"role_plan_{flag}_invalid")
        object.__setattr__(self, "consumes", _artifact_kinds(self.consumes, name="role_plan_consumes"))
        object.__setattr__(self, "produces", _artifact_kinds(self.produces, name="role_plan_produces"))
        overlap = set(self.consumes) & set(self.produces)
        if overlap:
            raise RolePlanRejected("role_plan_self_consuming_role", detail=",".join(sorted(overlap)))

    @property
    def execution_authority(self) -> bool:
        """A role may act only with an explicit backing capability.

        An explicit ``advisory_only`` flag or an absent ``capability_ref`` both
        deny execution. Neither denies participation: the role may still
        analyse, review, challenge and recommend.
        """
        return bool(self.capability_ref) and not self.advisory_only

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "role_id": self.role_id,
            "persona_ref": self.persona_ref,
            "capability_ref": self.capability_ref,
            "may_veto": self.may_veto,
            "consumes": list(self.consumes),
            "produces": list(self.produces),
            "advisory_only": self.advisory_only,
            "execution_authority": self.execution_authority,
        }


@dataclass(frozen=True)
class RolePlan:
    """An ordered set of roles for one mission, plus its composition budget."""

    mission_id: str
    workspace_id: str
    entries: tuple[RolePlanEntry, ...]
    max_roles: int = MAX_ROLES_PER_PLAN
    schema_version: str = ROLE_PLAN_SCHEMA

    def __post_init__(self) -> None:
        object.__setattr__(self, "mission_id", _text(self.mission_id, name="role_plan_mission_id", limit=128))
        object.__setattr__(self, "workspace_id", _text(self.workspace_id, name="role_plan_workspace_id", limit=128))
        if not isinstance(self.entries, tuple) or not self.entries:
            raise RolePlanRejected("role_plan_entries_required")
        for entry in self.entries:
            if not isinstance(entry, RolePlanEntry):
                raise RolePlanRejected("role_plan_entry_invalid")
        if not isinstance(self.max_roles, int) or isinstance(self.max_roles, bool) or self.max_roles < 1:
            raise RolePlanRejected("role_plan_max_roles_invalid")

    @property
    def veto_role_ids(self) -> tuple[str, ...]:
        return tuple(entry.role_id for entry in self.entries if entry.may_veto)


@dataclass(frozen=True)
class RolePlanValidation:
    allowed: bool
    reason_codes: tuple[str, ...] = ()
    checks: Mapping[str, bool] = field(default_factory=dict)
    veto_role_ids: tuple[str, ...] = ()
    execution_role_ids: tuple[str, ...] = ()
    advisory_role_ids: tuple[str, ...] = ()
    capability_limitations: tuple[tuple[str, str], ...] = ()

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason_codes": list(self.reason_codes),
            "failed_checks": sorted(key for key, value in self.checks.items() if not value),
            "veto_role_ids": list(self.veto_role_ids),
            "execution_role_ids": list(self.execution_role_ids),
            "advisory_role_ids": list(self.advisory_role_ids),
            "capability_limitations": [
                {"role_id": role_id, "limitation": limitation}
                for role_id, limitation in self.capability_limitations
            ],
            "authority": "advisory_only",
            "execution_authority_granted": False,
        }


def validate_role_plan(
    plan: RolePlan,
    *,
    persona_resolver: Callable[[str], bool] | None = None,
) -> RolePlanValidation:
    """Validate a plan as a whole.

    Every check fails closed. A missing persona resolver with personas declared
    is a rejection, not a pass, because an unverified persona reference is
    exactly the kind of silent substitution this layer exists to prevent.
    """

    checks: dict[str, bool] = {}
    reasons: list[str] = []

    def check(name: str, passed: bool, reason: str) -> None:
        checks[name] = bool(passed)
        if not passed:
            reasons.append(reason)

    entries = plan.entries
    role_ids = [entry.role_id for entry in entries]

    check("role_count_within_budget", len(entries) <= plan.max_roles, "role_plan_exceeds_max_roles")
    check("role_ids_unique", len(role_ids) == len(set(role_ids)), "role_plan_duplicate_role_id")

    producers: dict[str, str] = {}
    for entry in entries:
        for kind in entry.produces:
            producers.setdefault(kind, entry.role_id)

    unproduced: list[str] = []
    for entry in entries:
        for kind in entry.consumes:
            if kind not in producers:
                unproduced.append(f"{entry.role_id}:{kind}")
    check("consumed_artifacts_have_producer", not unproduced, "role_plan_artifact_without_producer")

    veto_entries = [entry for entry in entries if entry.may_veto]
    check(
        "veto_roles_consume_output",
        all(entry.consumes for entry in veto_entries),
        "role_plan_veto_role_consumes_nothing",
    )
    check(
        "veto_roles_have_upstream_producer",
        all(
            any(producers.get(kind) not in (None, entry.role_id) for kind in entry.consumes)
            for entry in veto_entries
        ),
        "role_plan_veto_role_without_producer",
    )
    check(
        "veto_roles_not_advisory",
        not any(entry.advisory_only for entry in veto_entries),
        "role_plan_advisory_role_cannot_veto",
    )

    persona_refs = [entry.persona_ref for entry in entries if entry.persona_ref]
    if persona_refs:
        if persona_resolver is None:
            check("personas_resolved", False, "role_plan_persona_resolver_unavailable")
        else:
            unresolved = [ref for ref in persona_refs if not persona_resolver(ref)]
            check("personas_resolved", not unresolved, "role_plan_persona_unresolved")
    else:
        check("personas_resolved", True, "")

    # Advisory participation is permitted: a role without a backing capability
    # may analyse, review, challenge and recommend, but never execute. The
    # limitation is recorded rather than silently treated as permission.
    limitations = tuple(
        (entry.role_id, "no_backing_capability") for entry in entries if not entry.capability_ref
    )

    return RolePlanValidation(
        allowed=not reasons,
        reason_codes=tuple(sorted(set(reasons))),
        checks=checks,
        veto_role_ids=tuple(entry.role_id for entry in veto_entries),
        execution_role_ids=tuple(entry.role_id for entry in entries if entry.execution_authority),
        advisory_role_ids=tuple(entry.role_id for entry in entries if not entry.execution_authority),
        capability_limitations=limitations,
    )
