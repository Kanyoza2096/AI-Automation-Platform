"""Deterministic validation tests for the Director skill lifecycle.

Validation must be real (checked against the live adapter/in-process binding and
the manifest contract), deterministic, and non-destructive. It must never change
lifecycle and never grant authority.
"""
from __future__ import annotations

import pytest

from services.director.skills.contracts import (
    ADAPTER_GOVERNED_HANDOFF,
    ADAPTER_IN_PROCESS,
    SIDE_EFFECT_EXTERNAL_ACTION,
    TRUST_THIRD_PARTY,
    TRUST_UNVERIFIED,
    SkillCompatibility,
)
from services.director.skills.service import (
    SkillService,
    SkillServiceValidationError,
)
from services.director.skills.validation import (
    REASON_ADAPTER_REGISTRY_UNAVAILABLE,
    REASON_CAPABILITY_UNREGISTERED,
    REASON_ENGINE_UNREGISTERED,
    REASON_GOVERNED_HANDOFF,
    REASON_IN_PROCESS_MISSING,
    validate_skill_manifest,
)
from tests.skill_support import (
    FakeAdapter,
    FakeAdapterRegistry,
    in_process_skill,
    tenant_manifest,
)


def _native_registry() -> FakeAdapterRegistry:
    return FakeAdapterRegistry([FakeAdapter("fake_engine", "test.run")])


def test_valid_native_manifest_passes_without_mutation():
    manifest = tenant_manifest(lifecycle="DRAFT")
    result = validate_skill_manifest(
        manifest, adapter_registry=_native_registry(), in_process={}, runtime_version="1.0.0"
    )
    assert result.valid
    assert result.blocked_reasons == ()
    assert result.lifecycle == "DRAFT"
    view = result.to_operator_view()
    assert view["deterministic"] is True
    assert view["automatically_validated"] is False
    assert view["execution_authority_granted"] is False
    assert view["publish_permitted"] is False


def test_missing_adapter_registry_blocks_native_binding():
    result = validate_skill_manifest(
        tenant_manifest(lifecycle="DRAFT"),
        adapter_registry=None,
        in_process={},
        runtime_version="1.0.0",
    )
    assert not result.valid
    assert REASON_ADAPTER_REGISTRY_UNAVAILABLE in result.blocked_reasons


def test_unregistered_engine_blocks():
    result = validate_skill_manifest(
        tenant_manifest(lifecycle="DRAFT", engine_id="ghost_engine"),
        adapter_registry=_native_registry(),
        in_process={},
        runtime_version="1.0.0",
    )
    assert not result.valid
    assert REASON_ENGINE_UNREGISTERED in result.blocked_reasons


def test_engine_without_declared_capability_blocks():
    registry = FakeAdapterRegistry([FakeAdapter("fake_engine", "other.capability")])
    result = validate_skill_manifest(
        tenant_manifest(lifecycle="DRAFT"),
        adapter_registry=registry,
        in_process={},
        runtime_version="1.0.0",
    )
    assert not result.valid
    assert REASON_CAPABILITY_UNREGISTERED in result.blocked_reasons


def test_in_process_binding_present_and_missing():
    manifest = tenant_manifest(
        lifecycle="DRAFT", adapter_kind=ADAPTER_IN_PROCESS, engine_id="in_process.test"
    )
    ok = validate_skill_manifest(
        manifest,
        adapter_registry=None,
        in_process={"in_process.test": in_process_skill},
        runtime_version="1.0.0",
    )
    assert ok.valid

    missing = validate_skill_manifest(
        manifest, adapter_registry=None, in_process={}, runtime_version="1.0.0"
    )
    assert not missing.valid
    assert REASON_IN_PROCESS_MISSING in missing.blocked_reasons


def test_governed_handoff_is_not_skill_executable():
    manifest = tenant_manifest(
        lifecycle="DRAFT",
        adapter_kind=ADAPTER_GOVERNED_HANDOFF,
        side_effect_class=SIDE_EFFECT_EXTERNAL_ACTION,
        advisory_only=False,
    )
    result = validate_skill_manifest(
        manifest, adapter_registry=_native_registry(), in_process={}, runtime_version="1.0.0"
    )
    assert not result.valid
    assert REASON_GOVERNED_HANDOFF in result.blocked_reasons


def test_runtime_incompatible_blocks():
    manifest = tenant_manifest(
        lifecycle="DRAFT",
        compatibility=SkillCompatibility(min_runtime="2.0.0", max_runtime="2.99.99"),
    )
    result = validate_skill_manifest(
        manifest, adapter_registry=_native_registry(), in_process={}, runtime_version="1.0.0"
    )
    assert not result.valid
    assert "skill_runtime_incompatible" in result.blocked_reasons


def test_unverified_trust_blocks():
    manifest = tenant_manifest(lifecycle="DRAFT", trust_level=TRUST_UNVERIFIED)
    result = validate_skill_manifest(
        manifest, adapter_registry=_native_registry(), in_process={}, runtime_version="1.0.0"
    )
    assert not result.valid
    assert "unverified_skill_cannot_activate" in result.blocked_reasons


def test_third_party_is_blocked_when_execution_disabled():
    manifest = tenant_manifest(lifecycle="DRAFT", trust_level=TRUST_THIRD_PARTY)
    result = validate_skill_manifest(
        manifest,
        adapter_registry=_native_registry(),
        in_process={},
        runtime_version="1.0.0",
        allow_third_party_execution=False,
    )
    assert not result.valid
    assert "third_party_skill_execution_disabled" in result.blocked_reasons


def test_validation_is_deterministic():
    manifest = tenant_manifest(lifecycle="DRAFT")
    registry = _native_registry()
    first = validate_skill_manifest(manifest, adapter_registry=registry, in_process={})
    second = validate_skill_manifest(manifest, adapter_registry=registry, in_process={})
    assert first.valid == second.valid
    assert first.blocked_reasons == second.blocked_reasons
    assert [c.to_dict() for c in first.checks] == [c.to_dict() for c in second.checks]


def test_service_transition_to_validated_requires_real_validation():
    service = SkillService(adapter_registry=_native_registry(), runtime_version="1.0.0")
    good = tenant_manifest(skill_id="tenant.skill.good", capability="test.run", lifecycle="DRAFT")
    service.register_draft_skill(good, workspace_id="ws-a", actor_id="op-a")

    validated = service.transition_tenant_skill(
        good.skill_id,
        good.version,
        "VALIDATED",
        workspace_id="ws-a",
        actor_id="op-a",
        reason="adapter contract verified",
    )
    assert validated.lifecycle == "VALIDATED"

    # A draft whose engine is absent can never become VALIDATED through the gate.
    bad = tenant_manifest(
        skill_id="tenant.skill.bad",
        capability="test.run",
        engine_id="ghost",
        lifecycle="DRAFT",
        workspace_id="ws-b",
    )
    service.register_draft_skill(bad, workspace_id="ws-b", actor_id="op-b")
    with pytest.raises(SkillServiceValidationError) as exc:
        service.transition_tenant_skill(
            bad.skill_id,
            bad.version,
            "VALIDATED",
            workspace_id="ws-b",
            actor_id="op-b",
            reason="try validate without adapter",
        )
    assert "binding_engine_unregistered" in exc.value.result.blocked_reasons
    # Fail-closed: the lifecycle did not move.
    assert service.describe("ws-b", bad.skill_id, version=bad.version).lifecycle == "DRAFT"
