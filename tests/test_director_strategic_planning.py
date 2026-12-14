from copy import deepcopy
from types import SimpleNamespace

import pytest

from services.director import Director
from services.director.planning import StrategicPlanningError, make_llm_strategic_planner


def objective():
    return {
        "objective_id": "objective-improve-content-quality",
        "title": "Improve content quality",
        "description": "Improve measured quality without bypassing brand publishing ownership.",
        "success_criteria": ["Quality score improves based on verified observations."],
        "constraints": ["Do not publish content.", "Do not deploy production changes."],
    }


def generated_plan():
    return {
        "summary": "Review quality evidence, then recommend schedule adjustments.",
        "steps": [
            {
                "step_id": "review",
                "capability": "review_content_quality",
                "sector": "content",
                "objective": "Review the evidence behind the quality gap.",
                "target": "Current content quality observations and source reports",
                "verification_method": "Compare current observer reports with the stated quality criteria and record missing baselines.",
                "depends_on": [],
                "acceptance_criteria": ["A quality review is supported by current evidence."],
                "deliverables": ["Evidence-linked quality assessment"],
                "rationale": "A diagnosis should precede schedule changes.",
            },
            {
                "step_id": "schedule",
                "capability": "optimize_content_schedule",
                "sector": "content",
                "objective": "Recommend a schedule optimization based on the review.",
                "target": "Brand scheduler configuration and verified quality assessment",
                "verification_method": "Trace proposed adjustments to the quality assessment without changing the scheduler.",
                "depends_on": ["review"],
                "acceptance_criteria": ["A recommendation is supported by the review."],
                "deliverables": ["Schedule recommendation"],
                "rationale": "Schedule changes are owned by the brand scheduler.",
            },
        ],
    }


def test_director_plans_objective_with_bounded_context_and_no_execution():
    calls = []
    director = Director(supabase_client=None, strategic_planner=lambda **kwargs: calls.append(kwargs) or generated_plan())
    before_tasks = set(director.tasks)

    plan = director.plan_objective(objective())

    assert len(calls) == 1
    assert calls[0]["context"]["schema_version"] == "kdo.director.strategic-context.v1"
    assert calls[0]["context"]["authority"] == "none"
    assert plan["schema_version"] == "kdo.director.strategic-plan.v1"
    assert plan["status"] == "proposed"
    assert plan["step_count"] == 2
    assert plan["dependency_edge_count"] == 1
    assert plan["steps"][1]["depends_on"] == ["review"]
    assert all(step["authority"] == "none" for step in plan["steps"])
    assert all(step["capability_readiness"]["disposition"] == "advisory_only_capability_not_ready" for step in plan["steps"])
    assert plan["advisory_only"] is True
    assert plan["execution_started"] is False
    assert plan["tasks_created"] is False
    assert set(director.tasks) == before_tasks
    assert director.get_strategic_plan(plan["plan_id"])["plan_id"] == plan["plan_id"]


def valid_intent_context():
    data = objective()
    return {
        "schemaVersion": "kdo.director.intent.v1",
        "objective": data["description"],
        "title": data["title"],
        "scope": "repository: Kanyoza2096/AI-Automation-Platform",
        "acceptanceCriteria": data["success_criteria"],
        "constraints": data["constraints"],
        "riskFlags": ["security-sensitive"],
        "interpretation": {
            "method": "deterministic-ui-classification",
            "modelValidated": False,
            "capabilityValidated": False,
            "missionGraphCompiled": False,
        },
    }


def test_director_preserves_untrusted_intent_context_without_granting_authority():
    calls = []
    submitted = objective()
    submitted["intent_context"] = valid_intent_context()
    director = Director(
        supabase_client=None,
        strategic_planner=lambda **kwargs: calls.append(kwargs) or generated_plan(),
    )

    plan = director.plan_objective(submitted)

    assert plan["objective"]["intent_context"] == valid_intent_context()
    assert calls[0]["objective"]["intent_context"]["riskFlags"] == ["security-sensitive"]
    assert plan["authority"] == "none"
    assert plan["advisory_only"] is True
    assert plan["execution_started"] is False
    assert plan["tasks_created"] is False


