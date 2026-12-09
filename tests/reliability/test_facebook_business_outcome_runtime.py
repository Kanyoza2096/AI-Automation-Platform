from __future__ import annotations

import pytest

from services import facebook_business_outcome_runtime as runtime


@pytest.mark.asyncio
async def test_runtime_composes_only_server_created_facebook_provider(monkeypatch):
    calls = []
    db = object()

    class Provider:
        def __init__(self, *, supabase_client):
            assert supabase_client is db
            calls.append("provider_created")

    async def verify(**kwargs):
        calls.append(kwargs)
        return {"verified": True}

    monkeypatch.setattr(
        runtime,
        "FacebookPostInsightsProvider",
        Provider,
        raising=False,
    )
    monkeypatch.setattr(
        runtime,
        "verify_and_record_business_outcome",
        verify,
        raising=False,
    )

    # Imports happen inside the composition function, so patch the source
    # modules used by those imports.
    import services.facebook_business_outcome_provider as provider_module
    import services.business_outcome_verification as verifier_module

    monkeypatch.setattr(provider_module, "FacebookPostInsightsProvider", Provider)
    monkeypatch.setattr(verifier_module, "verify_and_record_business_outcome", verify)

    result = await runtime.verify_facebook_business_outcome(
        workspace_id="ws-1",
        decision_id="decision-1",
        objective_id="objective-1",
        db=db,
    )

    assert result == {"verified": True}
    assert calls[0] == "provider_created"
    assert calls[1]["db"] is db
    assert calls[1]["provider"].__class__ is Provider
    assert calls[1]["workspace_id"] == "ws-1"
    assert calls[1]["decision_id"] == "decision-1"
    assert calls[1]["objective_id"] == "objective-1"
