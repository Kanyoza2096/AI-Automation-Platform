"""Trusted server composition for Facebook business-outcome measurement.

This is an internal follow-up entry point, not an HTTP endpoint and not part
of ordinary publish completion. Invoke it only after a Facebook post has had
time to accumulate the metric required by its enabled objective contract.
"""
from __future__ import annotations

from typing import Any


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


__all__ = ["verify_facebook_business_outcome"]
