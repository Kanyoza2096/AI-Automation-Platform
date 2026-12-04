"""KDO-owned AI provider routing policy.

Cloudflare Workers AI is the primary inference provider for every workload.
OpenRouter's free-model router and Gemini are ordered fallbacks. Provider
availability and model capacity remain external dependencies; all outputs
remain subject to KDO validation and approval gates.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class AIModelRoute:
    provider: str
    model: str


_CLOUDFLARE_FAST = AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast")
_OPENROUTER = AIModelRoute("openrouter", "openrouter/free")
_GEMINI = AIModelRoute("gemini", "gemini-3.5-flash-lite")

# Every workload uses the same provider priority. Cloudflare model choice is
# capability-sensitive; other providers are only attempted after a failed,
# uncertain, or unavailable Cloudflare route.
DEFAULT_AI_POLICY: Mapping[str, tuple[AIModelRoute, ...]] = {
    "classification": (_CLOUDFLARE_FAST, _OPENROUTER, _GEMINI),
    "summarization": (_CLOUDFLARE_FAST, _OPENROUTER, _GEMINI),
    "interpretation": (_CLOUDFLARE_FAST, _OPENROUTER, _GEMINI),
    "content_generation": (
        AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
        _OPENROUTER,
        _GEMINI,
    ),
    "structured_json": (_CLOUDFLARE_FAST, _OPENROUTER, _GEMINI),
    "chat": (_CLOUDFLARE_FAST, _OPENROUTER, _GEMINI),
}


def select_ai_route(task: str) -> tuple[AIModelRoute, ...]:
    try:
        return DEFAULT_AI_POLICY[task]
    except KeyError as exc:
        raise ValueError(f"no AI provider policy for task {task!r}") from exc
