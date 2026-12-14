from copy import deepcopy

import pytest

from services.director.orchestration.mission_graph_compiler import (
    MissionGraphCompilationError,
    compile_mission_graph,
    verify_mission_graph,
)


def _context(*, enabled=True, handler_bound=True, refs=None):
    return {
        "schema_version": "kdo.director.strategic-context.v1",
        "generated_at": "2026-12-14T10:00:00+00:00",
        "authority": "none",
        "scope": {"type": "platform", "workspace_id": None},
        "capabilities": {
            "items": [
                {
                    "name": "inspect_service",
                    "sector": "self",
                    "enabled": enabled,
                    "handler_bound": handler_bound,
                    "proposal_capable": True,
                    "authority": "suggest",
                    "risk": "low",
                },
                {
                    "name": "review_evidence",
                    "sector": "self",
                    "enabled": True,
                    "handler_bound": True,
                    "proposal_capable": True,
                    "authority": "suggest",
                    "risk": "low",
                },
            ]
        },
        "evidence": {
            "reference_ids": refs or [],
            "facts": [],
            "engine_signals": {"accepted": []},
        },
    }


def _steps():
    return [
        {
            "step_id": "inspect",
            "capability": "inspect_service",
            "sector": "self",
            "objective": "Inspect current service state.",
            "target": "Service health snapshot",
            "depends_on": [],
            "acceptance_criteria": ["The current state is documented."],
            "deliverables": ["A health assessment"],
            "verification_method": "Compare the assessment with the current health snapshot.",
            "evidence_refs": [],
        },
        {
            "step_id": "review",
            "capability": "review_evidence",
            "sector": "self",
            "objective": "Review the inspection evidence.",
            "target": "Health assessment",
            "depends_on": ["inspect"],
            "acceptance_criteria": ["The evidence supports the conclusion."],
            "deliverables": ["An evidence review"],
            "verification_method": "Trace each conclusion to a supplied evidence reference.",
            "evidence_refs": [],
        },
    ]


def _compile(context=None, steps=None):
    return compile_mission_graph(
        plan_id="dplan_test",
        steps=steps or _steps(),
        context=context or _context(),
        source_context_fingerprint="a" * 64,
    )


def test_compiles_dependency_graph_with_explicit_evidence_obligations():
    graph = _compile()

    assert graph["schema_version"] == "kdo.director.mission-graph.v1"
    assert graph["node_count"] == 2
    assert graph["edge_count"] == 1
    assert graph["edges"] == [{"from": "inspect", "to": "review"}]
    assert graph["topological_layers"] == [["inspect"], ["review"]]
    assert graph["review_readiness"] == "evidence_pending"
    assert graph["evidence_requirements_pending"] == ["evidence:inspect:1", "evidence:review:1"]
    assert graph["authority"] == "none"
    assert graph["task_creation_permitted"] is False
    assert graph["mission_admission_permitted"] is False
    assert graph["execution_permitted"] is False


def test_capability_not_ready_is_reported_without_claiming_runtime_authority():
    graph = _compile(_context(enabled=False))

    assert graph["compilation_status"] == "compiled"
    assert graph["review_readiness"] == "blocked_capability_not_ready"
    assert graph["capabilities_not_ready"] == ["inspect_service"]
    assert graph["nodes"][0]["capability_disposition"] == "blocked_capability_not_ready"
    assert graph["nodes"][0]["capability_binding"]["snapshot_only"] is True


def test_unknown_capability_fails_closed():
    steps = deepcopy(_steps())
    steps[0]["capability"] = "not_registered"

    with pytest.raises(MissionGraphCompilationError, match="unknown_capability"):
        _compile(steps=steps)


def test_duplicate_registry_capability_fails_closed():
    context = _context()
    context["capabilities"]["items"].append(dict(context["capabilities"]["items"][0]))

    with pytest.raises(MissionGraphCompilationError, match="duplicate_capability"):
        _compile(context)