@pytest.mark.parametrize(
    "mutate, error",
    [
        (lambda value: value.update(schemaVersion="kdo.director.intent.v2"), "intent_context_version_unsupported"),
        (lambda value: value.update(scope="Not specified — confirm in Strategy Studio"), "intent_context_scope_unconfirmed"),
        (lambda value: value["interpretation"].update(modelValidated=True), "intent_context_authority_claim_invalid"),
        (lambda value: value.update(riskFlags=["unknown-risk"]), "intent_context_risk_flags_invalid"),
        (lambda value: value.update(objective="different objective"), "intent_context_objective_mismatch"),
    ],
)
def test_director_rejects_invalid_or_overclaiming_intent_context(mutate, error):
    submitted = objective()
    intent = valid_intent_context()
    mutate(intent)
    submitted["intent_context"] = intent
    director = Director(supabase_client=None, strategic_planner=lambda **kwargs: generated_plan())

    with pytest.raises(StrategicPlanningError, match=error):
        director.plan_objective(submitted)


def test_director_rejects_intent_context_when_criteria_or_constraints_drift():
    submitted = objective()
    intent = valid_intent_context()
    intent["acceptanceCriteria"] = ["different criterion"]
    submitted["intent_context"] = intent
    director = Director(supabase_client=None, strategic_planner=lambda **kwargs: generated_plan())

    with pytest.raises(StrategicPlanningError, match="intent_context_contract_mismatch"):
        director.plan_objective(submitted)


def test_director_does_not_run_planner_automatically_or_without_configuration():
    director = Director(supabase_client=None)
    result = director.plan_objective(objective())

    assert result["status"] == "unavailable"
    assert result["reason"] == "strategic_planner_not_configured"
    assert result["authority"] == "none"
    assert result["execution_started"] is False


@pytest.mark.parametrize(
    "mutate, error",
    [
        (lambda data: data["steps"][0].update(capability="unknown_capability"), "plan_references_unknown_capability"),
        (lambda data: data["steps"][0].update(sector="security"), "plan_capability_sector_mismatch"),
        (lambda data: data["steps"][0].update(depends_on=["missing"]), "invalid_plan_dependency"),
        (lambda data: data["steps"][0].update(depends_on=["review"]), "invalid_plan_dependency"),
        (lambda data: data["steps"][0].update(params={"secret": "must-not-pass"}), "plan_step_fields_invalid"),
    ],
)
def test_director_rejects_invalid_or_unsafe_planner_output(mutate, error):
    candidate = deepcopy(generated_plan())
    mutate(candidate)
    director = Director(supabase_client=None, strategic_planner=lambda **kwargs: candidate)

    with pytest.raises(StrategicPlanningError, match=error):
        director.plan_objective(objective())


def test_director_rejects_dependency_cycles():
    candidate = deepcopy(generated_plan())
    candidate["steps"][0]["depends_on"] = ["schedule"]
    director = Director(supabase_client=None, strategic_planner=lambda **kwargs: candidate)

    with pytest.raises(StrategicPlanningError, match="plan_dependency_cycle"):
        director.plan_objective(objective())


def test_director_rejects_objective_without_measurable_success_criteria():
    director = Director(supabase_client=None, strategic_planner=lambda **kwargs: generated_plan())
    invalid = objective()
    invalid["success_criteria"] = []

    with pytest.raises(StrategicPlanningError, match="success_criteria_invalid"):
        director.plan_objective(invalid)


def test_director_rejects_planner_output_with_execution_authority_fields():
    candidate = generated_plan()
    candidate["execution_started"] = True
    director = Director(supabase_client=None, strategic_planner=lambda **kwargs: candidate)

    with pytest.raises(StrategicPlanningError, match="planner_output_invalid"):
        director.plan_objective(objective())


