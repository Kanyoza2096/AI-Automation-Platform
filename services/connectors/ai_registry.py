"""Explicit registry for AI interpretation providers."""
from __future__ import annotations
from typing import Any


def create_ai_provider_adapter(provider: str, **kwargs: Any):
    """Instantiate a provider adapter by its policy name."""
    name = str(provider or "").strip().lower()
    if name == "cloudflare_ai":
        from services.connectors.cloudflare_ai_adapter import CloudflareAIAdapter
        return CloudflareAIAdapter(**kwargs)
    if name == "openrouter":
        from services.connectors.openrouter_ai_adapter import OpenRouterAIAdapter
        return OpenRouterAIAdapter(**kwargs)
    if name == "gemini":
        # Retained for explicit legacy callers; the central routing policy no
        # longer selects Gemini for any workload.
        from services.connectors.gemini_ai_adapter import GeminiAIAdapter
        return GeminiAIAdapter(**kwargs)
    raise ValueError(
        f"unsupported AI provider {name!r}; "
        f"supported: {', '.join(supported_ai_providers())}"
    )


def supported_ai_providers() -> tuple[str, ...]:
    return ("cloudflare_ai", "openrouter", "gemini")
