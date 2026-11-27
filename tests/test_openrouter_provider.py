import json

import httpx

from ai.provider import AIRequest, ProviderCapability
from ai.providers.openrouter_provider import OpenRouterProvider, _free_model_from_env


def test_openrouter_provider_is_opt_in_and_chat_only(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    provider = OpenRouterProvider()
    assert provider.is_available() is False
    assert provider.capabilities == {ProviderCapability.CHAT}
    assert provider.supports(ProviderCapability.CHAT)
    assert not provider.supports(ProviderCapability.STRUCTURED_JSON)


def test_openrouter_defaults_to_free_router_and_rejects_paid_model(monkeypatch):
    monkeypatch.delenv("OPENROUTER_FREE_MODEL", raising=False)
    assert _free_model_from_env() == "openrouter/free"
    monkeypatch.setenv("OPENROUTER_FREE_MODEL", "provider/paid-model")
    assert _free_model_from_env() == "openrouter/free"
    monkeypatch.setenv("OPENROUTER_FREE_MODEL", "provider/model:free")
    assert _free_model_from_env() == "provider/model:free"


def test_openrouter_sends_only_configured_free_model(monkeypatch):
    observed = {}

    class Response:
        status_code = 200
        def json(self):
            return {"choices": [{"message": {"content": "  safe answer  "}}]}

    class Client:
        def __init__(self, timeout):
            observed["timeout"] = timeout
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def post(self, url, headers, json):
            observed.update(url=url, headers=headers, payload=json)
            return Response()

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("OPENROUTER_FREE_MODEL", "provider/model:free")
    monkeypatch.setattr(httpx, "Client", Client)
    provider = OpenRouterProvider()
    result = provider.execute(AIRequest(prompt="hello", max_tokens=99))
    assert result.success
    assert result.text == "safe answer"
    assert observed["payload"]["model"] == "provider/model:free"
    assert observed["payload"]["max_tokens"] == 99
    assert observed["headers"]["Authorization"] == "Bearer test-key"


def test_openrouter_non_success_is_empty_and_not_success(monkeypatch):
    class Response:
        status_code = 429
        def json(self):
            return {"error": "rate limit"}

    class Client:
        def __init__(self, timeout): pass
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def post(self, *args, **kwargs): return Response()

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(httpx, "Client", Client)
    result = OpenRouterProvider().execute(AIRequest(prompt="hello"))
    assert not result.success
    assert result.text == ""
