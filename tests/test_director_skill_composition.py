"""Composition tests: discovery, DAG, deadlines, gaps and fallbacks."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.director.skills.composition import SkillPlanRequest, SkillPlanner, SkillPlanningError
from services.director.skills.contracts import (
    GAP_DEADLINE_EXCEEDED,
    GAP_DEPENDENCY_CYCLE,
    GAP_NO_ACTIVE_SKILL,
    PLAN_BLOCKED,
    PLAN_READY,
    PLAN_UNSUPPORTED,
    SkillConstraints,
    SkillRequirement,
)
from services.director.skills.library import build_default_skill_registry
from services.director.skills.service import SkillService, SkillServiceError
from tests.skill_support import FakeAdapter, FakeAdapterRegistry, tenant_manifest

ENGINES = frozenset({"knowledge_base", "content_drafting", "content_intelligence", "in_process.output_eval", "fake_engine"})


def _service() -> SkillService:
    registry = FakeAdapterRegistry(
        [
            FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material"),
            FakeAdapter("content_drafting", "content.draft_text"),
            FakeAdapter("content_intelligence", "research.analyze"),
            FakeAdapter("fake_engine", "a.run"),
        ]
    )
    return SkillService(adapter_registry=registry)


def test_plan_builds_dependency_dag_for_kb_content():
    service = _service()
    plan = service.plan(
        mission_id="mission-1",
        workspace_id="ws-a",
        requirements=(
            SkillRequirement(capability="content.draft_text", task_id="task-1", inputs={"brand_id": "brand-1"}),
            SkillRequirement(capability="quality.evaluate_output", task_id="task-1"),
        ),
        budget_seconds=300,
    )
    assert plan.status == PLAN_READY
    assert [step.skill_id for step in plan.steps] == [
        "kdo.skill.knowledge.brand_retrieval",
        "kdo.skill.content.text_draft",
        "kdo.skill.quality.output_eval",
    ]
    by_skill = {step.skill_id: step for step in plan.steps}
    draft = by_skill["kdo.skill.content.text_draft"]
    quality = by_skill["kdo.skill.quality.output_eval"]
    knowledge = by_skill["kdo.skill.knowledge.brand_retrieval"]
    assert knowledge.step_id in draft.depends_on
    assert draft.step_id in quality.depends_on
    assert plan.deadline_within_budget is True
    assert plan.publish_permitted is False


def test_no_hardcoded_researcher_drafter_pair():
    service = _service()
    plan = service.plan(
        mission_id="mission-2",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="quality.evaluate_output", task_id="task-1", inputs={"content": "A complete sentence."}),),
    )
    assert plan.status == PLAN_READY
    assert [step.skill_id for step in plan.steps] == ["kdo.skill.quality.output_eval"]


def test_unknown_capability_returns_structured_gap():
    service = _service()
    plan = service.plan(
        mission_id="mission-3",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="unfamiliar.task", task_id="task-1"),),
    )
    assert plan.status == PLAN_UNSUPPORTED
    assert plan.steps == ()
    gap = plan.gaps[0]
    assert gap.kind == GAP_NO_ACTIVE_SKILL
    assert gap.proposal.safe_next_steps
    assert gap.to_operator_view()["proposal"]["auto_spawned"] is False


def test_kb_only_excludes_external_research_by_default():
    registry = build_default_skill_registry()
    planner = SkillPlanner(registry)
    requirement = SkillRequirement(capability="research.analyze", task_id="task-1", inputs={"topic": "topic"})
    blocked = planner.plan(
        SkillPlanRequest(
            mission_id="mission-4",
            workspace_id="ws-a",
            requirements=(requirement,),
            budget_seconds=300,
            available_engines=ENGINES,
        )
    )
    assert blocked.status in (PLAN_BLOCKED, PLAN_UNSUPPORTED)
    assert blocked.steps == ()
    allowed = planner.plan(
        SkillPlanRequest(
            mission_id="mission-4",
            workspace_id="ws-a",
            requirements=(requirement,),
            constraints=SkillConstraints(allow_external_research=True),
            budget_seconds=300,
            available_engines=ENGINES,
        )
    )
    assert allowed.status == PLAN_READY
    assert allowed.steps[0].capability == "research.analyze"


def test_deadline_exceeded_blocks_plan():
    service = _service()
    plan = service.plan(
        mission_id="mission-5",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="content.draft_text", task_id="task-1", inputs={"brand_id": "b"}),),
        budget_seconds=10,
    )
    assert plan.status == PLAN_BLOCKED
    assert plan.deadline_within_budget is False
    assert any(gap.kind == GAP_DEADLINE_EXCEEDED for gap in plan.gaps)


def test_dependency_cycle_blocks_plan():
    registry = build_default_skill_registry()
    a = tenant_manifest(
        skill_id="tenant.skill.cycle-a",
        capability="cycle.a",
        requires=("tenant.skill.cycle-b@>=1.0.0,<2.0.0",),
    )
    b = tenant_manifest(
        skill_id="tenant.skill.cycle-b",
        capability="cycle.b",
        requires=("tenant.skill.cycle-a@>=1.0.0,<2.0.0",),
    )
    for manifest in (a, b):
        registry.register(manifest, actor_id="op", workspace_id="ws-a")
        registry.transition(
            manifest.skill_id,
            manifest.version,
            "ACTIVE",
            actor_id="op",
            reason="activate",
            workspace_id="ws-a",
        )
    planner = SkillPlanner(registry)
    plan = planner.plan(
        SkillPlanRequest(
            mission_id="mission-6",
            workspace_id="ws-a",
            requirements=(SkillRequirement(capability="cycle.a", task_id="task-1"),),
            budget_seconds=300,
            available_engines=frozenset({"fake_engine"}),
        )
    )
    assert plan.status == PLAN_BLOCKED
    assert any(gap.kind == GAP_DEPENDENCY_CYCLE for gap in plan.gaps)


def test_task_dependencies_add_edges():
    service = _service()
    plan = service.plan(
        mission_id="mission-7",
        workspace_id="ws-a",
        requirements=(
            SkillRequirement(capability="quality.evaluate_output", task_id="task-1", inputs={"content": "A sentence."}),
            SkillRequirement(capability="research.analyze", task_id="task-2", inputs={"topic": "t"}),
        ),
        constraints=SkillConstraints(allow_external_research=True),
        budget_seconds=300,
        task_dependencies={"task-2": ["task-1"]},
    )
    by_capability = {step.capability: step for step in plan.steps}
    assert by_capability["quality.evaluate_output"].step_id in by_capability["research.analyze"].depends_on


def test_parallel_groups_respect_max_parallel():
    registry = build_default_skill_registry()
    for index in range(3):
        manifest = tenant_manifest(
            skill_id=f"tenant.skill.parallel-{index}",
            capability=f"parallel.run{index}",
        )
        registry.register(manifest, actor_id="op", workspace_id="ws-a")
        registry.transition(
            manifest.skill_id,
            manifest.version,
            "ACTIVE",
            actor_id="op",
            reason="activate",
            workspace_id="ws-a",
        )
    planner = SkillPlanner(registry)
    plan = planner.plan(
        SkillPlanRequest(
            mission_id="mission-8",
            workspace_id="ws-a",
            requirements=tuple(
                SkillRequirement(capability=f"parallel.run{index}", task_id=f"task-{index}")
                for index in range(3)
            ),
            constraints=SkillConstraints(max_steps=8, max_parallel=2),
            budget_seconds=300,
            available_engines=frozenset({"fake_engine"}),
        )
    )
    assert plan.status == PLAN_READY
    assert all(len(group) <= 2 for group in plan.order)
    assert sorted(item for group in plan.order for item in group) == sorted(step.step_id for step in plan.steps)


def test_plan_id_is_deterministic():
    service = _service()
    kwargs = dict(
        mission_id="mission-9",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="quality.evaluate_output", task_id="task-1", inputs={"content": "A sentence."}),),
        budget_seconds=300,
    )
    assert service.plan(**kwargs).plan_id == service.plan(**kwargs).plan_id


def test_plan_from_workforce_design_consumes_existing_design():
    service = _service()
    design = SimpleNamespace(
        roles=(
            SimpleNamespace(
                primary_capability="content.draft_text",
                task_id="task-1",
                objective="Draft the campaign",
                evidence_refs=("task:task-1:description",),
            ),
        )
    )
    plan = service.plan_from_workforce_design(
        design,
        workspace_id="ws-a",
        mission_id="mission-10",
        task_inputs={"task-1": {"brand_id": "brand-1"}},
        budget_seconds=300,
    )
    assert plan.status == PLAN_READY
    assert any(step.capability == "content.draft_text" for step in plan.steps)


def test_fallback_is_recorded_on_step():
    registry = build_default_skill_registry()
    primary = tenant_manifest(
        skill_id="tenant.skill.primary",
        version="1.1.0",
        capability="fallback.run",
        fallbacks=("tenant.skill.fallback@>=1.0.0,<2.0.0",),
    )
    fallback = tenant_manifest(
        skill_id="tenant.skill.fallback",
        version="1.0.0",
        capability="fallback.run",
    )
    for manifest in (primary, fallback):
        registry.register(manifest, actor_id="op", workspace_id="ws-a")
        registry.transition(
            manifest.skill_id,
            manifest.version,
            "ACTIVE",
            actor_id="op",
            reason="activate",
            workspace_id="ws-a",
        )
    planner = SkillPlanner(registry)
    plan = planner.plan(
        SkillPlanRequest(
            mission_id="mission-11",
            workspace_id="ws-a",
            requirements=(SkillRequirement(capability="fallback.run", task_id="task-1"),),
            budget_seconds=300,
            available_engines=frozenset({"fake_engine"}),
        )
    )
    assert plan.status == PLAN_READY
    assert plan.steps[0].fallback_skill_id == "tenant.skill.fallback"


def test_invalid_request_is_rejected():
    with pytest.raises(SkillPlanningError):
        SkillPlanRequest(mission_id="", workspace_id="ws-a", requirements=())


def test_plan_from_workforce_design_maps_roles_and_task_inputs():
    service = _service()
    design = SimpleNamespace(
        roles=(
            SimpleNamespace(
                primary_capability="knowledge.retrieve_brand_material",
                task_id="task-1",
                objective="Retrieve brand material",
                evidence_refs=("ev-1",),
            ),
        )
    )
    plan = service.plan_from_workforce_design(
        design,
        workspace_id="ws-a",
        mission_id="mission-12",
        task_inputs={"task-1": {"brand_id": "brand-1"}},
    )
    assert plan.status == PLAN_READY
    assert plan.steps[0].inputs["brand_id"] == "brand-1"
    assert plan.steps[0].capability == "knowledge.retrieve_brand_material"
    assert plan.steps[0].task_id == "task-1"


def test_plan_from_workforce_design_without_capabilities_holds():
    service = _service()
    with pytest.raises(SkillServiceError):
        service.plan_from_workforce_design(
            SimpleNamespace(roles=()), workspace_id="ws-a", mission_id="mission-13"
        )
