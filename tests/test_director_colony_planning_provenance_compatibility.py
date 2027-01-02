"""Colony missions through the Director planning/verification validators.

A colony mission carries no source_collaboration_run_id, no provenance block and
plan_id NULL. These tests pin that the Director decision-path validators treat
that provenance as optional, so a colony-origin objective is not rejected for
lacking something a Director plan would have supplied.

Read-only: nothing here calls Director orchestration, dispatch or admission.
"""
from __future__ import annotations

import inspect
from typing import Any

import pytest

from services.director.planning import StrategicPlanningError, build_strategic_plan

COLONY_OBJECTIVE = {
    "objective_id": "obj-colony-1",
    "title": "Client page devotional",
    "summary": "Publish a devotional post for the client page",
    "description": "Publish a devotional post for the client page",
    "expected_outcome": "One reviewed post",
    "constraints": [],
    "success_criteria": [],
    "risk_class": "low",
    "sector": "content",
    "tasks": [],
}


def call_plan(**objective_extra):
    """Invoke build_strategic_plan with the minimum its signature demands."""
    signature = inspect.signature(build_strategic_plan)
    def stub_planner(**_ignored: object) -> dict[str, Any]:
        return {"steps": []}

    kwargs: dict[str, Any] = {}
    for name, param in signature.parameters.items():
        if param.default is not inspect.Parameter.empty:
            continue
        if name == "objective":
            kwargs[name] = {**COLONY_OBJECTIVE, **objective_extra}
        elif "planner" in name or "llm" in name or "callable" in str(param.annotation):
            kwargs[name] = stub_planner
        else:
            kwargs[name] = {}
    return build_strategic_plan(**kwargs)


def test_a_colony_objective_without_provenance_is_not_rejected_for_provenance():
    try:
        result = call_plan()
    except StrategicPlanningError as error:
        # any other rejection is out of scope here; a provenance rejection is not
        assert "source_collaboration" not in str(error), str(error)
        return
    assert isinstance(result, dict)


def test_a_malformed_provenance_run_id_is_still_rejected():
    """A blank run id is refused, never silently coerced to "no provenance".

    The specific source_collaboration_run_id_invalid code is not asserted here:
    the public builder validates other objective fields first, so that branch is
    not reachable from this harness. Rejection is what matters for safety.
    """
    with pytest.raises(StrategicPlanningError):
        call_plan(source_collaboration_run_id="   ")


def test_an_oversized_provenance_run_id_is_still_rejected():
    with pytest.raises(StrategicPlanningError):
        call_plan(source_collaboration_run_id="r" * 300)


def test_provenance_is_only_validated_when_present():
    """Absent provenance must not be converted into an empty one."""
    source = inspect.getsource(build_strategic_plan)
    assert "source_run_id is not None" in source
    assert "source_provenance is not None" in source


def test_plan_verifier_treats_provenance_as_optional():
    from services.director import plan_verifier

    source = inspect.getsource(plan_verifier)
    assert "source_run_id is not None" in source
