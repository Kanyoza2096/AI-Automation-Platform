from __future__ import annotations

from dataclasses import replace

import pytest

from services.director.orchestration.contracts import AdapterRegistry
from services.director.orchestration.registry_factory import build_default_adapter_registry
from services.director.specialist_manifest import (
    ManifestValidationError,
    RuntimeCompatibility,
    SpecialistIsolation,
    SpecialistManifest,
    SpecialistResources,
    seal_manifest,
    transition_manifest,
    validate_specialist_manifest,
)


def manifest(
    *,
    engine_id: str = "research_engine",
    capabilities: tuple[str, ...] = ("research.analyze",),
    side_effect_class: str = "advisory_only",
    action_contract_ref: str | None = None,
    resources: SpecialistResources | None = None,
    compatibility: RuntimeCompatibility | None = None,
) -> SpecialistManifest:
    return seal_manifest(
        SpecialistManifest(
            schema="kdo.specialist-manifest.v1",
            specialist_id=engine_id,
            version="1.0.0",
            display_name="Research Engine",
            engine_id=engine_id,
            capabilities=capabilities,
            input_contract="kdo.director.mission-task-context.v1",
            output_contract="kdo.director.engine-contribution.v1",
            risk_class="LOW",
            side_effect_class=side_effect_class,
            isolation=SpecialistIsolation("process", "none", "read_only"),
            resource_class=resources or SpecialistResources(4096, 60, 2),
            evidence_contract="kdo.director.engine-contribution-evidence.v1",
            compatibility=compatibility or RuntimeCompatibility("1.0.0", "1.9.9"),
            action_contract_ref=action_contract_ref,
        )
    )


class Adapter:
    def __init__(self, engine_id: str, capabilities: tuple[str, ...]):
        self.engine_id = engine_id
        self.capabilities = frozenset(capabilities)
        self.max_concurrency = 2
        self.timeout_seconds = 30.0


def test_valid_manifest_is_accepted_and_marked_validated() -> None:
    validated = validate_specialist_manifest(manifest())
    assert validated.lifecycle == "VALIDATED"
    assert validated.signature.startswith("sha256:")
    assert validated.engine_id == "research_engine"


def test_duplicate_capability_declaration_is_rejected() -> None:
    with pytest.raises(ManifestValidationError, match="duplicate_capability_declaration"):
        validate_specialist_manifest(manifest(capabilities=("research.analyze", "research.analyze")))


def test_missing_contract_reference_is_rejected() -> None:
    invalid = replace(manifest(), input_contract=" ")
    with pytest.raises(ManifestValidationError, match="manifest_input_contract_required"):
        validate_specialist_manifest(invalid)


def test_invalid_resource_bound_is_rejected() -> None:
    invalid = manifest(resources=SpecialistResources(4096, 60, 0))
    with pytest.raises(ManifestValidationError, match="invalid_resource_bound:max_concurrency"):
        validate_specialist_manifest(invalid)


def test_incompatible_runtime_version_is_rejected() -> None:
    invalid = manifest(compatibility=RuntimeCompatibility("2.0.0", "2.9.9"))
    with pytest.raises(ManifestValidationError, match="runtime_version_incompatible"):
        validate_specialist_manifest(invalid)


def test_external_action_requires_existing_action_kernel_contract() -> None:
    missing = manifest(side_effect_class="external_action")
    with pytest.raises(ManifestValidationError, match="external_action_requires_action_contract"):
        validate_specialist_manifest(missing)

    unknown = manifest(side_effect_class="external_action", action_contract_ref="publish.content")
    with pytest.raises(ManifestValidationError, match="action_kernel_contract_not_found"):
        validate_specialist_manifest(unknown)

    class ActionContract:
        action_type = "publish.content"

        @staticmethod
        def validate(intent):
            return None

    accepted = validate_specialist_manifest(
        unknown,
        action_contracts={"publish.content": ActionContract()},
    )
    assert accepted.lifecycle == "VALIDATED"


def test_manifest_state_transitions_are_ordered_and_terminal() -> None:
    draft = manifest()
    validated = validate_specialist_manifest(draft)
    registered = transition_manifest(validated, "REGISTERED")
    deprecated = transition_manifest(registered, "DEPRECATED")
    retired = transition_manifest(deprecated, "RETIRED")
    assert retired.lifecycle == "RETIRED"
    with pytest.raises(ManifestValidationError, match="invalid_manifest_state_transition"):
        transition_manifest(retired, "REGISTERED")


def test_adapter_registry_attaches_manifest_without_granting_authority() -> None:
    registry = AdapterRegistry()
    adapter = Adapter("research_engine", ("research.analyze",))
    registry.register(adapter, manifest=manifest())
    registered = registry.manifest_for("research_engine")
    assert registered.lifecycle == "REGISTERED"
    assert registry.get("research_engine") is adapter


def test_adapter_registry_rejects_capability_collision_between_manifests() -> None:
    registry = AdapterRegistry()
    registry.register(
        Adapter("research_engine", ("research.analyze",)),
        manifest=manifest(),
    )
    duplicate = manifest(
        engine_id="second_engine",
        capabilities=("research.analyze",),
    )
    with pytest.raises(ValueError, match="duplicate_registered_capability"):
        registry.register(
            Adapter("second_engine", ("research.analyze",)),
            manifest=duplicate,
        )


def test_deprecated_or_retired_manifest_cannot_be_selected() -> None:
    registry = AdapterRegistry()
    registry.register(
        Adapter("research_engine", ("research.analyze",)),
        manifest=manifest(),
    )
    registry.transition_manifest("research_engine", "DEPRECATED")
    with pytest.raises(KeyError, match="specialist_manifest_not_selectable"):
        registry.get("research_engine")


def test_default_adapter_registry_has_validated_manifests_for_every_adapter() -> None:
    class Store:
        @staticmethod
        def brand_belongs_to_workspace(*args, **kwargs):
            return True

    registry = build_default_adapter_registry(director_store=Store())
    descriptions = registry.describe()
    assert len(descriptions) == 6
    assert {item['engine_id'] for item in descriptions} == {
        'condition_engine', 'content_drafting', 'content_intelligence',
        'independent_reviewer', 'knowledge_base', 'meta_engine',
    }
    reviewer = next(item for item in descriptions if item["engine_id"] == "independent_reviewer")
    assert reviewer["capabilities"] == ["review.evaluate"]
    assert reviewer["review_capabilities"] == ["review.evaluate"]
    assert reviewer["scope_type"] == "workspace"
    assert reviewer["authority"] == "none"
    for description in descriptions:
        manifest_record = registry.manifest_for(description["engine_id"])
        assert manifest_record.lifecycle == "REGISTERED"
        assert manifest_record.capabilities == tuple(description["capabilities"])
        assert manifest_record.signature.startswith("sha256:")
