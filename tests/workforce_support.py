"""Shared test fixtures for adaptive workforce tests."""
from __future__ import annotations

from services.director.specialist_manifest import (
    RuntimeCompatibility,
    SpecialistIsolation,
    SpecialistManifest,
    SpecialistResources,
    seal_manifest,
)


def workspace_manifest(
    engine_id: str,
    capabilities: tuple[str, ...],
    *,
    side_effect_class: str = "advisory_only",
    risk_class: str = "LOW",
) -> SpecialistManifest:
    return seal_manifest(
        SpecialistManifest(
            schema="kdo.specialist-manifest.v1",
            specialist_id=engine_id,
            version="1.0.0",
            display_name=engine_id.replace("_", " ").title(),
            engine_id=engine_id,
            capabilities=capabilities,
            input_contract="kdo.director.mission-task-context.v1",
            output_contract="kdo.director.engine-contribution.v1",
            risk_class=risk_class,
            side_effect_class=side_effect_class,
            isolation=SpecialistIsolation("process", "none", "read_only"),
            resource_class=SpecialistResources(4096, 60, 2),
            evidence_contract="kdo.director.engine-contribution-evidence.v1",
            compatibility=RuntimeCompatibility("1.0.0", "1.99.99"),
            lifecycle="DRAFT",
        )
    )


__all__ = ["workspace_manifest"]
