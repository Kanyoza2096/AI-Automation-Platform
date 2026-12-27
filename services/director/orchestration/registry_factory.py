"""Explicit production adapter registry assembly for Director missions."""
from __future__ import annotations

from typing import Any

from .contracts import AdapterRegistry
from .native_adapters import ContentIntelligenceMissionAdapter
from .knowledge_base_adapter import BrandKnowledgeBaseMissionAdapter
from .content_drafting_adapter import TextOnlyContentDraftingMissionAdapter
from .condition_engine_adapter import ConditionEngineMissionAdapter
from .system_testing_adapter import KdoSystemTestingMissionAdapter
from .meta_engine_adapter import MetaEngineMissionAdapter
from .independent_review_adapter import IndependentReviewMissionAdapter
from ..specialist_manifest import (
    RuntimeCompatibility,
    SpecialistIsolation,
    SpecialistManifest,
    SpecialistResources,
    seal_manifest,
)


def _manifest_for_native_adapter(adapter: Any) -> SpecialistManifest:
    """Describe a built-in adapter without granting any workspace authority."""
    engine_id = str(adapter.engine_id)
    side_effect_class = (
        "internal_write"
        if engine_id in {"condition_engine", "kdo_system_testing"}
        else "advisory_only"
    )
    return seal_manifest(
        SpecialistManifest(
            schema="kdo.specialist-manifest.v1",
            specialist_id=engine_id,
            version="1.0.0",
            display_name=engine_id.replace("_", " ").title(),
            engine_id=engine_id,
            capabilities=tuple(sorted(adapter.capabilities)),
            input_contract="kdo.director.mission-task-context.v1",
            output_contract="kdo.director.engine-contribution.v1",
            risk_class="MEDIUM" if side_effect_class == "internal_write" else "LOW",
            side_effect_class=side_effect_class,
            isolation=SpecialistIsolation(
                mode="process",
                network="allowlist" if engine_id in {"content_intelligence", "independent_reviewer"} else "none",
                filesystem="read_only",
            ),
            resource_class=SpecialistResources(
                max_tokens=8192,
                max_seconds=max(1, int(adapter.timeout_seconds)),
                max_concurrency=int(adapter.max_concurrency),
            ),
            evidence_contract="kdo.director.engine-contribution-evidence.v1",
            compatibility=RuntimeCompatibility(
                min_runtime="1.0.0",
                max_runtime="1.99.99",
            ),
            lifecycle="DRAFT",
        )
    )


def build_default_adapter_registry(
    *,
    director_store: Any,
    condition_engine: Any | None = None,
    meta_engine: Any | None = None,
    system_testing_engine: Any | None = None,
    system_testing_principal_factory: Any | None = None,
) -> AdapterRegistry:
    """Build only adapters whose workspace boundaries are explicitly wired."""
    verifier = getattr(director_store, "brand_belongs_to_workspace", None)
    if not callable(verifier):
        raise ValueError("director_store_brand_ownership_verifier_required")

    registry = AdapterRegistry()
    adapters = (
        ContentIntelligenceMissionAdapter(),
        BrandKnowledgeBaseMissionAdapter(
            repository_client=getattr(director_store, "supabase", None)
        ),
        TextOnlyContentDraftingMissionAdapter(),
        IndependentReviewMissionAdapter(),
        MetaEngineMissionAdapter(meta_engine),
        ConditionEngineMissionAdapter(
            engine=condition_engine,
            brand_ownership_verifier=verifier,
        ),
    )
    if (system_testing_engine is not None) != (system_testing_principal_factory is not None):
        raise ValueError("system_testing_engine_and_principal_factory_must_be_configured_together")
    if system_testing_engine is not None:
        adapters = (*adapters, KdoSystemTestingMissionAdapter(
            engine=system_testing_engine,
            principal_factory=system_testing_principal_factory,
        ))

    # Shadow-mode metadata: the same AdapterRegistry remains the only
    # invocation surface. Manifest registration grants no workspace access.
    for adapter in adapters:
        registry.register(adapter, manifest=_manifest_for_native_adapter(adapter))
    return registry
