"""Design diagnostics: an empty workforce design must explain itself."""
from __future__ import annotations

import pytest

from services.director.workforce.contracts import (
    MissionCapabilityProfile,
    WorkforceDesign,
    WorkforceValidation,
)
from services.director.workforce.diagnostics import design_diagnostics


def _profile(*reason_codes: str) -> MissionCapabilityProfile:
    return MissionCapabilityProfile(
        mission_id="mission-1",
        scope_type="workspace",
        workspace_id="workspace-a",
        objective="Design a workforce for a devotional mission",
        requirements=(),
        reason_codes=reason_codes,
    )


def _design(profile: MissionCapabilityProfile, *, status: str = "NEEDS_REVIEW", reason_codes=()) -> WorkforceDesign:
    return WorkforceDesign(
        design_id="design-1",
        profile=profile,
        roles=(),
        gaps=(),
        status=status,
        catalogue_fingerprint="fp",
        reason_codes=reason_codes,
    )


def _validation(*, allowed: bool, reason_codes=()) -> WorkforceValidation:
    return WorkforceValidation(
        allowed=allowed,
        status="VALIDATED" if allowed else "DENIED",
        validated_roles=(),
        blocked_roles=(),
        reason_codes=reason_codes,
    )


def _diagnostics(profile, design, validation):
    return design_diagnostics(profile=profile, design=design, validation=validation)


def test_disabled_inference_is_explained_with_a_next_action():
    profile = _profile(
        "task_capability_metadata_incomplete",
        "mission_capability_requirements_unresolved",
        "capability_inference_not_configured",
    )

    diagnostics = _diagnostics(profile, _design(profile), _validation(allowed=False))

    codes = [cause["reason_code"] for cause in diagnostics["causes"]]
    assert "capability_inference_not_configured" in codes
    cause = next(item for item in diagnostics["causes"] if item["reason_code"] == "capability_inference_not_configured")
    assert "inference is disabled" in cause["explanation"]
    assert "KDO_DIRECTOR_WORKFORCE_MODEL_INFERENCE_ENABLED" in cause["next_action"]
    assert diagnostics["blocked"] is True
    assert diagnostics["next_actions"]


def test_empty_design_reports_zero_roles_and_a_blocked_reason():
    profile = _profile("mission_capability_requirements_unresolved")

    diagnostics = _diagnostics(profile, _design(profile), _validation(allowed=False))

    assert diagnostics["role_count"] == 0
    assert diagnostics["gap_count"] == 0
    assert diagnostics["blocked"] is True
    assert diagnostics["blocked_reason"] == "mission_capability_requirements_unresolved"


def test_optional_only_requirements_are_explained():
    profile = _profile("mission_has_no_required_capabilities")

    diagnostics = _diagnostics(profile, _design(profile), _validation(allowed=False))

    cause = diagnostics["causes"][0]
    assert "none are marked required" in cause["explanation"]
    assert "required" in cause["next_action"]


def test_empty_catalogue_is_explained():
    profile = _profile("capability_catalogue_unavailable")

    diagnostics = _diagnostics(profile, _design(profile), _validation(allowed=False))

    cause = diagnostics["causes"][0]
    assert "no registered adapter" in cause["explanation"].lower()
    assert "adapter" in cause["next_action"].lower()


def test_unknown_reason_code_is_preserved_not_dropped():
    profile = _profile("some_future_reason_code")

    diagnostics = _diagnostics(profile, _design(profile), _validation(allowed=False))

    assert diagnostics["reason_codes"] == ["some_future_reason_code"]
    assert diagnostics["causes"][0]["reason_code"] == "some_future_reason_code"
    assert diagnostics["causes"][0]["explanation"]


def test_reason_codes_are_deduplicated_and_ordered():
    profile = _profile("capability_catalogue_unavailable")
    design = _design(profile, reason_codes=("capability_catalogue_unavailable", "second_code"))
    validation = _validation(allowed=False, reason_codes=("second_code", "third_code"))

    diagnostics = _diagnostics(profile, design, validation)

    assert diagnostics["reason_codes"] == [
        "capability_catalogue_unavailable",
        "second_code",
        "third_code",
    ]


def test_ready_design_has_no_blocking_cause():
    profile = _profile()
    design = _design(profile, status="READY")

    diagnostics = _diagnostics(profile, design, _validation(allowed=True))

    assert diagnostics["blocked"] is False
    assert diagnostics["blocked_reason"] == ""
    assert diagnostics["blocking_reason_codes"] == []
    assert diagnostics["causes"] == []


def test_diagnostics_never_grant_authority():
    profile = _profile("capability_inference_not_configured")

    diagnostics = _diagnostics(profile, _design(profile), _validation(allowed=False))

    assert diagnostics["authority"] == "advisory_only"
    assert diagnostics["execution_authority_granted"] is False
    assert diagnostics["execution_started"] is False


def test_diagnostics_report_inference_state_verbatim():
    profile = _profile("capability_inference_not_configured")

    diagnostics = _diagnostics(profile, _design(profile), _validation(allowed=False))

    assert diagnostics["inference"] == {
        "provider": "deterministic",
        "model": None,
        "used": False,
    }


@pytest.mark.asyncio
async def test_design_response_carries_diagnostics_for_a_disabled_inference_service():
    from services.director.workforce import WorkforceRuntimeService
    from tests.test_director_adaptive_workforce_inference import _runtime, _store

    store = _store(
        first_description="Draft the Ships & Shrugs devotional",
        second_description="Review the devotional citations",
        objective="Design a workforce for the devotional mission",
    )
    service = WorkforceRuntimeService(_runtime(store, (("content_intelligence", "research.analyze"),)))

    result = await service.design(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        objective="Design a workforce for the devotional mission",
        actor_id="operator-1",
        identity_verified=True,
    )
    diagnostics = result.to_operator_view()["diagnostics"]

    assert diagnostics["blocked"] is True
    assert diagnostics["role_count"] == 0
    assert "capability_inference_not_configured" in diagnostics["blocking_reason_codes"]
    assert diagnostics["next_actions"]
    assert diagnostics["execution_authority_granted"] is False
