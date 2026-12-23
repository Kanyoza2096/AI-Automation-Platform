"""Native engine binding trace for the Director skill library.

Every executable skill must bind to a real, workspace-scoped, advisory-safe
adapter. The platform-scoped Meta Engine and the optional internal-write System
Testing engine are recorded explicitly so their absence is a decision, not a
fabricated capability.
"""
from __future__ import annotations

import pytest

from services.director.skills.contracts import (
    ADAPTER_NATIVE,
    EXECUTABLE_SIDE_EFFECTS,
    SIDE_EFFECT_READ_ONLY,
    SkillRequirement,
)
from services.director.skills.library import (
    NATIVE_ENGINE_TRACE,
    build_builtin_manifests,
    build_default_skill_registry,
)

_ADAPTER_CLASSES = {
    "knowledge_base": (
        "services.director.orchestration.knowledge_base_adapter",
        "BrandKnowledgeBaseMissionAdapter",
    ),
    "content_drafting": (
        "services.director.orchestration.content_drafting_adapter",
        "TextOnlyContentDraftingMissionAdapter",
    ),
    "content_intelligence": (
        "services.director.orchestration.native_adapters",
        "ContentIntelligenceMissionAdapter",
    ),
    "condition_engine": (
        "services.director.orchestration.condition_engine_adapter",
        "ConditionEngineMissionAdapter",
    ),
    "meta_engine": (
        "services.director.orchestration.meta_engine_adapter",
        "MetaEngineMissionAdapter",
    ),
    "kdo_system_testing": (
        "services.director.orchestration.system_testing_adapter",
        "KdoSystemTestingMissionAdapter",
    ),
}

_DEFAULT_REGISTRY_ENGINES = {
    "knowledge_base",
    "content_drafting",
    "content_intelligence",
    "condition_engine",
    "meta_engine",
}


def _adapter_class(engine_id: str):
    import importlib

    module_name, class_name = _ADAPTER_CLASSES[engine_id]
    module = importlib.import_module(module_name)
    return getattr(module, class_name)


def test_trace_covers_every_default_registry_engine_with_a_real_adapter():
    assert _DEFAULT_REGISTRY_ENGINES <= set(NATIVE_ENGINE_TRACE)
    for engine_id, entry in NATIVE_ENGINE_TRACE.items():
        adapter = _adapter_class(engine_id)
        assert entry["capability"] in adapter.capabilities, engine_id
        assert entry["scope_type"] in {"workspace", "platform"}
        assert entry["reason"]


def test_wave_executable_engines_are_workspace_scoped_and_advisory_safe():
    executable = {
        engine_id: entry
        for engine_id, entry in NATIVE_ENGINE_TRACE.items()
        if entry["wave_executable"]
    }
    # The KB-only retrieve -> draft workflow plus the read-only brand-health gate
    # and the (KB-only-excluded) research engine are the only real wave engines.
    assert set(executable) == {
        "knowledge_base",
        "content_drafting",
        "content_intelligence",
        "condition_engine",
    }
    for entry in executable.values():
        assert entry["scope_type"] == "workspace"


def test_platform_and_optional_engines_are_not_wave_executable():
    assert NATIVE_ENGINE_TRACE["meta_engine"]["wave_executable"] is False
    assert NATIVE_ENGINE_TRACE["meta_engine"]["scope_type"] == "platform"
    assert NATIVE_ENGINE_TRACE["kdo_system_testing"]["wave_executable"] is False


def test_active_native_skills_bind_only_real_adapters():
    manifests = {item.skill_id: item for item in build_builtin_manifests()}
    for manifest in manifests.values():
        if manifest.lifecycle != "ACTIVE":
            continue
        if manifest.binding.adapter_kind != ADAPTER_NATIVE:
            continue
        engine_id = manifest.binding.engine_id
        if engine_id.startswith("unbound"):
            continue
        entry = NATIVE_ENGINE_TRACE.get(engine_id)
        assert entry is not None, f"{manifest.skill_id} binds unknown engine {engine_id}"
        assert manifest.capability == entry["capability"]
        assert entry["wave_executable"] is True
        assert manifest.side_effect_class in EXECUTABLE_SIDE_EFFECTS


def test_kb_only_workflow_is_covered_by_two_active_native_skills():
    active = {
        item.binding.engine_id
        for item in build_builtin_manifests()
        if item.lifecycle == "ACTIVE" and item.binding.adapter_kind == ADAPTER_NATIVE
    }
    assert {"knowledge_base", "content_drafting"} <= active


def test_condition_brand_health_skill_is_a_real_read_only_binding():
    manifest = next(
        item
        for item in build_builtin_manifests()
        if item.skill_id == "kdo.skill.condition.brand_health"
    )
    assert manifest.lifecycle == "ACTIVE"
    assert manifest.binding.adapter_kind == ADAPTER_NATIVE
    assert manifest.binding.engine_id == "condition_engine"
    assert manifest.capability == "calculate_brand_health"
    assert manifest.side_effect_class == SIDE_EFFECT_READ_ONLY
    assert manifest.executable is True
    # Typed input: brand_id is required and bounded.
    assert manifest.inputs.validate({"brand_id": "brand-1"}).valid
    assert not manifest.inputs.validate({}).valid


@pytest.mark.parametrize(
    "skill_id",
    ["kdo.skill.platform.health_snapshot", "kdo.skill.testing.system_verify"],
)
def test_unsafe_engines_are_registered_disabled_not_selectable(skill_id):
    manifest = next(item for item in build_builtin_manifests() if item.skill_id == skill_id)
    assert manifest.lifecycle == "DISABLED"
    assert manifest.executable is False
    registry = build_default_skill_registry()
    # A disabled skill is never returned as an ACTIVE resolution.
    active = registry.visible(None, lifecycle="ACTIVE")
    assert all(item.skill_id != skill_id for item in active)


def test_unknown_capability_is_not_fabricated_by_the_library():
    registry = build_default_skill_registry()
    resolution = registry.resolve(
        SkillRequirement(capability="calculate_brand_health", task_id="t1"),
        "ws-a",
        runtime_version="1.0.0",
    )
    assert resolution.selected is not None
    # A capability with no real binding must surface as a gap, never a skill.
    missing = registry.resolve(
        SkillRequirement(capability="condition.magic_insight", task_id="t2"),
        "ws-a",
        runtime_version="1.0.0",
    )
    assert missing.selected is None
    assert missing.gap is not None
