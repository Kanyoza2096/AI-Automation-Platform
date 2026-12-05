import pytest

from services.director.orchestration.cost import project_mission_cost
from services.director.orchestration.state_machine import MissionRuntimeSnapshot


def snapshot(budget=None, agents=None):
    return MissionRuntimeSnapshot(
        mission_id="mission-1",
        scope_type="workspace",
        workspace_id="workspace-1",
        version=7,
        status="running",
        phase="execution",
        task_ids=("t1",),
        state_snapshot={"budget": dict(budget or {}), "agents": dict(agents or {})},
    )


def test_known_model_cost_is_estimated_from_tokens():
    projection = project_mission_cost(
        snapshot({
            "tokens_used": 1_000_000,
            "provider_calls": 3,
            "max_tokens": 2_000_000,
            "max_provider_calls": 10,
        }),
        model="gpt-4o-mini",
        output_ratio=0.25,
    )

    assert projection.tokens_used == 1_000_000
    assert projection.estimated_input_tokens == 750_000
    assert projection.estimated_output_tokens == 250_000
    assert projection.estimated_cost_usd == pytest.approx(0.2625)
    assert projection.cost_source == "estimated"
    assert projection.budget["remaining_tokens"] == 1_000_000
    assert projection.budget["remaining_provider_calls"] == 7
    assert projection.budget["exhausted"] is False


def test_recorded_cost_is_authoritative():
    projection = project_mission_cost(
        snapshot({
            "tokens_used": 1000,
            "input_tokens": 800,
            "output_tokens": 200,
            "cost_usd": 1.23,
        }),
        model="gpt-4o",
    )

    assert projection.cost_source == "recorded"
    assert projection.estimated_cost_usd == pytest.approx(1.23)
    assert projection.estimated_input_tokens == 800
    assert projection.estimated_output_tokens == 200


def test_per_agent_costs_are_reported():
    projection = project_mission_cost(
        snapshot(
            {"tokens_used": 750_000},
            agents={
                "a1": {"task_id": "t1", "contribution": {"usage_tokens": 500_000}},
                "a2": {"task_id": "t2", "contribution": {"usage_tokens": 250_000}},
            },
        ),
        model="gpt-4o-mini",
    )

    assert [item.agent_id for item in projection.per_agent] == ["a1", "a2"]
    assert projection.per_agent[0].usage_tokens == 500_000
    assert projection.per_agent[1].task_id == "t2"
    assert sum(item.estimated_cost_usd for item in projection.per_agent) == pytest.approx(
        projection.estimated_cost_usd
    )


def test_token_breakdown_is_attributed_per_engine_and_capability():
    projection = project_mission_cost(
        snapshot(
            {
                "tokens_used": 1_000,
                "input_tokens": 800,
                "output_tokens": 200,
                "cached_tokens": 300,
                "reasoning_tokens": 50,
                "cost_usd": 1.0,
            },
            agents={
                "a1": {
                    "task_id": "t1",
                    "engine_id": "research",
                    "capability": "analysis",
                    "contribution": {
                        "usage_tokens": 1_000,
                        "input_tokens": 800,
                        "output_tokens": 200,
                        "cached_tokens": 300,
                        "reasoning_tokens": 50,
                    },
                }
            },
        ),
        model="gpt-4o-mini",
    )

    assert projection.token_breakdown_source == "recorded"
    assert projection.cached_tokens == 300
    assert projection.reasoning_tokens == 50
    assert projection.estimated_cached_cost_usd == pytest.approx(0.000045)
    assert projection.estimated_reasoning_cost_usd == pytest.approx(0.00003)
    assert projection.per_agent[0].engine_id == "research"
    assert projection.per_agent[0].capability == "analysis"
    assert projection.per_engine[0].key == "research"
    assert projection.per_engine[0].cached_tokens == 300
    assert projection.per_capability[0].key == "analysis"
    assert projection.per_capability[0].reasoning_tokens == 50


def test_dispatch_assessment_permits_when_headroom_is_sufficient():
    projection = project_mission_cost(
        snapshot(
            {
                "tokens_used": 100_000,
                "provider_calls": 1,
                "max_tokens": 1_000_000,
                "max_provider_calls": 10,
            }
        ),
        estimated_tokens=100_000,
        estimated_provider_calls=1,
    )

    assert projection.dispatch.dispatch_permitted is True
    assert projection.dispatch.headroom_sufficient is True
    assert projection.dispatch.remaining_tokens_after == 800_000
    assert projection.dispatch.remaining_provider_calls_after == 8
    assert projection.dispatch.warning is False


def test_dispatch_assessment_blocks_when_token_budget_would_be_exceeded():
    projection = project_mission_cost(
        snapshot({"tokens_used": 950_000, "max_tokens": 1_000_000}),
        estimated_tokens=100_000,
    )

    assert projection.dispatch.dispatch_permitted is False
    assert "mission_token_budget_would_be_exceeded" in projection.dispatch.reason_codes


