"""Mission context assembly: the join between plan, budget, memory and authority."""
from __future__ import annotations

import pytest

from services.director.orchestration.context_assembly import (
    PUBLISH_BLOCKER_AUTHORITY,
    PUBLISH_BLOCKER_VERIFICATION,
    ContextAssemblyError,
    MissionContextRequest,
    assemble_mission_context,
)
from services.director.orchestration.deadlines import RouteAttempt
from services.director.orchestration.precedent import PrecedentRecord
from services.director.workforce.role_plan import RolePlan, RolePlanEntry

BRIEF = "Write a devotional post on grace for the Facebook gospel page."


def _plan(**overrides) -> RolePlan:
    entries = overrides.pop(
        "entries",
        (
            RolePlanEntry(role_id="writer", persona_ref="writer@1", produces=("draft",)),
            RolePlanEntry(
                role_id="theologian_reviewer",
                persona_ref="theologian_reviewer@1",
                consumes=("draft",),
                produces=("critique",),
                may_veto=True,
            ),
        ),
    )
    payload = {
        "mission_id": "mission-1",
        "workspace_id": "workspace-a",
        "entries": entries,
    }
    payload.update(overrides)
    return RolePlan(**payload)


def _resolver(ref: str) -> bool:
    return ref in {"writer@1", "theologian_reviewer@1"}


def _request(**overrides) -> MissionContextRequest:
    payload = {
        "mission_id": "mission-1",
        "workspace_id": "workspace-a",
        "brief": BRIEF,
        "sector": "faith",
        "capabilities": ("content_writer",),
        "route_attempts": (RouteAttempt("gemini", 12), RouteAttempt("openrouter", 25)),
        "wave_budget_seconds": 120,
        "role_plan": _plan(),
        "persona_resolver": _resolver,
    }
    payload.update(overrides)
    return MissionContextRequest(**payload)


def test_healthy_mission_may_dispatch_but_never_publish():
    context = assemble_mission_context(_request())

    assert context.dispatch_permitted is True
    assert context.dispatch_blockers == ()
    assert context.publish_permitted is False
    assert PUBLISH_BLOCKER_AUTHORITY in context.publish_blockers
    assert PUBLISH_BLOCKER_VERIFICATION in context.publish_blockers


def test_incident_mission_is_blocked_before_dispatch():
    # 2026-12-17, mission_137824031295f65b1cd9: two tasks, a 75s adapter budget,
    # and a fallback chain of 90s + 30s - the first attempt alone exceeded it.
    # Replayed from the recorded values only; nothing is re-triggered.
    incident = "mission_137824031295f65b1cd9"
    request = _request(
        mission_id=incident,
        role_plan=_plan(mission_id=incident),
        route_attempts=(RouteAttempt("nvidia_nim", 90), RouteAttempt("cloudflare", 30)),
        wave_budget_seconds=75,
    )

    context = assemble_mission_context(request)

    assert context.dispatch_permitted is False
    assert "route_chain_exceeds_budget" in context.dispatch_blockers
    assert context.publish_permitted is False


def test_budget_equal_to_chain_is_permitted():
    request = _request(
        route_attempts=(RouteAttempt("nvidia_nim", 90), RouteAttempt("cloudflare", 30)),
        wave_budget_seconds=120.0,
    )

    context = assemble_mission_context(request)

    assert context.dispatch_permitted is True


def test_invalid_role_plan_blocks_dispatch_with_its_reasons():
    bad_plan = _plan(
        entries=(
            RolePlanEntry(role_id="writer", produces=("draft",)),
            RolePlanEntry(role_id="reviewer", consumes=("critique",), may_veto=True),
        )
    )

    context = assemble_mission_context(_request(role_plan=bad_plan))

    assert context.dispatch_permitted is False
    assert "role_plan_artifact_without_producer" in context.dispatch_blockers
    assert "role_plan_veto_role_without_producer" in context.dispatch_blockers


def test_a_veto_role_alone_blocks_nothing():
    context = assemble_mission_context(_request())

    assert context.pending_decisions == ()
    assert context.unresolved_veto_ids == ()
    assert context.dispatch_permitted is True


def test_no_veto_role_records_no_veto():
    plan = _plan(entries=(RolePlanEntry(role_id="writer", persona_ref="writer@1", produces=("draft",)),))

    context = assemble_mission_context(_request(role_plan=plan))

    assert context.pending_decisions == ()
    assert context.unresolved_veto_ids == ()


def test_verification_availability_only_changes_publish_blockers():
    available = assemble_mission_context(_request(verification_available=True))
    unavailable = assemble_mission_context(_request(verification_available=False))

    assert PUBLISH_BLOCKER_VERIFICATION not in available.publish_blockers
    assert PUBLISH_BLOCKER_VERIFICATION in unavailable.publish_blockers
    assert available.dispatch_permitted is True
    assert available.publish_permitted is False


def test_precedents_are_attached_and_never_block():
    memory = [
        PrecedentRecord(
            mission_id="m-past",
            workspace_id="workspace-a",
            brief=BRIEF,
            sector="faith",
            capabilities=("content_writer",),
            grade="strong",
        )
    ]

    context = assemble_mission_context(_request(), memory=memory)

    assert context.precedents is not None
    assert [match.record.mission_id for match in context.precedents.matches] == ["m-past"]
    assert context.dispatch_blockers == ()


def test_role_plan_from_another_mission_is_rejected():
    with pytest.raises(ContextAssemblyError) as excinfo:
        assemble_mission_context(_request(role_plan=_plan(mission_id="mission-2")))

    assert excinfo.value.reason == "context_role_plan_mission_mismatch"


def test_role_plan_from_another_workspace_is_rejected():
    with pytest.raises(ContextAssemblyError) as excinfo:
        assemble_mission_context(_request(role_plan=_plan(workspace_id="workspace-b")))

    assert excinfo.value.reason == "context_role_plan_workspace_mismatch"


def test_request_requires_a_route():
    with pytest.raises(ContextAssemblyError) as excinfo:
        _request(route_attempts=())

    assert excinfo.value.reason == "context_route_attempts_required"


def test_request_allows_empty_route_only_with_an_explicit_blocker():
    context = assemble_mission_context(
        _request(
            route_attempts=(),
            route_blockers=("agent_route_unavailable",),
        )
    )
    assert context.dispatch_permitted is False
    assert "agent_route_unavailable" in context.dispatch_blockers
    assert context.deadline_plan is None
    assert context.publish_permitted is False


def test_request_rejects_empty_route_blocker_strings():
    with pytest.raises(ContextAssemblyError) as excinfo:
        _request(route_attempts=(), route_blockers=("  ",))

    assert excinfo.value.reason == "context_route_blocker_invalid"


def test_personas_without_resolver_fail_closed():
    context = assemble_mission_context(_request(persona_resolver=None))

    assert context.dispatch_permitted is False
    assert "role_plan_persona_resolver_unavailable" in context.dispatch_blockers


def test_assembly_is_deterministic():
    first = assemble_mission_context(_request())
    second = assemble_mission_context(_request())

    assert first == second


def test_operator_view_separates_dispatch_from_publish():
    view = assemble_mission_context(_request()).to_operator_view()

    assert view["dispatch_permitted"] is True
    assert view["publish_permitted"] is False
    assert view["authority"] == "advisory_only"
    assert view["deadlines"]["within_budget"] is True
    assert view["role_plan"]["allowed"] is True
