"""Policy: advisory participation, and vetoes that block publication only."""
from __future__ import annotations

import pytest

from services.director.orchestration.context_assembly import (
    PUBLISH_BLOCKER_VETO,
    ContextAssemblyError,
    MissionContextRequest,
    ReviewerVeto,
    assemble_mission_context,
)
from services.director.orchestration.deadlines import RouteAttempt
from services.director.workforce.role_plan import (
    RolePlan,
    RolePlanEntry,
    RolePlanRejected,
    validate_role_plan,
)

BRIEF = "Write a devotional post on grace for the Facebook gospel page."


def _resolver(ref: str) -> bool:
    return True


def _plan(*entries: RolePlanEntry) -> RolePlan:
    return RolePlan(mission_id="mission-1", workspace_id="workspace-a", entries=entries)


def _request(**overrides) -> MissionContextRequest:
    payload = {
        "mission_id": "mission-1",
        "workspace_id": "workspace-a",
        "brief": BRIEF,
        "sector": "faith",
        "route_attempts": (RouteAttempt("gemini", 12),),
        "wave_budget_seconds": 120,
        "persona_resolver": _resolver,
    }
    payload.update(overrides)
    return MissionContextRequest(**payload)


def _veto(**overrides) -> ReviewerVeto:
    payload = {
        "veto_id": "veto-1",
        "mission_id": "mission-1",
        "workspace_id": "workspace-a",
        "issued_by_role_id": "theologian_reviewer",
        "rationale": "citation does not support the claim",
    }
    payload.update(overrides)
    return ReviewerVeto(**payload)


# --- advisory participation -------------------------------------------------


def test_role_without_capability_may_participate():
    plan = _plan(RolePlanEntry(role_id="strategy", persona_ref="strategy@1", produces=("plan",)))

    validation = validate_role_plan(plan, persona_resolver=_resolver)

    assert validation.allowed is True
    assert validation.reason_codes == ()
    assert validation.advisory_role_ids == ("strategy",)
    assert validation.execution_role_ids == ()


def test_missing_capability_is_recorded_as_a_limitation_not_a_rejection():
    plan = _plan(RolePlanEntry(role_id="risk_analyst", persona_ref="risk@1"))

    validation = validate_role_plan(plan, persona_resolver=_resolver)

    assert validation.allowed is True
    assert validation.capability_limitations == (("risk_analyst", "no_backing_capability"),)


def test_role_with_capability_holds_execution_authority():
    plan = _plan(RolePlanEntry(role_id="writer", persona_ref="writer@1", capability_ref="content_writer"))

    validation = validate_role_plan(plan, persona_resolver=_resolver)

    assert validation.execution_role_ids == ("writer",)
    assert validation.advisory_role_ids == ()
    assert validation.capability_limitations == ()


def test_explicit_advisory_flag_denies_execution_even_with_a_capability():
    entry = RolePlanEntry(role_id="critic", capability_ref="content_writer", advisory_only=True)

    assert entry.execution_authority is False


def test_advisory_role_cannot_issue_a_blocking_veto():
    plan = _plan(
        RolePlanEntry(role_id="writer", capability_ref="content_writer", produces=("draft",)),
        RolePlanEntry(role_id="critic", consumes=("draft",), may_veto=True, advisory_only=True),
    )

    validation = validate_role_plan(plan, persona_resolver=_resolver)

    assert validation.allowed is False
    assert "role_plan_advisory_role_cannot_veto" in validation.reason_codes


def test_advisory_role_still_flows_artifacts():
    plan = _plan(
        RolePlanEntry(role_id="writer", persona_ref="writer@1", produces=("draft",)),
        RolePlanEntry(role_id="critic", persona_ref="critic@1", consumes=("draft",), produces=("critique",)),
    )

    validation = validate_role_plan(plan, persona_resolver=_resolver)

    assert validation.allowed is True
    assert set(validation.advisory_role_ids) == {"writer", "critic"}


