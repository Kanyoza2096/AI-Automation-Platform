"""Role plan composition: fail-closed plan validation over composed roles."""
from __future__ import annotations

import pytest

from services.director.workforce.role_plan import (
    RolePlan,
    RolePlanEntry,
    RolePlanRejected,
    validate_role_plan,
)


def _plan(*entries: RolePlanEntry, max_roles: int = 5) -> RolePlan:
    return RolePlan(mission_id="mission-1", workspace_id="workspace-a", entries=entries, max_roles=max_roles)


def _resolver_ok(ref: str) -> bool:
    return ref in {"writer@1", "theologian_reviewer@1", "db_investigator@1"}


def test_gospel_page_plan_is_allowed():
    plan = _plan(
        RolePlanEntry(role_id="writer", persona_ref="writer@1", produces=("draft",)),
        RolePlanEntry(
            role_id="theologian_reviewer",
            persona_ref="theologian_reviewer@1",
            consumes=("draft",),
            produces=("critique",),
            may_veto=True,
        ),
    )

    validation = validate_role_plan(plan, persona_resolver=_resolver_ok)

    assert validation.allowed is True
    assert validation.reason_codes == ()
    assert validation.veto_role_ids == ("theologian_reviewer",)


def test_database_investigation_plan_is_allowed():
    plan = _plan(
        RolePlanEntry(role_id="db_investigator", persona_ref="db_investigator@1", produces=("finding",)),
        RolePlanEntry(role_id="writer", persona_ref="writer@1", consumes=("finding",), produces=("draft",)),
    )

    assert validate_role_plan(plan, persona_resolver=_resolver_ok).allowed is True


def test_veto_role_without_producer_is_rejected():
    plan = _plan(
        RolePlanEntry(role_id="writer", persona_ref="writer@1", produces=("draft",)),
        RolePlanEntry(role_id="reviewer", persona_ref="theologian_reviewer@1", consumes=("critique",), may_veto=True),
    )

    validation = validate_role_plan(plan, persona_resolver=_resolver_ok)

    assert validation.allowed is False
    assert "role_plan_artifact_without_producer" in validation.reason_codes
    assert "role_plan_veto_role_without_producer" in validation.reason_codes


def test_veto_role_must_consume_something():
    plan = _plan(RolePlanEntry(role_id="reviewer", may_veto=True, produces=("critique",)))

    validation = validate_role_plan(plan, persona_resolver=_resolver_ok)

    assert validation.allowed is False
    assert "role_plan_veto_role_consumes_nothing" in validation.reason_codes


def test_advisory_role_cannot_veto():
    plan = _plan(
        RolePlanEntry(role_id="writer", produces=("draft",)),
        RolePlanEntry(role_id="reviewer", consumes=("draft",), may_veto=True, advisory_only=True),
    )

    validation = validate_role_plan(plan, persona_resolver=_resolver_ok)

    assert validation.allowed is False
    assert "role_plan_advisory_role_cannot_veto" in validation.reason_codes


def test_persona_reference_without_resolver_fails_closed():
    plan = _plan(RolePlanEntry(role_id="writer", persona_ref="writer@1", produces=("draft",)))

    validation = validate_role_plan(plan)

    assert validation.allowed is False
    assert "role_plan_persona_resolver_unavailable" in validation.reason_codes


def test_unresolved_persona_is_rejected():
    plan = _plan(RolePlanEntry(role_id="writer", persona_ref="ghost@1", produces=("draft",)))

    validation = validate_role_plan(plan, persona_resolver=_resolver_ok)

    assert validation.allowed is False
    assert "role_plan_persona_unresolved" in validation.reason_codes


def test_duplicate_role_ids_are_rejected():
    plan = _plan(
        RolePlanEntry(role_id="writer", produces=("draft",)),
        RolePlanEntry(role_id="writer", produces=("finding",)),
    )

    validation = validate_role_plan(plan, persona_resolver=_resolver_ok)

    assert validation.allowed is False
    assert "role_plan_duplicate_role_id" in validation.reason_codes


def test_role_budget_is_enforced():
    entries = tuple(RolePlanEntry(role_id=f"role-{index}", produces=(f"kind-{index}",)) for index in range(3))

    validation = validate_role_plan(_plan(*entries, max_roles=2), persona_resolver=_resolver_ok)

    assert validation.allowed is False
    assert "role_plan_exceeds_max_roles" in validation.reason_codes


def test_self_consuming_role_is_rejected_at_construction():
    with pytest.raises(RolePlanRejected) as excinfo:
        RolePlanEntry(role_id="writer", consumes=("draft",), produces=("draft",))

    assert excinfo.value.reason == "role_plan_self_consuming_role"


def test_plan_requires_at_least_one_entry():
    with pytest.raises(RolePlanRejected) as excinfo:
        RolePlan(mission_id="mission-1", workspace_id="workspace-a", entries=())

    assert excinfo.value.reason == "role_plan_entries_required"


def test_operator_view_never_grants_execution_authority():
    plan = _plan(RolePlanEntry(role_id="writer", produces=("draft",)))

    view = validate_role_plan(plan, persona_resolver=_resolver_ok).to_operator_view()

    assert view["execution_authority_granted"] is False
    assert view["authority"] == "advisory_only"
    assert view["allowed"] is True
