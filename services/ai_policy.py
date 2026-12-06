"""KDO-owned AI provider routing policy.

NVIDIA NIM is the primary hosted inference provider. Laguna is preferred for
software-engineering callers; Nemotron is preferred for general reasoning and
all other workloads. Cloudflare Workers AI is the configured fallback. Provider
availability remains external; all outputs remain subject to KDO validation
and approval boundaries.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional


@dataclass(frozen=True)
class AIModelRoute:
    provider: str
    model: str


_NVIDIA_NEMOTRON = AIModelRoute("nvidia_nim", "nvidia/nemotron-3-ultra-550b-a55b")
_NVIDIA_LAGUNA = AIModelRoute("nvidia_nim", "poolside/laguna-xs-2.1")
_CLOUDFLARE_FAST = AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast")
_CLOUDFLARE_CONTENT = AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.3-70b-instruct-fp8-fast")

_SOFTWARE_ENGINEERING_CALLERS = frozenset({
    "code_intelligence",
    "engineering_worker",
    "software_engineering",
})

_SOFTWARE_ENGINEERING_ROUTES = (
    _NVIDIA_LAGUNA,
    _NVIDIA_NEMOTRON,
    _CLOUDFLARE_FAST,
)

DEFAULT_AI_POLICY: Mapping[str, tuple[AIModelRoute, ...]] = {
    "classification": (_NVIDIA_NEMOTRON, _CLOUDFLARE_FAST),
    "summarization": (_NVIDIA_NEMOTRON, _CLOUDFLARE_FAST),
    "interpretation": (_NVIDIA_NEMOTRON, _CLOUDFLARE_FAST),
    "content_generation": (_NVIDIA_NEMOTRON, _CLOUDFLARE_CONTENT),
    "structured_json": (_NVIDIA_NEMOTRON, _CLOUDFLARE_FAST),
    "chat": (_NVIDIA_NEMOTRON, _CLOUDFLARE_FAST),
    "software_engineering": _SOFTWARE_ENGINEERING_ROUTES,
}


def select_ai_route(task: str, caller: Optional[str] = None) -> tuple[AIModelRoute, ...]:
    """Return a workload-specific ordered provider chain."""
    normalized_caller = str(caller or "").strip().lower()
    if normalized_caller in _SOFTWARE_ENGINEERING_CALLERS:
        return _SOFTWARE_ENGINEERING_ROUTES
    try:
        return DEFAULT_AI_POLICY[task]
    except KeyError as exc:
        raise ValueError(f"no AI provider policy for task {task!r}") from exc
