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
        ("nvidia_nim", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
        ("nvidia_nim", "poolside/laguna-xs-2.1"),
        ("cloudflare_ai", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
    ]


def test_director_content_drafting_uses_content_route_not_director_synthesis():
    task = classify_ai_workload(
        "structured_json",
        caller="content_drafting",
        prompt="Draft a brand caption using only supplied Knowledge Base material.",
        max_tokens=1000,
    )
    assert task == "content_generation"
    assert _models(task) == [
        ("nvidia_nim", "poolside/laguna-xs-2.1"),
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
        "nvidia_nim", "nvidia/nemotron-3.5-super-vl-120b-a12b",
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
        ("nvidia_nim", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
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
    assert result.model == "nvidia/nemotron-3.5-super-vl-120b-a12b"
    assert selected == ["nvidia/nemotron-3.5-super-vl-120b-a12b"]


def test_operator_provider_verification_runs_real_gateway_paths_and_reports_provenance(monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace
    from api.routers.ai_config import run_ai_provider_verification

    calls = []

    def result(provider, model, correlation_id, attempted):
        receipt = SimpleNamespace(
            usage=SimpleNamespace(
                prompt_tokens=120,
                completion_tokens=24,
                total_tokens=144,
                cost=None,
            )
        )
        return SimpleNamespace(
            ok=True,
            provider=provider,
            model=model,
            latency_ms=321.4,
            finish_reason="stop",
            request_id=correlation_id,
            attempted=attempted,
            ai_receipt=receipt,
            data={"verified": True},
            reason="",
        )

    class FakeGateway:
        def complete_structured(self, prompt, **kwargs):
            calls.append(("routine", kwargs["caller"], kwargs["workspace_id"], kwargs["max_tokens"]))
            return result(
                "nvidia_nim",
                "poolside/laguna-xs-2.1",
                kwargs["correlation_id"],
                ["nvidia_nim:poolside/laguna-xs-2.1"],
            )

        async def complete_async_structured(self, prompt, **kwargs):
            calls.append(("director", kwargs["caller"], kwargs["workspace_id"], kwargs["max_tokens"]))
            return result(
                "nvidia_nim",
                "nvidia/nemotron-3.5-super-vl-120b-a12b",
                kwargs["correlation_id"],
                ["nvidia_nim:nvidia/nemotron-3.5-super-vl-120b-a12b"],
            )

    monkeypatch.setattr("ai.gateway.get_llm_gateway", lambda: FakeGateway())
    response = asyncio.run(
        run_ai_provider_verification(
            ctx=SimpleNamespace(workspace_id="ws-verification-test")
        )
    )
    payload = json.loads(response.body)

    assert payload["ok"] is True
    assert payload["status"] == "passed"
    assert payload["execution_authority"] == "none"
    assert payload["side_effects"] == "none"
    assert payload["checks"]["routine_email_classification"]["status"] == "primary_verified"
    assert payload["checks"]["director_synthesis"]["status"] == "primary_verified"
    assert payload["checks"]["routine_email_classification"]["actual"]["model"] == "poolside/laguna-xs-2.1"
    assert payload["checks"]["director_synthesis"]["actual"]["model"] == "nvidia/nemotron-3.5-super-vl-120b-a12b"
    assert payload["checks"]["routine_email_classification"]["usage"]["total_tokens"] == 144
    assert set(calls) == {
        ("routine", "email_triage", "ws-verification-test", 180),
        ("director", "director", "ws-verification-test", 1400),
    }


def test_operator_provider_verification_marks_cloudflare_as_fallback(monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace
    from api.routers.ai_config import run_ai_provider_verification

    class FakeGateway:
        def complete_structured(self, prompt, **kwargs):
            return SimpleNamespace(
                ok=True,
                provider="cloudflare_ai",
                model="@cf/meta/llama-3.1-8b-instruct-fp8-fast",
                latency_ms=500.0,
                finish_reason="stop",
                request_id=kwargs["correlation_id"],
                attempted=[
                    "nvidia_nim:poolside/laguna-xs-2.1",
                    "cloudflare_ai:@cf/meta/llama-3.1-8b-instruct-fp8-fast",
                ],
                ai_receipt=None,
                data={"verified": True},
                reason="",
            )

        async def complete_async_structured(self, prompt, **kwargs):
            return SimpleNamespace(
                ok=True,
                provider="nvidia_nim",
                model="nvidia/nemotron-3.5-super-vl-120b-a12b",
                latency_ms=900.0,
                finish_reason="stop",
                request_id=kwargs["correlation_id"],
                attempted=["nvidia_nim:nvidia/nemotron-3.5-super-vl-120b-a12b"],
                ai_receipt=None,
                data={"verified": True},
                reason="",
            )

    monkeypatch.setattr("ai.gateway.get_llm_gateway", lambda: FakeGateway())
    response = asyncio.run(
        run_ai_provider_verification(
            ctx=SimpleNamespace(workspace_id="ws-verification-test")
        )
    )
    payload = json.loads(response.body)

    assert payload["status"] == "partial"
    assert payload["checks"]["routine_email_classification"]["status"] == "fallback_used"
    assert payload["checks"]["routine_email_classification"]["attempted_routes"] == [
        "nvidia_nim:poolside/laguna-xs-2.1",
        "cloudflare_ai:@cf/meta/llama-3.1-8b-instruct-fp8-fast",
    ]
    assert payload["checks"]["director_synthesis"]["status"] == "primary_verified"


def test_operator_provider_verification_bounds_slow_provider_and_preserves_other_check(monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace
    import api.routers.ai_config as ai_config

    monkeypatch.setattr(ai_config, "AI_PROVIDER_VERIFICATION_CHECK_TIMEOUT_SECONDS", 0.02)

    class FakeGateway:
        def complete_structured(self, prompt, **kwargs):
            return SimpleNamespace(
                ok=True,
                provider="nvidia_nim",
                model="poolside/laguna-xs-2.1",
                latency_ms=150.0,
                finish_reason="stop",
                request_id=kwargs["correlation_id"],
                attempted=["nvidia_nim:poolside/laguna-xs-2.1"],
                ai_receipt=None,
                data={"category": "FYI"},
                reason="",
            )

        async def complete_async_structured(self, prompt, **kwargs):
            return SimpleNamespace(
                ok=True,
                provider="nvidia_nim",
                model="nvidia/nemotron-3.5-super-vl-120b-a12b",
                latency_ms=10.0,
                finish_reason="stop",
                request_id=kwargs["correlation_id"],
                attempted=["nvidia_nim:nvidia/nemotron-3.5-super-vl-120b-a12b"],
                ai_receipt=None,
                data={"executive_assessment": "stable"},
                reason="",
            )

    gateway = FakeGateway()

    async def slow_async_wrap(fn, *args, **kwargs):
        if getattr(fn, "__name__", "") == "complete_structured":
            await asyncio.sleep(0.15)
        return fn(*args, **kwargs)

    monkeypatch.setattr(ai_config, "_async_wrap", slow_async_wrap)
    monkeypatch.setattr("ai.gateway.get_llm_gateway", lambda: gateway)
    async def run_check():
        loop = asyncio.get_running_loop()
        started = loop.time()
        response = await ai_config.run_ai_provider_verification(
            ctx=SimpleNamespace(workspace_id="ws-verification-test")
        )
        return response, loop.time() - started

    response, elapsed = asyncio.run(run_check())
    payload = json.loads(response.body)

    assert elapsed < 0.12
    assert payload["status"] == "partial"
    assert payload["checks"]["routine_email_classification"]["status"] == "failed"
    assert payload["checks"]["routine_email_classification"]["error_code"] == (
        "gateway_exception:TimeoutError"
    )
    assert payload["checks"]["director_synthesis"]["status"] == "primary_verified"


def test_director_structured_output_falls_back_to_laguna_before_cloudflare(monkeypatch):
    from types import SimpleNamespace
    from ai.gateway import LLMGateway

    attempted_models = []

    class FakeAdapter:
        def __init__(self, model):
            self.model = model

        def analyze(self, **kwargs):
            attempted_models.append(self.model)
            if self.model == "nvidia/nemotron-3.5-super-vl-120b-a12b":
                return SimpleNamespace(
                    status="succeeded",
                    provider="nvidia_nim",
                    model=self.model,
                    raw_output='{"ok":',
                    structured_output=None,
                    usage=None,
                    correlation_id=kwargs["correlation_id"],
                    request_fingerprint="director-truncated-primary",
                    finish_reason="length",
                    error=None,
                )
            return SimpleNamespace(
                status="succeeded",
                provider="nvidia_nim",
                model=self.model,
                raw_output='{"ok":true}',
                structured_output={"ok": True},
                usage=None,
                correlation_id=kwargs["correlation_id"],
                request_fingerprint="director-laguna-fallback",
                finish_reason="stop",
                error=None,
            )

        def close(self):
            pass

    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "nvapi-test")
    monkeypatch.setattr(
        "services.connectors.ai_registry.create_ai_provider_adapter",
        lambda provider, **kwargs: FakeAdapter(kwargs["model"]),
    )

    result = LLMGateway().complete(
        "Assess this bounded Director task and return the required JSON.",
        caller="director",
        capability="structured_json",
        max_tokens=256,
        required_keys=["ok"],
        response_schema={
            "type": "object",
            "required": ["ok"],
            "properties": {"ok": {"type": "boolean"}},
            "additionalProperties": False,
        },
    )

    assert result.ok is True
    assert result.provider == "nvidia_nim"
    assert result.model == "poolside/laguna-xs-2.1"
    assert result.data == {"ok": True}
    assert attempted_models == [
        "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "poolside/laguna-xs-2.1",
    ]
    assert result.attempted == [
        "nvidia_nim:nvidia/nemotron-3.5-super-vl-120b-a12b",
        "nvidia_nim:poolside/laguna-xs-2.1",
    ]