def test_llm_adapter_uses_structured_director_gateway_and_redacts_execution_payloads():
    class FakeGateway:
        def __init__(self):
            self.calls = []

        def complete_structured(self, prompt, **kwargs):
            self.calls.append((prompt, kwargs))
            return SimpleNamespace(ok=True, data=generated_plan())

    gateway = FakeGateway()
    adapter = make_llm_strategic_planner(gateway)
    director = Director(supabase_client=None)
    context = director.strategic_context()
    context["evidence"]["engine_signals"]["accepted"] = [{
        "capability": "review_content_quality",
        "description": "Review evidence",
        "params": {"api_key": "do-not-send-this-secret"},
        "rationale": "secret-rationale-do-not-send",
        "success_criteria": [{"expected": "secret-criterion-do-not-send"}],
    }]
    context["missions"]["recent_tasks"] = [{
        "task_id": "task-1",
        "capability": "review_content_quality",
        "status": "planned",
        "params": {"access_token": "also-do-not-send"},
        "success_criteria": [{"expected": "task-criterion-secret"}],
    }]

    result = adapter(objective=objective(), context=context)

    assert result == generated_plan()
    assert len(gateway.calls) == 1
    prompt, kwargs = gateway.calls[0]
    assert kwargs["caller"] == "director"
    assert kwargs["workspace_id"] == "platform"
    assert kwargs["required_keys"] == ["summary", "steps"]
    assert kwargs["response_schema"]["type"] == "object"
    # Keep the provider-facing JSON schema aligned with build_strategic_plan,
    # which rejects plans containing fewer than two steps.
    assert kwargs["response_schema"]["properties"]["steps"]["minItems"] == 2
    assert kwargs["response_schema"]["properties"]["steps"]["maxItems"] == 6
    assert kwargs["response_schema"]["properties"]["steps"]["items"]["required"] == [
        "step_id", "capability", "sector", "objective", "target",
        "verification_method", "depends_on", "acceptance_criteria",
        "deliverables", "rationale", "criterion_refs", "evidence_refs",
    ]
    assert kwargs["temperature"] == 0.1
    assert kwargs["max_tokens"] == 4096
    assert "do-not-send-this-secret" not in prompt
    assert "also-do-not-send" not in prompt
    assert "secret-rationale-do-not-send" not in prompt
    assert "secret-criterion-do-not-send" not in prompt
    assert "task-criterion-secret" not in prompt
    assert '"params"' not in prompt
    assert "brand scheduler" in prompt.lower()
    assert "summary (string) and steps (array)" in prompt
    assert "Do not rename steps to plan, actions" in prompt
    assert "target" in prompt
    assert "verification_method" in prompt
    for field in (
        "step_id", "capability", "sector", "objective", "target",
        "verification_method", "depends_on",
        "acceptance_criteria", "deliverables", "rationale",
    ):
        assert field in prompt


def test_llm_adapter_receives_intent_context_as_untrusted_advisory_metadata():
    class CapturingGateway:
        def __init__(self):
            self.prompt = ""

        def complete_structured(self, prompt, **kwargs):
            self.prompt = prompt
            return SimpleNamespace(ok=True, data=generated_plan())

    gateway = CapturingGateway()
    submitted = objective()
    submitted["intent_context"] = valid_intent_context()
    adapter = make_llm_strategic_planner(gateway)

    adapter(objective=submitted, context=Director(supabase_client=None).strategic_context())

    assert "security-sensitive" in gateway.prompt
    assert "UI-originated untrusted metadata" in gateway.prompt
    assert "not authoritative policy" in gateway.prompt


def test_llm_adapter_derives_summary_when_provider_omits_it():
    class SummaryOmittingGateway:
        def complete_structured(self, prompt, **kwargs):
            data = generated_plan()
            data.pop("summary")
            return SimpleNamespace(ok=True, data=data)

    director = Director(supabase_client=None)
    adapter = make_llm_strategic_planner(SummaryOmittingGateway())

    result = adapter(objective=objective(), context=director.strategic_context())

    assert result["summary"] == (
        "Advisory plan covering: Review the evidence behind the quality gap. "
        "Recommend a schedule optimization based on the review."
    )
    assert result["steps"] == generated_plan()["steps"]


