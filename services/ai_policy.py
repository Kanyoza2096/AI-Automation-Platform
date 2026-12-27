"""KDO-owned adaptive AI provider routing policy.

The AI Brain selects a model from workload intent and bounded complexity
signals. Routine classification and short structured work prefer Laguna;
complex synthesis and substantial generation prefer Nemotron. Cloudflare
Workers AI remains the cross-provider fallback. Routing is deterministic and
does not spend an LLM call to choose another LLM.

Provider outputs remain advisory evidence: KDO validation, authorization,
and Action Kernel boundaries are unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional


@dataclass(frozen=True)
class AIModelRoute:
    provider: str
    model: str


_NVIDIA_NEMOTRON = AIModelRoute("nvidia_nim", "nvidia/nemotron-3.5-super-vl-120b-a12b")
_NVIDIA_LAGUNA = AIModelRoute("nvidia_nim", "poolside/laguna-xs-2.1")
_CLOUDFLARE_FAST = AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.1-8b-instruct-fp8-fast")
_CLOUDFLARE_CONTENT = AIModelRoute("cloudflare_ai", "@cf/meta/llama-3.3-70b-instruct-fp8-fast")

_SOFTWARE_ENGINEERING_CALLERS = frozenset({
    "code_intelligence",
    "engineering_worker",
    "software_engineering",
})
_DIRECTOR_REASONING_CALLERS = frozenset({
    "director",
    "director_synthesis",
    "strategic_planning",
    "meta_engine",
    "council",
})

# Independent review is complex reasoning on a separately selected model route.
# The adapter records provider/model identity and rejects same-model reviews.
_VERIFICATION_REVIEW_CALLERS = frozenset({
    "verification_reviewer",
    "verification_reviewer_cloudflare",
})
_VERIFICATION_REVIEW_NVIDIA = (_NVIDIA_NEMOTRON, _CLOUDFLARE_CONTENT)
_VERIFICATION_REVIEW_CLOUDFLARE = (_CLOUDFLARE_CONTENT, _NVIDIA_NEMOTRON)

_CONTENT_DRAFTING_CALLERS = frozenset({"content_drafting"})

_ROUTINE_ROUTES = (
    _NVIDIA_LAGUNA,
    _CLOUDFLARE_FAST,
)
_CONTENT_ROUTES = (
    _NVIDIA_LAGUNA,
    _CLOUDFLARE_CONTENT,
)
_COMPLEX_REASONING_ROUTES = (
    _NVIDIA_NEMOTRON,
    _CLOUDFLARE_CONTENT,
)
_SOFTWARE_ENGINEERING_ROUTES = (
    _NVIDIA_LAGUNA,
    _NVIDIA_NEMOTRON,
    _CLOUDFLARE_FAST,
)
_COMPLEX_SOFTWARE_ENGINEERING_ROUTES = (
    _NVIDIA_NEMOTRON,
    _NVIDIA_LAGUNA,
    _CLOUDFLARE_CONTENT,
)

DEFAULT_AI_POLICY: Mapping[str, tuple[AIModelRoute, ...]] = {
    "classification": _ROUTINE_ROUTES,
    "email_triage": _ROUTINE_ROUTES,
    "summarization": _ROUTINE_ROUTES,
    "interpretation": _ROUTINE_ROUTES,
    "content_generation": _CONTENT_ROUTES,
    "structured_json": _ROUTINE_ROUTES,
    "chat": _ROUTINE_ROUTES,
    "software_engineering": _SOFTWARE_ENGINEERING_ROUTES,
    "software_engineering_complex": _COMPLEX_SOFTWARE_ENGINEERING_ROUTES,
    "director_synthesis": _COMPLEX_REASONING_ROUTES,
    "strategic_analysis": _COMPLEX_REASONING_ROUTES,
    "complex_reasoning": _COMPLEX_REASONING_ROUTES,
    "document_generation": _COMPLEX_REASONING_ROUTES,
    "independent_review": _VERIFICATION_REVIEW_NVIDIA,
    "independent_review_cloudflare": _VERIFICATION_REVIEW_CLOUDFLARE,
}


def classify_ai_workload(
    task: str,
    *,
    caller: Optional[str] = None,
    prompt: str = "",
    max_tokens: int = 1024,
) -> str:
    """Resolve a gateway capability into a bounded workload class.

    Caller intent wins over size heuristics: email triage stays routine and
    Director synthesis stays complex. For unlabelled work, large inputs paired
    with a substantial output budget are treated as complex. The thresholds
    are conservative policy defaults, not claims about semantic difficulty.
    """
    normalized_task = str(task or "").strip().lower()
    normalized_caller = str(caller or "").strip().lower()
    prompt_chars = len(prompt or "")
    try:
        output_budget = max(0, int(max_tokens))
    except (TypeError, ValueError):
        output_budget = 1024

    if normalized_caller == "email_triage":
        return "email_triage"

    if normalized_caller in _CONTENT_DRAFTING_CALLERS:
        return "content_generation"

    if normalized_caller == "verification_reviewer_cloudflare":
        return "independent_review_cloudflare"

    if normalized_caller in _VERIFICATION_REVIEW_CALLERS:
        return "independent_review"

    if normalized_caller in _DIRECTOR_REASONING_CALLERS:
        return "director_synthesis"

    if normalized_caller in _SOFTWARE_ENGINEERING_CALLERS or normalized_task == "software_engineering":
        if prompt_chars >= 8000 and output_budget >= 1800:
            return "software_engineering_complex"
        return "software_engineering"

    if normalized_task in {
        "director_synthesis",
        "strategic_analysis",
        "complex_reasoning",
        "document_generation",
        "software_engineering_complex",
    }:
        return normalized_task

    # Classification and structured extraction are deliberately routine by
    # default. A caller must explicitly identify a synthesis/analysis task to
    # unlock Nemotron; input length alone must not make routine triage premium.
    if normalized_task in {"classification", "email_triage", "structured_json"}:
        return normalized_task

    # Only otherwise-unlabelled work uses the prompt-size/output-budget signal.
    if prompt_chars >= 8000 and output_budget >= 1800:
        if normalized_task == "content_generation":
            return "document_generation"
        return "complex_reasoning"

    return normalized_task


def select_ai_route(task: str, caller: Optional[str] = None) -> tuple[AIModelRoute, ...]:
    """Return the ordered provider chain for a classified workload."""
    normalized_caller = str(caller or "").strip().lower()
    if normalized_caller in _SOFTWARE_ENGINEERING_CALLERS:
        return _SOFTWARE_ENGINEERING_ROUTES
    if normalized_caller == "verification_reviewer_cloudflare":
        return _VERIFICATION_REVIEW_CLOUDFLARE
    if normalized_caller in _VERIFICATION_REVIEW_CALLERS:
        return _VERIFICATION_REVIEW_NVIDIA
    if normalized_caller in _DIRECTOR_REASONING_CALLERS:
        return _COMPLEX_REASONING_ROUTES
    try:
        return DEFAULT_AI_POLICY[task]
    except KeyError as exc:
        raise ValueError(f"no AI provider policy for task {task!r}") from exc
