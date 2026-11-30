"""KDO-owned AI provider routing policy.

Provider selection is policy, not application/provider coupling.
Each task declares an ordered chain of routes. The AI fabric tries them
in order. The first response that passes the capability's validation wins.

Structured planning prefers the known-compatible Gemini 3.5 Flash-Lite route,
then Gemma 4 31B IT, then Cloudflare Llama 3.1 8B FP8. This avoids placing
two slower experimental/high-latency routes ahead of the lightweight primary.
Provider availability and quota remain account-dependent; every output is
still subject to downstream schema and required-key validation.

If a provider becomes unavailable, the AI fabric advances through the
configured chain. The gateway retains provider/model provenance.
"""

from __future__ import annotations
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class AIModelRoute:
    provider: str
    model: str


# Ordered fallback chains per task. First entry is the preferred provider;
# subsequent entries are fallbacks. Providers must be registered in
# services/connectors/ai_registry.py.
#
# Cloudflare Workers AI model IDs must use the active quantized variants.
DEFAULT_AI_POLICY: Mapping[str, tuple[AIModelRoute, ...]] = {
    "classification": (
        AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast"),
        AIModelRoute("gemini", "gemini-3.5-flash-lite"),
    ),
    "summarization": (
        AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast"),
        AIModelRoute("gemini", "gemini-3.5-flash-lite"),
    ),
    "interpretation": (
        AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast"),
        AIModelRoute("gemini", "gemini-3.5-flash-lite"),
    ),
    "content_generation": (
        AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
        AIModelRoute("gemini", "gemini-3.5-flash-lite"),
    ),
    "structured_json": (
        AIModelRoute("gemini", "gemini-3.5-flash-lite"),
        AIModelRoute("gemini", "gemma-4-31b-it"),
        AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast"),
    ),
    "chat": (
        AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast"),
        AIModelRoute("gemini", "gemini-3.5-flash-lite"),
    ),
}


def select_ai_route(task: str) -> tuple[AIModelRoute, ...]:
    """Return the ordered chain of routes for a task.

    Raises ValueError if the task is not in the policy. Callers should
    decide whether an unknown task is a hard error or a fallback to a
    default chain.
    """
    try:
        return DEFAULT_AI_POLICY[task]
    except KeyError as exc:
        raise ValueError(f"no AI provider policy for task {task!r}") from exc
