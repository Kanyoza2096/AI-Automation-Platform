import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from ai.gateway import LLMGateway
from api.routers import ai_chat
from services.ai_policy import select_ai_route
from services.ai_provider import AIReceipt, AIUsage, request_fingerprint
from services.connectors.openrouter_ai_adapter import OpenRouterAIAdapter
from services.connectors.ai_registry import create_ai_provider_adapter, supported_ai_providers


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_openrouter_adapter_sends_json_mode_and_preserves_correlation():
    observed = {}
    def handler(request):
        observed["payload"] = json.loads(request.content)
        observed["headers"] = dict(request.headers)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"summary":"ok"}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        })
    adapter = OpenRouterAIAdapter(api_key="test-key", model="openrouter/free", client=client(handler))
    receipt = adapter.analyze(
        user_prompt="Return JSON", correlation_id="run-123", structured=True,
        temperature=0.1, max_output_tokens=99,
    )
    assert receipt.status == "succeeded"
    assert receipt.correlation_id == "run-123"
    assert receipt.structured_output == {"summary": "ok"}
    assert receipt.usage.total_tokens == 15
    assert observed["payload"]["model"] == "openrouter/free"
    assert observed["payload"]["response_format"] == {"type": "json_object"}
    assert observed["payload"]["max_tokens"] == 99
    assert observed["headers"]["authorization"] == "Bearer test-key"
    adapter.close()


def test_openrouter_adapter_rejects_paid_model():
    with pytest.raises(ValueError, match="free models only"):
        OpenRouterAIAdapter(api_key="test-key", model="provider/paid-model")


def test_openrouter_adapter_429_and_5xx_are_uncertain():
    for status in (429, 503):
        adapter = OpenRouterAIAdapter(
            api_key="test-key", client=client(lambda request, status=status: httpx.Response(status)),
        )
        receipt = adapter.analyze(user_prompt="hello", correlation_id="run-456")
        assert receipt.status == "uncertain"
        adapter.close()


def test_openrouter_is_registered_and_only_in_structured_policy():
    assert "openrouter" in supported_ai_providers()
    assert isinstance(
        create_ai_provider_adapter("openrouter", api_key="test-key", model="openrouter/free"),
        OpenRouterAIAdapter,
    )
    assert any(route.provider == "openrouter" for route in select_ai_route("structured_json"))
    assert all(route.provider != "openrouter" for route in select_ai_route("chat"))


def test_openrouter_fabric_is_disabled_without_explicit_flag(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("KDO_AI_OPENROUTER_ENABLED", "0")
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert LLMGateway()._ai_fabric_configured() is False


def test_gateway_openrouter_route_validates_schema_and_correlates_logs(monkeypatch, caplog):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("KDO_AI_OPENROUTER_ENABLED", "1")
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    route = SimpleNamespace(provider="openrouter", model="openrouter/free")
    monkeypatch.setattr("services.ai_policy.select_ai_route", lambda task: (route,))
    def factory(provider, **kwargs):
        class FakeAdapter:
            def analyze(self, **args):
                raw = '{"summary":"ok"}'
                return AIReceipt(
                    status="succeeded", provider="openrouter", model="openrouter/free",
                    raw_output=raw, structured_output={"summary":"ok"}, usage=None,
                    correlation_id=args["correlation_id"],
                    request_fingerprint=request_fingerprint(
                        model="openrouter/free", system_prompt="", user_prompt=args["user_prompt"],
                    ), finish_reason="stop",
                )
            def close(self): pass
        return FakeAdapter()
    monkeypatch.setattr("services.connectors.ai_registry.create_ai_provider_adapter", factory)

    schema={"type":"object","required":["summary"],"properties":{"summary":{"type":"string"}}}
    with caplog.at_level(logging.INFO, logger="kanyoza.llm_gateway"):
        result=LLMGateway().complete_structured(
            "Return a summary", workspace_id="workspace-a", caller="director",
            required_keys=["summary"], response_schema=schema,
            correlation_id="collaboration-123",
        )
    assert result.ok is True
    assert result.provider == "openrouter"
    assert result.request_id != "collaboration-123"
    assert result.ai_receipt.correlation_id == "collaboration-123"
    assert "correlation_id=collaboration-123" in caplog.text


def test_gateway_falls_through_on_wrong_schema_type(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("KDO_AI_OPENROUTER_ENABLED", "1")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    route1=SimpleNamespace(provider="gemini",model="test-gemini")
    route2=SimpleNamespace(provider="openrouter",model="openrouter/free")
    monkeypatch.setattr("services.ai_policy.select_ai_route", lambda task: (route1,route2))
    def factory(provider, **kwargs):
        class FakeAdapter:
            def analyze(self, **args):
                value=5 if provider=="gemini" else "valid"
                raw=json.dumps({"summary":value})
                return AIReceipt(
                    status="succeeded",provider=provider,model=args.get("model") or provider,
                    raw_output=raw,structured_output={"summary":value},usage=None,
                    correlation_id=args["correlation_id"],
                    request_fingerprint=request_fingerprint(
                        model=provider,system_prompt="",user_prompt=args["user_prompt"],
                    ),finish_reason="stop",
                )
            def close(self): pass
        return FakeAdapter()
    monkeypatch.setattr("services.connectors.ai_registry.create_ai_provider_adapter",factory)
    schema={"type":"object","required":["summary"],"properties":{"summary":{"type":"string"}}}
    result=LLMGateway().complete_structured(
        "Return summary",caller="director",required_keys=["summary"],
        response_schema=schema,correlation_id="run-schema",
    )
    assert result.ok is True
    assert result.provider=="openrouter"
    assert result.attempted==["gemini:test-gemini","openrouter:openrouter/free"]


def test_ai_chat_structured_stages_pass_collaboration_correlation_id():
    class FakeGateway:
        def __init__(self): self.calls=[]
        async def complete_async_structured(self, prompt, **kwargs):
            self.calls.append(kwargs)
            if "agreements" in kwargs["required_keys"]:
                data={"agreements":[],"disagreements":[],"unresolved_questions":[],"limitations":[]}
            else:
                data={
                    "headline":"Assessment complete","recommendation":"Defer pending verification.",
                    "priority_actions":[],"supporting_engines":["guardian","ai_brain"],
                    "risks":[],"unresolved_questions":[],"success_criteria":[],"constraints":[],
                }
            return SimpleNamespace(ok=True,data=data,provider="test",model="test-model")
    consultations=[
        {"engine":"guardian","status":"completed","consultation":"advisory",
         "sources":{"status":{"daily_summaries":{"status":"available","records":1}}}},
        {"engine":"ai_brain","status":"completed","consultation":"advisory",
         "sources":{"status":{"workforce_events":{"status":"empty","records":0}}}},
    ]
    gateway=FakeGateway()
    comparison=asyncio.run(ai_chat._compare_engine_evidence(
        gateway,"workspace-a","Assess",consultations,correlation_id="collaboration-456",
    ))
    recommendation=asyncio.run(ai_chat._build_director_recommendation(
        gateway,"workspace-a","Assess",consultations,comparison,correlation_id="collaboration-456",
    ))
    assert comparison["status"]=="available"
    assert recommendation["status"]=="available"
    assert len(gateway.calls)==2
    assert all(call["correlation_id"]=="collaboration-456" for call in gateway.calls)