def test_dependency_cycle_fails_closed():
    steps = deepcopy(_steps())
    steps[0]["depends_on"] = ["review"]

    with pytest.raises(MissionGraphCompilationError, match="dependency_cycle"):
        _compile(steps=steps)


def test_unknown_evidence_reference_fails_closed():
    steps = deepcopy(_steps())
    steps[0]["evidence_refs"] = ["evidence:not-in-bounded-context"]

    with pytest.raises(MissionGraphCompilationError, match="unknown_evidence"):
        _compile(steps=steps)


def test_graph_verification_detects_tampering_and_registry_drift():
    context = _context()
    graph = _compile(context)
    assert verify_mission_graph(
        graph,
        plan_id="dplan_test",
        steps=_steps(),
        context=context,
        source_context_fingerprint="a" * 64,
    ) == []

    altered = deepcopy(graph)
    altered["nodes"][0]["capability"] = "dangerous_action"
    assert verify_mission_graph(
        altered,
        plan_id="dplan_test",
        steps=_steps(),
        context=context,
        source_context_fingerprint="a" * 64,
    ) == ["mission_graph_snapshot_or_integrity_mismatch"]

    changed_context = _context(enabled=False)
    assert verify_mission_graph(
        graph,
        plan_id="dplan_test",
        steps=_steps(),
        context=changed_context,
        source_context_fingerprint="a" * 64,
    ) == ["mission_graph_snapshot_or_integrity_mismatch"]


def test_plan_verifier_recompiles_graph_against_fresh_registry_snapshot():
    from datetime import datetime, timezone
    from services.director.plan_verifier import _fingerprint, verify_strategic_plan

    now = datetime.now(timezone.utc)
    context = {
        "schema_version": "kdo.director.strategic-context.v1",
        "generated_at": now.isoformat(),
        "authority": "none",
        "scope": {"type": "platform", "workspace_id": None},
        "health_summary": {"status": "nominal"},
        "evidence": {"facts": [], "inferences": [], "unknowns": [], "conflicts": []},
        "objectives": {"items": []},
        "capabilities": {
            "items": [
                {"name": "inspect_service", "sector": "self", "enabled": True, "handler_bound": True, "proposal_capable": True, "authority": "suggest", "risk": "low"},
                {"name": "review_evidence", "sector": "self", "enabled": True, "handler_bound": True, "proposal_capable": True, "authority": "suggest", "risk": "low"},
            ]
        },
        "missions": {"recent_tasks": []},
        "learning": {"capabilities": {}},
        "platform_state": {"capabilities": [
            {"capability_id": "inspect_service", "readiness": "healthy"},
            {"capability_id": "review_evidence", "readiness": "healthy"},
        ]},
    }
    steps = _steps()
    fingerprint = _fingerprint(context)
    graph = compile_mission_graph(
        plan_id="dplan_verifier",
        steps=steps,
        context=context,
        source_context_fingerprint=fingerprint,
    )
    plan = {
        "schema_version": "kdo.director.strategic-plan.v1",
        "plan_id": "dplan_verifier",
        "objective": {"objective_id": "obj_verifier", "success_criteria": ["The evidence supports the conclusion."]},
        "steps": steps,
        "source_context_fingerprint": fingerprint,
        "source_context_generated_at": context["generated_at"],
        "mission_graph": graph,
        "authority": "none",
        "advisory_only": True,
        "execution_started": False,
        "tasks_created": False,
    }

    report = verify_strategic_plan(plan, context, now=now)
    assert report["checks"]["mission_graph_integrity"] == "pass"

    plan["mission_graph"]["nodes"][0]["capability"] = "untrusted_capability"
    report = verify_strategic_plan(plan, context, now=now)
    assert report["checks"]["mission_graph_integrity"] == "fail"
    assert "mission_graph_snapshot_or_integrity_mismatch" in report["errors"]
