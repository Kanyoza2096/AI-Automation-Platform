"""Trusted server composition for Facebook business-outcome measurement.

This is an internal follow-up entry point, not an HTTP endpoint and not part
of ordinary publish completion. Invoke it only after a Facebook post has had
time to accumulate the metric required by its enabled objective contract.
"""
from __future__ import annotations

from typing import Any


def bind_facebook_post_for_measurement(
    *,
    workspace_id: str,
    decision_id: str,
    objective_id: str,
    brand_id: str,
    platform: str,
    platform_post_id: str,
    db: Any = None,
) -> str:
    """Bind a successful Facebook publish receipt only when its contract is enabled.

    Returns not_configured for ordinary publishing with no active measurement
    contract. It never blocks or retries the publish itself.
    """
    if str(platform or "").strip().lower() != "facebook":
        return "not_applicable"
    if not all(str(value or "").strip() for value in (
        workspace_id, decision_id, objective_id, brand_id, platform_post_id
    )):
        raise ValueError("facebook_measurement_binding_identity_required")

    if db is None:
        from services.supabase import supabase_service

        db = supabase_service.service_client
    if db is None:
        raise RuntimeError("trusted_supabase_service_client_unavailable")

    rows = (
        db.table("business_outcome_measurement_contracts")
        .select("id,metric")
        .eq("workspace_id", workspace_id)
        .eq("objective_id", objective_id)
        .eq("enabled", True)
        .limit(2)
        .execute()
    ).data or []
    if not rows:
        return "not_configured"
    if len(rows) != 1:
        raise RuntimeError("facebook_measurement_contract_ambiguous")
    metric = str(rows[0].get("metric") or "").strip()
    from services.facebook_business_outcome_provider import _METRICS

    if metric not in _METRICS:
        raise RuntimeError("facebook_measurement_contract_metric_unsupported")

    from core.decision_gate import decision_gate

    decision_gate.bind_published_object(
        decision_id,
        workspace_id=workspace_id,
        brand_id=brand_id,
        platform="facebook",
        platform_post_id=platform_post_id,
        objective_id=objective_id,
    )
    return "bound"


async def verify_facebook_business_outcome(
    *,
    workspace_id: str,
    decision_id: str,
    objective_id: str,
    db: Any = None,
) -> dict[str, Any]:
    """Compose the tenant-bound Facebook provider with the trusted verifier.

    An enabled, workspace-scoped measurement contract is required by the
    verifier. No contract means no business-outcome verification. This
    function must only be called by trusted server-side mission follow-up
    code; it deliberately accepts no provider or evidence from a caller.
    """
    if db is None:
        from services.supabase import supabase_service

        db = supabase_service.service_client
        if db is None:
            raise RuntimeError("trusted_supabase_service_client_unavailable")

    from services.business_outcome_verification import (
        verify_and_record_business_outcome,
    )
    from services.facebook_business_outcome_provider import (
        FacebookPostInsightsProvider,
    )

    provider = FacebookPostInsightsProvider(supabase_client=db)
    return await verify_and_record_business_outcome(
        db=db,
        provider=provider,
        workspace_id=workspace_id,
        decision_id=decision_id,
        objective_id=objective_id,
    )


__all__ = ["bind_facebook_post_for_measurement", "verify_facebook_business_outcome"]
