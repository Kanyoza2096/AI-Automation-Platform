"""Registry tests: lifecycle, immutability, workspace isolation, resolution."""
from __future__ import annotations

import pytest

from services.director.skills.contracts import (
    GAP_NO_ACTIVE_SKILL,
    GAP_SKILL_DISABLED,
    GAP_SKILL_UNTRUSTED,
    SkillRequirement,
    TRUST_THIRD_PARTY,
    TRUST_UNVERIFIED,
)
from services.director.skills.library import build_builtin_manifests, build_default_skill_registry
from services.director.skills.registry import SkillRegistry, SkillRegistryError
from tests.skill_support import tenant_manifest


def test_builtin_registry_lists_global_skills_and_changes_fingerprint_on_lifecycle():
    registry = build_default_skill_registry()
    visible = registry.visible("ws-a")
    assert any(item.skill_id == "kdo.skill.content.text_draft" for item in visible)
    before = registry.catalogue_fingerprint("ws-a")
    registry.transition(
        "kdo.skill.content.text_draft",
        "1.0.0",
        "DEPRECATED",
        actor_id="platform-operator",
        reason="retire test",
    )
    after = registry.catalogue_fingerprint("ws-a")
    assert before != after


def test_tenant_skill_is_workspace_isolated():
    registry = build_default_skill_registry()
    manifest = tenant_manifest(skill_id="tenant.skill.isolated", capability="isolated.run")
    registry.register(manifest, actor_id="op-a", workspace_id="ws-a")
    assert any(item.skill_id == manifest.skill_id for item in registry.visible("ws-a"))
    assert not any(item.skill_id == manifest.skill_id for item in registry.visible("ws-b"))
    assert registry.describe(manifest.skill_id, "ws-b") is None


def test_version_immutability_conflict():
    registry = build_default_skill_registry()
    manifest = tenant_manifest(skill_id="tenant.skill.immutable", capability="immutable.run")
    registry.register(manifest, actor_id="op-a", workspace_id="ws-a")
    # Idempotent identical registration is accepted.
    registry.register(manifest, actor_id="op-a", workspace_id="ws-a")
    changed = tenant_manifest(
        skill_id="tenant.skill.immutable",
        capability="immutable.run",
        timeout_seconds=11.0,
    )
    with pytest.raises(SkillRegistryError) as exc:
        registry.register(changed, actor_id="op-a", workspace_id="ws-a")
    assert exc.value.reason == "skill_version_immutable_conflict"


def test_lifecycle_transition_and_audit():
    registry = build_default_skill_registry()
    manifest = tenant_manifest(skill_id="tenant.skill.lifecycle", capability="lifecycle.run")
    registry.register(manifest, actor_id="op-a", workspace_id="ws-a")
    active = registry.transition(
        manifest.skill_id,
        manifest.version,
        "ACTIVE",
        actor_id="op-a",
        reason="contract test passed",
        workspace_id="ws-a",
    )
    assert active.lifecycle == "ACTIVE"
    events = registry.audit_events("ws-a")
    assert any(event.action == "register" for event in events)
    assert any(event.action == "transition" for event in events)
    # A different workspace cannot see the tenant audit trail.
    assert registry.audit_events("ws-b") == ()


def test_unverified_skill_cannot_activate():
    registry = build_default_skill_registry()
    manifest = tenant_manifest(
        skill_id="tenant.skill.unverified",
        capability="unverified.run",
        trust_level=TRUST_UNVERIFIED,
    )
    registry.register(manifest, actor_id="op-a", workspace_id="ws-a")
    with pytest.raises(SkillRegistryError) as exc:
        registry.transition(
            manifest.skill_id,
            manifest.version,
            "ACTIVE",
            actor_id="op-a",
            reason="try activate",
            workspace_id="ws-a",
        )
    assert exc.value.reason == "unverified_skill_cannot_activate"