def test_llm_adapter_uses_objective_fallback_when_step_objectives_are_missing():
    class SummaryAndStepObjectiveOmittingGateway:
        def complete_structured(self, prompt, **kwargs):
            data = generated_plan()
            data.pop("summary")
            for step in data["steps"]:
                step.pop("objective")
            return SimpleNamespace(ok=True, data=data)

    director = Director(supabase_client=None)
    adapter = make_llm_strategic_planner(SummaryAndStepObjectiveOmittingGateway())

    result = adapter(objective=objective(), context=director.strategic_context())

    assert result["summary"] == (
        "Advisory proposal for Improve content quality: "
        "Quality score improves based on verified observations."
    )


def test_llm_adapter_fails_closed_when_gateway_is_unavailable():
    class UnavailableGateway:
        def complete_structured(self, prompt, **kwargs):
            return SimpleNamespace(ok=False, reason="provider_not_configured")

    director = Director(supabase_client=None)
    adapter = make_llm_strategic_planner(UnavailableGateway())

    with pytest.raises(StrategicPlanningError, match="llm_strategic_planner_unavailable"):
        adapter(objective=objective(), context=director.strategic_context())


def test_llm_adapter_requires_structured_gateway():
    with pytest.raises(StrategicPlanningError, match="configured_llm_gateway_required"):
        make_llm_strategic_planner(None)


def test_provider_failure_is_not_classified_as_invalid_objective():
    from services.director.planning import StrategicPlannerUnavailable

    director = Director(
        supabase_client=None,
        strategic_planner=lambda **kwargs: (_ for _ in ()).throw(
            ValueError("provider quota exhausted")
        ),
    )

    with pytest.raises(StrategicPlannerUnavailable, match="strategic_planner_provider_unavailable"):
        director.plan_objective(objective())


def test_llm_adapter_reports_provider_failure_as_unavailable_not_validation_error():
    from services.director.planning import StrategicPlannerUnavailable

    class RateLimitedGateway:
        def complete_structured(self, prompt, **kwargs):
            return SimpleNamespace(
                ok=False, mode=SimpleNamespace(value="degraded"),
                reason="Cloudflare AI HTTP 429", provider="cloudflare_ai",
            )

    director = Director(supabase_client=None)
    adapter = make_llm_strategic_planner(RateLimitedGateway())

    with pytest.raises(StrategicPlannerUnavailable, match="llm_strategic_planner_unavailable"):
        adapter(objective=objective(), context=director.strategic_context())


def test_director_attaches_compiled_advisory_mission_graph():
    director = Director(
        supabase_client=None,
        strategic_planner=lambda **kwargs: generated_plan(),
    )
    plan = director.plan_objective(objective())

    graph = plan["mission_graph"]
    assert graph["schema_version"] == "kdo.director.mission-graph.v1"
    assert graph["plan_id"] == plan["plan_id"]
    assert graph["node_count"] == plan["step_count"]
    assert graph["edge_count"] == plan["dependency_edge_count"]
    assert graph["authority"] == "none"
    assert graph["task_creation_permitted"] is False
    assert graph["mission_admission_permitted"] is False
    assert graph["execution_permitted"] is False
    assert plan["tasks_created"] is False
    assert plan["execution_started"] is False


def test_compiled_intent_plan_cannot_omit_its_mission_graph():
    submitted = objective()
    submitted["intent_context"] = valid_intent_context()
    director = Director(
        supabase_client=None,
        strategic_planner=lambda **kwargs: generated_plan(),
    )
    plan = director.plan_objective(submitted)
    assert plan["mission_graph"]["schema_version"] == "kdo.director.mission-graph.v1"
