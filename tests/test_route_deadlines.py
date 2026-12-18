"""Route-aware deadlines expose an insufficient wave budget before dispatch."""
from __future__ import annotations

import pytest

from services.director.orchestration.deadlines import (
    REASON_CHAIN_EXCEEDS_BUDGET,
    DeadlineContractError,
    RouteAttempt,
    plan_deadlines,
    plan_from_route,
)


def test_chain_that_fits_reports_headroom():
    plan = plan_deadlines(
        [RouteAttempt("gemini", 12), RouteAttempt("openrouter", 25)],
        budget_seconds=120,
        safety_margin_seconds=5,
    )

    assert plan.within_budget is True
    assert plan.attempt_deadlines == (12.0, 37.0)
    assert plan.total_required_seconds == 42.0
    assert plan.headroom_seconds == 78.0
    assert plan.reason_codes == ()


def test_incident_chain_exceeds_the_adapter_budget():
    # 2026-12-17: 90s NIM + 30s Cloudflare inside a 75s adapter budget.
    plan = plan_deadlines(
        [RouteAttempt("nvidia_nim", 90), RouteAttempt("cloudflare", 30)],
        budget_seconds=75,
    )

    assert plan.within_budget is False
    assert plan.reason_codes == (REASON_CHAIN_EXCEEDS_BUDGET,)
    assert plan.total_required_seconds == 120.0
    assert plan.headroom_seconds == -45.0


def test_chain_equal_to_budget_still_fits():
    plan = plan_deadlines(
        [RouteAttempt("nvidia_nim", 90), RouteAttempt("cloudflare", 30)], budget_seconds=120
    )

    assert plan.within_budget is True
    assert plan.headroom_seconds == 0.0


def test_margin_can_push_a_fitting_chain_over_budget():
    plan = plan_deadlines(
        [RouteAttempt("gemini", 100)], budget_seconds=120, safety_margin_seconds=30
    )

    assert plan.within_budget is False
    assert plan.total_required_seconds == 130.0


def test_empty_chain_is_rejected():
    with pytest.raises(DeadlineContractError) as excinfo:
        plan_deadlines([], budget_seconds=120)

    assert excinfo.value.reason == "route_chain_empty"


def test_non_positive_timeout_is_rejected():
    with pytest.raises(DeadlineContractError):
        RouteAttempt("gemini", 0)


def test_non_positive_budget_is_rejected():
    with pytest.raises(DeadlineContractError):
        plan_deadlines([RouteAttempt("gemini", 12)], budget_seconds=0)


def test_negative_margin_is_rejected():
    with pytest.raises(DeadlineContractError):
        plan_deadlines([RouteAttempt("gemini", 12)], budget_seconds=120, safety_margin_seconds=-1)


def test_plan_from_attempts_route():
    plan = plan_from_route(
        {"attempts": [{"provider": "nim", "timeout_seconds": 90}, {"provider": "cf", "timeout_seconds": 30}]},
        budget_seconds=75,
    )

    assert [attempt.provider for attempt in plan.attempts] == ["nim", "cf"]
    assert plan.within_budget is False


def test_plan_from_providers_route():
    plan = plan_from_route(
        {"providers": ["gemini", "openrouter"], "timeouts_seconds": {"gemini": 12, "openrouter": 25}},
        budget_seconds=60,
    )

    assert plan.total_required_seconds == 37.0
    assert plan.within_budget is True


def test_operator_view_carries_cumulative_deadlines():
    view = plan_deadlines([RouteAttempt("a", 10), RouteAttempt("b", 20)], budget_seconds=100).to_operator_view()

    assert view["attempts"][1]["cumulative_deadline_seconds"] == 30.0
    assert view["within_budget"] is True
