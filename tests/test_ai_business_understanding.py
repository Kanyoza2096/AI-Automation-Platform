import json
import os

import pytest
import httpx

from services.ai_business_understanding import understand_customer_message


@pytest.mark.asyncio
async def test_without_provider_uses_deterministic_fallback(monkeypatch):
    monkeypatch.delenv("KDO_AI_BASE_URL", raising=False)
    monkeypatch.delenv("KDO_AI_API_KEY", raising=False)
    result = await understand_customer_message(
        "I want to buy this",
        deterministic={"intent": "purchase_interest", "confidence": 0.8},
    )
    assert result["ai_used"] is False
    assert result["intent"] == "purchase_interest"


@pytest.mark.asyncio
async def test_ai_result_is_bounded_and_evidence_checked(monkeypatch):
    from types import SimpleNamespace

    class FakeGateway:
        async def complete_async(self, prompt, **kwargs):
            assert kwargs["capability"] == "structured_json"
            return SimpleNamespace(
                ok=True,
                text=json.dumps({
                    "intent": "price_request", "confidence": 0.91,
                    "evidence": ["How much is it?", "invented evidence"],
                    "rationale": "Customer asks for price.",
                }),
                provider="test-provider", model="test-model", latency_ms=1.0,
                reason=None, mode=None,
            )

    monkeypatch.setattr("ai.gateway.get_llm_gateway", lambda: FakeGateway())

    result = await understand_customer_message("How much is it?", deterministic={"intent": "general_inquiry", "confidence": 0.35})
    assert result["ai_used"] is True
    assert result["intent"] == "price_request"
    assert result["evidence"] == ["How much is it?"]
