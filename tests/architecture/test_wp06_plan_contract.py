"""WP-06 plan contract, uncertainty and bounded replanning tests."""
from __future__ import annotations

import pytest

from services.director.plan_contract import (
    PlanContract,
    PlanContractError,
    PlanForecast,
    PlanStep,
    ReplanTrigger,
    bounded_replan,
    build_plan_contract_for_mission,
    decision_memory_influence,
    validate_plan_contract_for_task,
)


def _forecast(**overrides):
    values = {
        "expected_outcome": "A verified advisory recommendation.",
        "confidence": 0.7,
        "assumptions": ("source data is available",),
        "uncertainty": ("provider latency may vary",),
        "evidence_refs": ("source:crm",),
    }
    values.update(overrides)
    return PlanForecast(**values)


def _plan(**overrides):
    values = {
        "plan_id": "plan-1",
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "objective": "Research the customer segment.",
        "steps": (
            PlanStep("step-1", "task-1", "research.analyze"),
            PlanStep("step-2", "task-2", "review.analyze", depends_on=("step-1",)),
        ),
        "forecast": _forecast(),
        "max_replans": 2,
    }
    values.update(overrides)
    return PlanContract(**values)


def _trigger(**overrides):
    values = {
        "reason": "new primary source contradicts the assumption",
        "severity": "high",
        "evidence_refs": ("source:new-primary",),
        "observed_deviation": "pricing differs from the initial record",
    }
    values.update(overrides)
    return ReplanTrigger(**values)


def test_plan_requires_forecast_assumptions_and_uncertainty():
    with pytest.raises(PlanContractError, match="forecast_assumptions_required"):
        _forecast(assumptions=())
    with pytest.raises(PlanContractError, match="forecast_uncertainty_required"):
        _forecast(uncertainty=())
    with pytest.raises(PlanContractError, match="plan_confidence_invalid"):
        _forecast(confidence=1.1)


def test_plan_fingerprint_is_stable_and_never_grants_authority():
    first = _plan()
    second = _plan()

    assert first.fingerprint() == second.fingerprint()
    assert first.to_dict()["execution_authority_granted"] is False
    assert first.to_dict()["forecast"]["uncertainty"] == ["provider latency may vary"]


def test_replan_requires_evidence_and_budget():
    plan = _plan()
    with pytest.raises(PlanContractError, match="replan_evidence_required"):
        _trigger(evidence_refs=())

    exhausted = bounded_replan(
        plan, _trigger(), attempts_used=2, new_plan=_plan(plan_id="plan-2")
    )
    assert exhausted.allowed is False
    assert exhausted.reason == "replan_budget_exhausted"


def test_critical_replan_requires_operator_approval():
    plan = _plan()
    decision = bounded_replan(
        plan,
        _trigger(severity="critical"),
        attempts_used=0,
        new_plan=_plan(plan_id="plan-2"),
    )

    assert decision.allowed is False
    assert decision.requires_operator is True
    assert decision.reason == "replan_requires_operator_approval"


def test_bounded_replan_preserves_identity_and_records_attempt():
    plan = _plan()
    replacement = _plan(plan_id="plan-2", objective=plan.objective)

    decision = bounded_replan(plan, _trigger(), attempts_used=0, new_plan=replacement)

    assert decision.allowed is True
    assert decision.reason == "replan_allowed:high"
    assert decision.next_plan.replans_used == 1
    assert decision.next_plan.max_replans == plan.max_replans
    assert decision.next_plan.workspace_id == plan.workspace_id
    assert decision.to_dict()["execution_authority_granted"] is False


def test_replan_rejects_cross_mission_replacement():
    plan = _plan()
    decision = bounded_replan(
        plan,
        _trigger(),
        attempts_used=0,
        new_plan=_plan(plan_id="plan-2", mission_id="other-mission"),
    )

    assert decision.allowed is False
    assert decision.reason == "replan_identity_mismatch"


def test_decision_memory_influence_distinguishes_unknown_from_reliable():
    class Match:
        sample_count = 0
        verified_count = 0
        success_rate = None

    class Reliable:
        sample_count = 12
        verified_count = 8
        success_rate = 0.75

    unknown = decision_memory_influence(Match())
    reliable = decision_memory_influence(Reliable())

    assert unknown["used"] is False
    assert unknown["effect"] == "unknown"
    assert reliable["used"] is True
    assert reliable["effect"] == "prior_success_rate"
    assert reliable["authority"] == "none"

def test_mission_plan_contract_binds_admitted_task_assignments():
    contract = build_plan_contract_for_mission(
        plan_id="plan-1",
        workspace_id="ws-1",
        mission_id="mission-1",
        objective="Research the customer segment.",
        summary="A verified advisory recommendation.",
        constraints=("Use primary sources.",),
        limitations=("Source context may become stale.",),
        steps=(
            {
                "step_id": "step-1",
                "task_id": "task-1",
                "capability": "research.analyze",
                "depends_on": (),
                "evidence_refs": ("source:crm",),
            },
            {
                "step_id": "step-2",
                "task_id": "task-2",
                "capability": "review.analyze",
                "depends_on": ("task-1",),
                "evidence_refs": (),
            },
        ),
    )
    payload = contract.to_dict()

    assert validate_plan_contract_for_task(
        payload,
        expected_fingerprint=contract.fingerprint(),
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-2",
        capability="review.analyze",
        depends_on=("task-1",),
    )
    assert payload["execution_authority_granted"] is False
    assert payload["forecast"]["confidence"] == 0.5
    assert any("uncalibrated neutral placeholder" in item for item in payload["forecast"]["uncertainty"])


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"workspace_id": "ws-other"}, "plan_contract_scope_mismatch"),
        ({"mission_id": "mission-other"}, "plan_contract_scope_mismatch"),
        ({"execution_authority_granted": True}, "plan_contract_authority_invalid"),
    ],
)
def test_mission_plan_contract_rejects_scope_or_authority_tampering(overrides, reason):
    contract = build_plan_contract_for_mission(
        plan_id="plan-1",
        workspace_id="ws-1",
        mission_id="mission-1",
        objective="Research the customer segment.",
        summary="A verified advisory recommendation.",
        steps=({
            "step_id": "step-1",
            "task_id": "task-1",
            "capability": "research.analyze",
            "depends_on": (),
        },),
    )
    payload = {**contract.to_dict(), **overrides}
    with pytest.raises(PlanContractError, match=reason):
        validate_plan_contract_for_task(
            payload,
            expected_fingerprint=contract.fingerprint(),
            workspace_id="ws-1",
            mission_id="mission-1",
            task_id="task-1",
            capability="research.analyze",
            depends_on=(),
        )