def test_limitations_are_visible_in_the_operator_view():
    plan = _plan(RolePlanEntry(role_id="knowledge", persona_ref="knowledge@1"))

    view = validate_role_plan(plan, persona_resolver=_resolver).to_operator_view()

    assert view["capability_limitations"] == [{"role_id": "knowledge", "limitation": "no_backing_capability"}]
    assert view["execution_authority_granted"] is False


def test_plan_mission_and_workspace_are_still_enforced():
    with pytest.raises(RolePlanRejected):
        _plan(RolePlanEntry(role_id=""))


# --- veto scope -------------------------------------------------------------


def test_unresolved_veto_blocks_publication_not_dispatch():
    context = assemble_mission_context(_request(vetoes=(_veto(),)))

    assert context.dispatch_permitted is True
    assert context.dispatch_blockers == ()
    assert PUBLISH_BLOCKER_VETO in context.publish_blockers
    assert context.unresolved_veto_ids == ("veto-1",)


def test_resolved_veto_does_not_block_publication_beyond_the_baseline():
    context = assemble_mission_context(_request(vetoes=(_veto(resolved=True),)))

    assert PUBLISH_BLOCKER_VETO not in context.publish_blockers
    assert context.resolved_veto_ids == ("veto-1",)
    assert context.unresolved_veto_ids == ()
    assert context.publish_permitted is False


def test_veto_never_grants_publication_even_when_resolved():
    context = assemble_mission_context(_request(vetoes=(_veto(resolved=True),), verification_available=True))

    assert context.publish_permitted is False


def test_veto_from_another_mission_is_rejected_not_silently_dropped():
    with pytest.raises(ContextAssemblyError) as excinfo:
        assemble_mission_context(_request(vetoes=(_veto(mission_id="mission-2"),)))

    assert excinfo.value.reason == "veto_mission_mismatch"


def test_veto_from_another_workspace_is_rejected():
    with pytest.raises(ContextAssemblyError) as excinfo:
        assemble_mission_context(_request(vetoes=(_veto(workspace_id="workspace-b"),)))

    assert excinfo.value.reason == "veto_workspace_mismatch"


def test_unknown_veto_scope_is_rejected():
    with pytest.raises(ContextAssemblyError) as excinfo:
        _veto(scope="everything")

    assert excinfo.value.reason == "veto_scope_unknown"


def test_a_veto_does_not_reach_an_unrelated_mission():
    blocked = assemble_mission_context(_request(vetoes=(_veto(),)))
    other = assemble_mission_context(
        _request(
            mission_id="mission-2",
            role_plan=None,
            vetoes=(),
        )
    )

    assert PUBLISH_BLOCKER_VETO in blocked.publish_blockers
    assert PUBLISH_BLOCKER_VETO not in other.publish_blockers
    assert other.dispatch_permitted is True


def test_task_scoped_veto_still_only_blocks_publication():
    context = assemble_mission_context(_request(vetoes=(_veto(task_id="t1"),)))

    assert context.dispatch_permitted is True
    assert PUBLISH_BLOCKER_VETO in context.publish_blockers


def test_advisory_roles_and_veto_compose():
    plan = _plan(
        RolePlanEntry(role_id="writer", persona_ref="writer@1", produces=("draft",)),
        RolePlanEntry(
            role_id="reviewer",
            persona_ref="reviewer@1",
            capability_ref="theology_review",
            consumes=("draft",),
            produces=("critique",),
            may_veto=True,
        ),
    )

    context = assemble_mission_context(_request(role_plan=plan, vetoes=(_veto(issued_by_role_id="reviewer"),)))

    assert context.dispatch_permitted is True
    assert context.advisory_role_ids == ("writer",)
    assert context.capability_limitations == (("writer", "no_backing_capability"),)
    assert PUBLISH_BLOCKER_VETO in context.publish_blockers
    assert context.publish_permitted is False
