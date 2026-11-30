"""KDO-owned AI provider routing policy.

OpenRouter's free-model router is the preferred Gemini replacement for every
workload. Cloudflare Workers AI remains the deterministic fallback. Provider
availability and free-model capacity are external dependencies; all outputs
remain subject to KDO validation and approval gates.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class AIModelRoute:
    provider: str
    model: str


_OPENROUTER = AIModelRoute("openrouter", "openrouter/free")
DEFAULT_AI_POLICY: Mapping[str, tuple[AIModelRoute, ...]] = {
    "classification": (_OPENROUTER, AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast")),
    "summarization": (_OPENROUTER, AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast")),
    "interpretation": (_OPENROUTER, AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast")),
    "content_generation": (_OPENROUTER, AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.3-70b-instruct-fp8-fast")),
    "structured_json": (_OPENROUTER, AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast")),
    "chat": (_OPENROUTER, AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast")),
}


def select_ai_route(task: str) -> tuple[AIModelRoute, ...]:
    try:
        return DEFAULT_AI_POLICY[task]
    except KeyError as exc:
        raise ValueError(f"no AI provider policy for task {task!r}") from exc