def test_third_party_execution_disabled_by_default():
    registry = build_default_skill_registry()
    manifest = tenant_manifest(
        skill_id="tenant.skill.thirdparty",
        capability="thirdparty.run",
        trust_level=TRUST_THIRD_PARTY,
    )
    registry.register(manifest, actor_id="op-a", workspace_id="ws-a")
    with pytest.raises(SkillRegistryError) as exc:
        registry.transition(
            manifest.skill_id,
            manifest.version,
            "ACTIVE",
            actor_id="op-a",
            reason="try activate",
            workspace_id="ws-a",
        )
    assert exc.value.reason == "third_party_skill_execution_disabled"
    with pytest.raises(SkillRegistryError):
        registry.register(
            tenant_manifest(
                skill_id="tenant.skill.thirdparty-active",
                capability="thirdparty.active",
                trust_level=TRUST_THIRD_PARTY,
                lifecycle="ACTIVE",
            ),
            actor_id="op-a",
            workspace_id="ws-a",
        )


def test_load_persisted_third_party_active_is_not_selectable():
    registry = SkillRegistry(allow_third_party_execution=False)
    manifest = tenant_manifest(
        skill_id="tenant.skill.persisted",
        capability="persisted.run",
        trust_level=TRUST_THIRD_PARTY,
        lifecycle="ACTIVE",
    )
    registry.load_persisted(manifest)
    resolution = registry.resolve(
        SkillRequirement(capability="persisted.run", evidence_refs=("task:1:description",)),
        "ws-a",
    )
    assert resolution.selected is None
    assert resolution.gap is not None
    assert resolution.gap.kind == GAP_SKILL_UNTRUSTED


def test_resolve_active_skill_and_disabled_gap():
    registry = build_default_skill_registry()
    manifest = tenant_manifest(skill_id="tenant.skill.resolve", capability="resolve.run")
    registry.register(manifest, actor_id="op-a", workspace_id="ws-a")
    requirement = SkillRequirement(capability="resolve.run", evidence_refs=("task:1:description",))
    disabled = registry.resolve(requirement, "ws-a")
    assert disabled.selected is None
    assert disabled.gap.kind == GAP_SKILL_DISABLED
    registry.transition(
        manifest.skill_id,
        manifest.version,
        "ACTIVE",
        actor_id="op-a",
        reason="activate",
        workspace_id="ws-a",
    )
    active = registry.resolve(requirement, "ws-a")
    assert active.selected is not None
    assert active.selected.skill_id == manifest.skill_id


def test_resolve_missing_capability_returns_proposal():
    registry = build_default_skill_registry()
    resolution = registry.resolve(
        SkillRequirement(capability="not.registered", evidence_refs=("task:1:description",)),
        "ws-a",
    )
    assert resolution.selected is None
    assert resolution.gap.kind == GAP_NO_ACTIVE_SKILL
    assert resolution.gap.blocking is True
    assert resolution.gap.proposal.safe_next_steps
    assert resolution.gap.proposal.auto_spawned is False


def test_resolve_fallback():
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
        registry.register(manifest, actor_id="op-a", workspace_id="ws-a")
        registry.transition(
            manifest.skill_id,
            manifest.version,
            "ACTIVE",
            actor_id="op-a",
            reason="activate",
            workspace_id="ws-a",
        )
    resolution = registry.resolve(
        SkillRequirement(capability="fallback.run", evidence_refs=("task:1:description",)),
        "ws-a",
    )
    assert resolution.selected.skill_id == "tenant.skill.primary"
    assert resolution.fallback is not None
    assert resolution.fallback.skill_id == "tenant.skill.fallback"


def test_builtin_transition_requires_platform_scope():
    registry = build_default_skill_registry()
    with pytest.raises(SkillRegistryError) as exc:
        registry.transition(
            "kdo.skill.content.text_draft",
            "1.0.0",
            "DISABLED",
            actor_id="tenant-operator",
            reason="attempt tenant disable",
            workspace_id="ws-a",
        )
    assert exc.value.reason == "builtin_lifecycle_platform_operator_required"


def test_tenant_cannot_register_global_builtin():
    registry = build_default_skill_registry()
    builtin = build_builtin_manifests()[0]
    with pytest.raises(SkillRegistryError):
        registry.register(builtin, actor_id="tenant-operator", workspace_id="ws-a", builtin=False)
