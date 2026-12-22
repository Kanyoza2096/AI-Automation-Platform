"""Contract tests for the Director Dynamic Skill Ecosystem."""
from __future__ import annotations

import pytest

from services.director.skills.contracts import (
    ADAPTER_GOVERNED_HANDOFF,
    ADAPTER_NATIVE,
    EXECUTABLE_SIDE_EFFECTS,
    SkillContractError,
    SkillField,
    SkillIOSchema,
    SkillPlan,
    SkillPlanStep,
    SkillConstraints,
    parse_skill_ref,
    version_satisfies,
)
from services.director.skills.library import build_builtin_manifests, run_output_eval
from tests.skill_support import tenant_manifest


def test_manifest_fingerprint_is_stable_and_lifecycle_independent():
    manifest = tenant_manifest()
    same = tenant_manifest()
    assert manifest.fingerprint == same.fingerprint
    assert manifest.with_lifecycle("ACTIVE").fingerprint == manifest.fingerprint


def test_manifest_rejects_invalid_semver_and_capability():
    with pytest.raises(SkillContractError):
        tenant_manifest(version="1.0")
    with pytest.raises(SkillContractError):
        tenant_manifest(capability="Not A Capability")


def test_builtin_manifest_capability_matches_real_adapter():
    from services.director.orchestration.content_drafting_adapter import (
        TextOnlyContentDraftingMissionAdapter,
    )
    from services.director.orchestration.knowledge_base_adapter import (
        BrandKnowledgeBaseMissionAdapter,
    )
    from services.director.orchestration.native_adapters import (
        ContentIntelligenceMissionAdapter,
    )

    adapters = {
        "knowledge_base": BrandKnowledgeBaseMissionAdapter,
        "content_drafting": TextOnlyContentDraftingMissionAdapter,
        "content_intelligence": ContentIntelligenceMissionAdapter,
    }
    manifests = {item.binding.engine_id: item for item in build_builtin_manifests()}
    for engine_id, adapter_cls in adapters.items():
        manifest = manifests[engine_id]
        assert manifest.binding.adapter_kind == ADAPTER_NATIVE
        assert manifest.capability in adapter_cls.capabilities


def test_publish_handoff_is_governed_and_never_publishable():
    publish = next(item for item in build_builtin_manifests() if item.skill_id == "kdo.skill.publish.handoff")
    assert publish.binding.adapter_kind == ADAPTER_GOVERNED_HANDOFF
    assert publish.requires_governed_handoff is True
    assert publish.executable is False
    assert publish.side_effect_class not in EXECUTABLE_SIDE_EFFECTS
    assert publish.to_operator_view()["publish_permitted"] is False


def test_disabled_skills_are_not_executable():
    manifests = {item.skill_id: item for item in build_builtin_manifests()}
    verification = manifests["kdo.skill.verification.independent_review"]
    assert verification.lifecycle == "DISABLED"
    assert verification.executable is False
    assert "WP-04" in verification.description


def test_input_schema_validates_types_and_required_fields():
    schema = SkillIOSchema(
        fields=(
            SkillField("brand_id", "string", required=True, max_length=8),
            SkillField("count", "integer", required=False, minimum=1, maximum=3),
        )
    )
    assert schema.validate({"brand_id": "b1", "count": 2}).valid
    assert not schema.validate({}).valid
    assert not schema.validate({"brand_id": "too-long-id"}).valid
    assert not schema.validate({"brand_id": "b1", "count": 4}).valid
    assert not schema.validate({"brand_id": "b1", "count": True}).valid


def test_version_constraint_parser_and_matcher():
    assert parse_skill_ref("kdo.skill.x@>=1.0.0,<2.0.0") == ("kdo.skill.x", ">=1.0.0,<2.0.0")
    assert version_satisfies("1.5.0", ">=1.0.0,<2.0.0")
    assert not version_satisfies("2.0.0", ">=1.0.0,<2.0.0")
    assert version_satisfies("1.0.0", "")


def test_plan_authority_invariants_are_structural():
    manifest = tenant_manifest()
    step = SkillPlanStep(
        step_id="step-1",
        skill_id=manifest.skill_id,
        skill_version=manifest.version,
        engine_id=manifest.binding.engine_id,
        capability=manifest.capability,
        adapter_kind=manifest.binding.adapter_kind,
        side_effect_class=manifest.side_effect_class,
        advisory_only=True,
        role=manifest.name,
        task_id="task-1",
        depends_on=(),
        inputs={},
        consumes=(),
        produces=(),
        expected_evidence=("e",),
        timeout_seconds=1.0,
        agent_id="agent-1",
        parallel_group=0,
        selection_reason="test",
    )
    plan = SkillPlan(
        plan_id="plan-1",
        mission_id="mission-1",
        workspace_id="ws-a",
        status="READY",
        steps=(step,),
        order=(("step-1",),),
        gaps=(),
        constraints=SkillConstraints(),
        budget_seconds=10.0,
        critical_path_seconds=1.0,
        deadline_within_budget=True,
        catalogue_fingerprint="sha256:" + "a" * 64,
    )
    assert plan.publish_permitted is False
    assert plan.execution_authority_granted is False
    assert plan.to_operator_view()["publish_permitted"] is False


def test_real_in_process_output_eval_is_deterministic_and_never_authority():
    first = run_output_eval({"content": "A complete sentence about grace and truth."})
    second = run_output_eval({"content": "A complete sentence about grace and truth."})
    assert first == second
    assert first["grants_publish_authority"] is False
    assert first["authority"] == "advisory_only"
    with pytest.raises(ValueError):
        run_output_eval({"content": "   "})
    with pytest.raises(ValueError):
        run_output_eval({"content": "text", "criteria": [{"check": "unknown_check"}]})