def test_dispatch_assessment_blocks_when_cost_budget_would_be_exceeded():
    projection = project_mission_cost(
        snapshot(
            {
                "tokens_used": 1_000_000,
                "cost_usd": 0.09,
                "max_cost_usd": 0.10,
            }
        ),
        model="gpt-4o-mini",
        estimated_tokens=1_000_000,
    )

    assert projection.dispatch.dispatch_permitted is False
    assert "mission_cost_budget_would_be_exceeded" in projection.dispatch.reason_codes
    assert projection.dispatch.estimated_cost_usd > 0


def test_dispatch_assessment_uses_projection_cost_ceiling_override():
    projection = project_mission_cost(
        snapshot({"tokens_used": 1_000, "cost_usd": 0.09, "max_cost_usd": 1.0}),
        max_cost_usd=0.10,
        estimated_cost_usd=0.02,
    )

    assert projection.budget["max_cost_usd"] == pytest.approx(0.10)
    assert projection.dispatch.dispatch_permitted is False
    assert "mission_cost_budget_would_be_exceeded" in projection.dispatch.reason_codes
    assert projection.dispatch.remaining_cost_usd_before == pytest.approx(0.01)


def test_dispatch_assessment_uses_estimated_historical_cost_when_unrecorded():
    projection = project_mission_cost(
        snapshot({"tokens_used": 1_000_000, "max_cost_usd": 0.10}),
        model="gpt-4o-mini",
        estimated_cost_usd=0.01,
    )

    assert projection.cost_source == "estimated"
    assert projection.estimated_cost_usd > 0.10
    assert projection.dispatch.dispatch_permitted is False
    assert "mission_cost_budget_exhausted" in projection.dispatch.reason_codes


def test_dispatch_assessment_blocks_when_current_cost_is_at_ceiling():
    projection = project_mission_cost(
        snapshot({"tokens_used": 100, "cost_usd": 0.10, "max_cost_usd": 0.10}),
        estimated_cost_usd=0.0,
    )

    assert projection.dispatch.dispatch_permitted is False
    assert "mission_cost_budget_exhausted" in projection.dispatch.reason_codes


def test_dispatch_assessment_warns_when_headroom_is_low():
    projection = project_mission_cost(
        snapshot({"tokens_used": 700_000, "max_tokens": 1_000_000}),
        estimated_tokens=100_000,
    )

    assert projection.dispatch.dispatch_permitted is True
    assert projection.dispatch.warning is True
    assert "token_headroom_low" in projection.dispatch.warning_reason_codes


@pytest.mark.parametrize("invalid_estimate", [-1, 1.5, True])
def test_dispatch_assessment_rejects_invalid_estimates(invalid_estimate):
    with pytest.raises(ValueError, match="estimated_tokens_must_be_non_negative_integer"):
        project_mission_cost(
            snapshot({"tokens_used": 1}), estimated_tokens=invalid_estimate
        )
    with pytest.raises(
        ValueError, match="estimated_provider_calls_must_be_non_negative_integer"
    ):
        project_mission_cost(
            snapshot({"tokens_used": 1}),
            estimated_provider_calls=invalid_estimate,
        )


def test_cost_ceiling_marks_budget_exhausted():
    projection = project_mission_cost(
        snapshot({"tokens_used": 1_000_000}),
        model="gpt-4o-mini",
        max_cost_usd=0.10,
    )

    assert projection.budget["exhausted"] is True
    assert projection.budget["exhaustion_reason"] == "mission_cost_ceiling_reached"
    assert projection.budget["remaining_cost_usd"] < 0
    assert "budget_exhausted" in projection.rationale


def test_unknown_model_price_is_rejected():
    with pytest.raises(ValueError, match="model_price_unknown"):
        project_mission_cost(snapshot({"tokens_used": 1}), model="unknown-model")


def test_invalid_output_ratio_is_rejected():
    with pytest.raises(ValueError, match="output_ratio_must_be_between_0_and_1"):
        project_mission_cost(snapshot({"tokens_used": 1}), output_ratio=1.5)


@pytest.mark.parametrize("invalid_ratio", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_cost_projection_inputs_are_rejected(invalid_ratio):
    with pytest.raises(ValueError, match="output_ratio_must_be_finite"):
        project_mission_cost(snapshot({"tokens_used": 1}), output_ratio=invalid_ratio)
    with pytest.raises(ValueError, match="max_cost_usd_must_be_finite"):
        project_mission_cost(
            snapshot({"tokens_used": 1}),
            max_cost_usd=invalid_ratio,
        )


def test_projection_rejects_non_finite_persisted_cost_and_ceiling():
    with pytest.raises(ValueError, match="mission_recorded_cost_invalid"):
        project_mission_cost(snapshot({"tokens_used": 1, "cost_usd": float("nan")}))

    with pytest.raises(ValueError, match="mission_cost_ceiling_invalid"):
        project_mission_cost(snapshot({"tokens_used": 1, "max_cost_usd": float("nan")}))


def test_projection_never_grants_execution_authority():
    payload = project_mission_cost(snapshot({"tokens_used": 1})).to_dict()
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False
