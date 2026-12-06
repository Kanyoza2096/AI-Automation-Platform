"""Regression tests for task-aware KDO model selection."""
from __future__ import annotations

from services.ai_policy import classify_ai_workload, select_ai_route


def _models(task: str):
    return [(route.provider, route.model) for route in select_ai_route(task)]


def test_email_triage_stays_on_laguna_even_with_large_message_and_output_budget():
    task = classify_ai_workload(
        "structured_json",
        caller="email_triage",
        prompt="x" * 12000,
        max_tokens=2500,
    )
    assert task == "email_triage"
    assert _models(task) == [
        ("nvidia_nim", "poolside/laguna-xs-2.1"),
        ("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast"),
    ]


def test_generic_classification_is_not_promoted_by_input_size_alone():
    task = classify_ai_workload(
        "classification",
        caller="classifier",
        prompt="x" * 14000,
        max_tokens=3000,
    )
    assert task == "classification"
    assert _models(task)[0] == (
        "nvidia_nim", "poolside/laguna-xs-2.1",
    )


def test_director_caller_selects_nemotron_without_a_second_model_call():
    task = classify_ai_workload(
        "structured_json",
        caller="director",
        prompt="Synthesize specialist evidence and identify disagreements.",
        max_tokens=900,
    )
    assert task == "director_synthesis"
    assert _models(task) == [
        ("nvidia_nim", "nvidia/nemotron-3-ultra-550b-a55b"),
        ("cloudflare_ai", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
    ]


def test_unlabelled_large_generation_is_promoted_to_document_generation():
    task = classify_ai_workload(
        "content_generation",
        caller="content",
        prompt="Context " * 1200,
        max_tokens=2200,
    )
    assert task == "document_generation"
    assert _models(task)[0] == (
        "nvidia_nim", "nvidia/nemotron-3-ultra-550b-a55b",
    )


def test_routine_structured_json_uses_laguna_not_nemotron():
    task = classify_ai_workload(
        "structured_json",
        caller="business_onboarding",
        prompt="Extract the supplied business profile fields.",
        max_tokens=450,
    )
    assert task == "structured_json"
    assert _models(task)[0] == (
        "nvidia_nim", "poolside/laguna-xs-2.1",
    )


def test_complex_software_engineering_prefers_nemotron_but_keeps_laguna_fallback():
    task = classify_ai_workload(
        "software_engineering",
        caller="engineering_worker",
        prompt="Review the architecture and code paths. " * 240,
        max_tokens=2400,
    )
    assert task == "software_engineering_complex"
    assert _models(task) == [
        ("nvidia_nim", "nvidia/nemotron-3-ultra-550b-a55b"),
        ("nvidia_nim", "poolside/laguna-xs-2.1"),
        ("cloudflare_ai", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
    ]

def test_gateway_applies_email_triage_caller_route(monkeypatch):
    from types import SimpleNamespace
    from ai.gateway import LLMGateway

    selected = []

    class FakeAdapter:
        def analyze(self, **kwargs):
            selected.append((kwargs["model"], kwargs["structured"]))
            return SimpleNamespace(
                status="succeeded",
                provider="nvidia_nim",
                model=kwargs["model"],
                raw_output='{"category":"reference"}',
                structured_output={"category": "reference"},
                usage=None,
                correlation_id=kwargs["correlation_id"],
                request_fingerprint="adaptive-email-triage",
                finish_reason="stop",
                error=None,
            )

        def close(self):
            pass

    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "nvapi-test")
    monkeypatch.setattr(
        "services.connectors.ai_registry.create_ai_provider_adapter",
        lambda provider, **kwargs: FakeAdapter(),
    )

    result = LLMGateway().complete(
        "Classify this email and return only the required fields.",
        caller="email_triage",
        capability="structured_json",
        max_tokens=256,
    )

    assert result.ok is True
    assert result.model == "poolside/laguna-xs-2.1"
    assert selected == [("poolside/laguna-xs-2.1", True)]

def test_gateway_preserves_explicit_strategic_analysis_capability(monkeypatch):
    from types import SimpleNamespace
    from ai.gateway import LLMGateway

    selected = []

    class FakeAdapter:
        def analyze(self, **kwargs):
            selected.append(kwargs["model"])
            return SimpleNamespace(
                status="succeeded",
                provider="nvidia_nim",
                model=kwargs["model"],
                raw_output="Evidence synthesized.",
                structured_output=None,
                usage=None,
                correlation_id=kwargs["correlation_id"],
                request_fingerprint="adaptive-strategic-analysis",
                finish_reason="stop",
                error=None,
            )

        def close(self):
            pass

    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "nvapi-test")
    monkeypatch.setattr(
        "services.connectors.ai_registry.create_ai_provider_adapter",
        lambda provider, **kwargs: FakeAdapter(),
    )

    result = LLMGateway().complete(
        "Synthesize the evidence and explain the strategic trade-offs.",
        caller="ai_chat",
        capability="strategic_analysis",
        max_tokens=512,
    )

    assert result.ok is True
    assert result.model == "nvidia/nemotron-3-ultra-550b-a55b"
    assert selected == ["nvidia/nemotron-3-ultra-550b-a55b"]
