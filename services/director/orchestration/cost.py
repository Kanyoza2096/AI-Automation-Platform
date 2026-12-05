"""Read-only mission cost projection.

Estimates token and provider-call cost from the canonical mission snapshot.
This module does not record usage, mutate budgets, retry calls, or grant
execution authority.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .state_machine import MissionRuntimeSnapshot

def _is_finite_non_negative_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value)) and value >= 0
    except (OverflowError, TypeError, ValueError):
        return False


DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_OUTPUT_RATIO = 0.25


@dataclass(frozen=True)
class ModelPrice:
    input_per_million_usd: float
    output_per_million_usd: float
    cached_input_per_million_usd: float | None = None
    reasoning_per_million_usd: float | None = None

    def __post_init__(self) -> None:
        for name in ("input_per_million_usd", "output_per_million_usd"):
            value = getattr(self, name)
            if not _is_finite_non_negative_number(value):
                raise ValueError(f"{name}_must_be_finite_non_negative_number")
        for name in (
            "cached_input_per_million_usd",
            "reasoning_per_million_usd",
        ):
            value = getattr(self, name)
            if value is not None and not _is_finite_non_negative_number(value):
                raise ValueError(f"{name}_must_be_finite_non_negative_number")


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0

    def __post_init__(self) -> None:
        for name in (
            "input_tokens",
            "output_tokens",
            "cached_tokens",
            "reasoning_tokens",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name}_must_be_non_negative_integer")
        if self.cached_tokens > self.input_tokens:
            raise ValueError("cached_tokens_must_not_exceed_input_tokens")
        if self.reasoning_tokens > self.output_tokens:
            raise ValueError("reasoning_tokens_must_not_exceed_output_tokens")

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "reasoning_tokens": self.reasoning_tokens,
        }


# Approximate list prices for visibility only. Override via the prices argument
# or verify against current provider pricing before using for billing.
DEFAULT_MODEL_PRICES: dict[str, ModelPrice] = {
    "gpt-4o": ModelPrice(2.50, 10.00),
    "gpt-4o-mini": ModelPrice(0.15, 0.60),
    "gpt-4.1": ModelPrice(2.00, 8.00),
    "gpt-4.1-mini": ModelPrice(0.40, 1.60),
    "claude-3-5-sonnet": ModelPrice(3.00, 15.00),
    "claude-3-5-haiku": ModelPrice(0.80, 4.00),
    "gemini-1.5-pro": ModelPrice(1.25, 5.00),
    "gemini-1.5-flash": ModelPrice(0.075, 0.30),
}


@dataclass(frozen=True)
class AgentCost:
    agent_id: str
    task_id: str
    engine_id: str
    capability: str
    usage_tokens: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    reasoning_tokens: int
    estimated_cost_usd: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "task_id": self.task_id,
            "engine_id": self.engine_id,
            "capability": self.capability,
            "usage_tokens": self.usage_tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
        }


@dataclass(frozen=True)
class AttributedCost:
    key: str
    usage_tokens: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    reasoning_tokens: int
    estimated_cost_usd: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "usage_tokens": self.usage_tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
        }


@dataclass(frozen=True)
class DispatchBudget:
    dispatch_permitted: bool
    headroom_sufficient: bool
    warning: bool
    estimated_tokens: int
    estimated_provider_calls: int
    estimated_cost_usd: float
    remaining_tokens_before: int | None
    remaining_tokens_after: int | None
    remaining_provider_calls_before: int | None
    remaining_provider_calls_after: int | None
    remaining_cost_usd_before: float | None
    remaining_cost_usd_after: float | None
    reason_codes: tuple[str, ...]
    warning_reason_codes: tuple[str, ...]
    read_only: bool = True
    automatic_retry_permitted: bool = False
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "dispatch_permitted": bool(self.dispatch_permitted),
            "headroom_sufficient": bool(self.headroom_sufficient),
            "warning": bool(self.warning),
            "estimated_tokens": int(self.estimated_tokens),
            "estimated_provider_calls": int(self.estimated_provider_calls),
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "remaining_tokens_before": self.remaining_tokens_before,
            "remaining_tokens_after": self.remaining_tokens_after,
            "remaining_provider_calls_before": self.remaining_provider_calls_before,
            "remaining_provider_calls_after": self.remaining_provider_calls_after,
            "remaining_cost_usd_before": (
                round(self.remaining_cost_usd_before, 6)
                if self.remaining_cost_usd_before is not None
                else None
            ),
            "remaining_cost_usd_after": (
                round(self.remaining_cost_usd_after, 6)
                if self.remaining_cost_usd_after is not None
                else None
            ),
            "reason_codes": list(self.reason_codes),
            "warning_reason_codes": list(self.warning_reason_codes),
            "read_only": True,
            "automatic_retry_permitted": False,
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class CostProjection:
    mission_id: str
    workspace_id: str | None
    mission_version: int
    model: str
    price: ModelPrice
    tokens_used: int
    provider_calls: int
    estimated_input_tokens: int
    estimated_output_tokens: int
    cached_tokens: int
    reasoning_tokens: int
    estimated_cached_cost_usd: float
    estimated_reasoning_cost_usd: float
    token_breakdown_source: str
    estimated_cost_usd: float
    cost_source: str
    per_agent: tuple[AgentCost, ...]
    per_engine: tuple[AttributedCost, ...]
    per_capability: tuple[AttributedCost, ...]
    budget: dict[str, Any]
    dispatch: DispatchBudget
    rationale: tuple[str, ...]
    read_only: bool = True
    automatic_retry_permitted: bool = False
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "workspace_id": self.workspace_id,
            "mission_version": int(self.mission_version),
            "model": self.model,
            "price": {
                "input_per_million_usd": self.price.input_per_million_usd,
                "output_per_million_usd": self.price.output_per_million_usd,
                "cached_input_per_million_usd": (
                    self.price.cached_input_per_million_usd
                ),
                "reasoning_per_million_usd": self.price.reasoning_per_million_usd,
            },
            "tokens_used": self.tokens_used,
            "provider_calls": self.provider_calls,
            "estimated_input_tokens": self.estimated_input_tokens,
            "estimated_output_tokens": self.estimated_output_tokens,
            "cached_tokens": self.cached_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "estimated_cached_cost_usd": round(
                self.estimated_cached_cost_usd, 6
            ),
            "estimated_reasoning_cost_usd": round(
                self.estimated_reasoning_cost_usd, 6
            ),
            "token_breakdown_source": self.token_breakdown_source,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "cost_source": self.cost_source,
            "per_agent": [item.to_dict() for item in self.per_agent],
            "per_engine": [item.to_dict() for item in self.per_engine],
            "per_capability": [item.to_dict() for item in self.per_capability],
            "budget": dict(self.budget),
            "dispatch": self.dispatch.to_dict(),
            "rationale": list(self.rationale),
            "read_only": True,
            "automatic_retry_permitted": False,
            "execution_authority_granted": False,
        }


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _optional_non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _estimate_token_usage(tokens: int, output_ratio: float) -> TokenUsage:
    output_tokens = int(round(tokens * output_ratio))
    return TokenUsage(input_tokens=tokens - output_tokens, output_tokens=output_tokens)


def _token_usage_from_mapping(
    source: Mapping[str, Any], *, tokens_used: int, output_ratio: float
) -> tuple[TokenUsage, str]:
    input_tokens = _non_negative_int(source.get("input_tokens"))
    output_tokens = _non_negative_int(source.get("output_tokens"))
    cached_tokens = _non_negative_int(source.get("cached_tokens"))
    reasoning_tokens = _non_negative_int(source.get("reasoning_tokens"))
    if input_tokens + output_tokens != tokens_used:
        return _estimate_token_usage(tokens_used, output_ratio), "estimated"
    cached_tokens = min(cached_tokens, input_tokens)
    reasoning_tokens = min(reasoning_tokens, output_tokens)
    source_name = "recorded" if input_tokens or output_tokens else "estimated"
    return (
        TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            reasoning_tokens=reasoning_tokens,
        ),
        source_name,
    )


def _cached_input_price(price: ModelPrice) -> float:
    if price.cached_input_per_million_usd is None:
        return price.input_per_million_usd
    return price.cached_input_per_million_usd


def _reasoning_price(price: ModelPrice) -> float:
    if price.reasoning_per_million_usd is None:
        return price.output_per_million_usd
    return price.reasoning_per_million_usd


def _cost_for_usage(usage: TokenUsage, price: ModelPrice) -> float:
    billable_input = usage.input_tokens - usage.cached_tokens
    billable_output = usage.output_tokens - usage.reasoning_tokens
    return (
        billable_input * price.input_per_million_usd
        + usage.cached_tokens * _cached_input_price(price)
        + billable_output * price.output_per_million_usd
        + usage.reasoning_tokens * _reasoning_price(price)
    ) / 1_000_000


def _cached_cost_for_usage(usage: TokenUsage, price: ModelPrice) -> float:
    return usage.cached_tokens * _cached_input_price(price) / 1_000_000


def _reasoning_cost_for_usage(usage: TokenUsage, price: ModelPrice) -> float:
    return usage.reasoning_tokens * _reasoning_price(price) / 1_000_000


def _aggregate_attributed(
    per_agent: list[AgentCost], key_name: str
) -> tuple[AttributedCost, ...]:
    groups: dict[str, dict[str, Any]] = {}
    for item in per_agent:
        key = getattr(item, key_name) or "unattributed"
        group = groups.setdefault(
            key,
            {
                "usage_tokens": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "reasoning_tokens": 0,
                "estimated_cost_usd": 0.0,
            },
        )
        group["usage_tokens"] += item.usage_tokens
        group["input_tokens"] += item.input_tokens
        group["output_tokens"] += item.output_tokens
        group["cached_tokens"] += item.cached_tokens
        group["reasoning_tokens"] += item.reasoning_tokens
        group["estimated_cost_usd"] += item.estimated_cost_usd
    return tuple(
        AttributedCost(key=key, **values) for key, values in sorted(groups.items())
    )


def _assess_dispatch_budget(
    *,
    budget: Mapping[str, Any],
    price: ModelPrice,
    output_ratio: float,
    estimated_tokens: int,
    estimated_provider_calls: int,
    estimated_cost_usd: float,
    current_cost_usd: float,
    configured_max_cost: float | None,
    status: str,
) -> DispatchBudget:
    if estimated_cost_usd <= 0 and estimated_tokens > 0:
        estimated_cost_usd = _cost_for_usage(
            _estimate_token_usage(estimated_tokens, output_ratio), price
        )
    tokens_used = _non_negative_int(budget.get("tokens_used"))
    provider_calls = _non_negative_int(budget.get("provider_calls"))
    if not _is_finite_non_negative_number(current_cost_usd):
        raise ValueError("mission_recorded_cost_invalid")
    current_cost = float(current_cost_usd)
    max_tokens = _optional_non_negative_int(budget.get("max_tokens"))
    max_calls = _optional_non_negative_int(budget.get("max_provider_calls"))
    if configured_max_cost is not None and not _is_finite_non_negative_number(
        configured_max_cost
    ):
        raise ValueError("mission_cost_ceiling_invalid")
    max_cost = (
        float(configured_max_cost) if configured_max_cost is not None else None
    )

    remaining_tokens_before = (
        max_tokens - tokens_used if max_tokens is not None else None
    )
    remaining_calls_before = (
        max_calls - provider_calls if max_calls is not None else None
    )
    remaining_cost_before = (
        max_cost - current_cost if max_cost is not None else None
    )
    remaining_tokens_after = (
        remaining_tokens_before - estimated_tokens
        if remaining_tokens_before is not None
        else None
    )
    remaining_calls_after = (
        remaining_calls_before - estimated_provider_calls
        if remaining_calls_before is not None
        else None
    )
    remaining_cost_after = (
        remaining_cost_before - estimated_cost_usd
        if remaining_cost_before is not None
        else None
    )

    reasons: list[str] = []
    if status not in {"admitted", "queued", "running"}:
        reasons.append("mission_not_accepting_provider_calls")
    if budget.get("exhausted"):
        reasons.append("mission_budget_exhausted")
    if max_tokens is not None:
        if tokens_used >= max_tokens:
            reasons.append("mission_token_budget_exhausted")
        elif tokens_used + estimated_tokens > max_tokens:
            reasons.append("mission_token_budget_would_be_exceeded")
    if max_calls is not None:
        if provider_calls >= max_calls:
            reasons.append("mission_provider_call_budget_exhausted")
        elif provider_calls + estimated_provider_calls > max_calls:
            reasons.append("mission_provider_call_budget_would_be_exceeded")
    if max_cost is not None:
        if current_cost >= max_cost:
            reasons.append("mission_cost_budget_exhausted")
        elif current_cost + estimated_cost_usd > max_cost:
            reasons.append("mission_cost_budget_would_be_exceeded")

    warnings: list[str] = []
    if not reasons:
        if max_tokens and (tokens_used + estimated_tokens) / max_tokens >= 0.8:
            warnings.append("token_headroom_low")
        if max_calls and (provider_calls + estimated_provider_calls) / max_calls >= 0.8:
            warnings.append("provider_call_headroom_low")
        if max_cost and (current_cost + estimated_cost_usd) / max_cost >= 0.8:
            warnings.append("cost_headroom_low")

    permitted = not reasons
    return DispatchBudget(
        dispatch_permitted=permitted,
        headroom_sufficient=permitted,
        warning=bool(warnings),
        estimated_tokens=estimated_tokens,
        estimated_provider_calls=estimated_provider_calls,
        estimated_cost_usd=estimated_cost_usd,
        remaining_tokens_before=remaining_tokens_before,
        remaining_tokens_after=remaining_tokens_after,
        remaining_provider_calls_before=remaining_calls_before,
        remaining_provider_calls_after=remaining_calls_after,
        remaining_cost_usd_before=remaining_cost_before,
        remaining_cost_usd_after=remaining_cost_after,
        reason_codes=tuple(reasons),
        warning_reason_codes=tuple(warnings),
    )


def project_mission_cost(
    snapshot: MissionRuntimeSnapshot,
    *,
    model: str = DEFAULT_MODEL,
    prices: Mapping[str, ModelPrice] | None = None,
    max_cost_usd: float | None = None,
    output_ratio: float = DEFAULT_OUTPUT_RATIO,
    estimated_tokens: int = 0,
    estimated_provider_calls: int = 0,
    estimated_cost_usd: float = 0.0,
) -> CostProjection:
    """Estimate mission cost without mutating state or calling a provider."""
    if (
        isinstance(output_ratio, bool)
        or not isinstance(output_ratio, (int, float))
        or not math.isfinite(float(output_ratio))
    ):
        raise ValueError("output_ratio_must_be_finite_and_between_0_and_1")
    if not 0.0 <= output_ratio <= 1.0:
        raise ValueError("output_ratio_must_be_between_0_and_1")
    if max_cost_usd is not None and not _is_finite_non_negative_number(max_cost_usd):
        raise ValueError("max_cost_usd_must_be_finite_non_negative_number")
    if (
        isinstance(estimated_tokens, bool)
        or not isinstance(estimated_tokens, int)
        or estimated_tokens < 0
    ):
        raise ValueError("estimated_tokens_must_be_non_negative_integer")
    if (
        isinstance(estimated_provider_calls, bool)
        or not isinstance(estimated_provider_calls, int)
        or estimated_provider_calls < 0
    ):
        raise ValueError("estimated_provider_calls_must_be_non_negative_integer")
    if not _is_finite_non_negative_number(estimated_cost_usd):
        raise ValueError("estimated_cost_usd_must_be_finite_non_negative_number")
    model_name = _text(model) or DEFAULT_MODEL
    price = (prices or DEFAULT_MODEL_PRICES).get(model_name)
    if price is None:
        raise ValueError(f"model_price_unknown:{model_name}")

    state = _mapping(getattr(snapshot, "state_snapshot", None))
    budget = _mapping(state.get("budget"))
    mission_id = _text(getattr(snapshot, "mission_id", ""))
    version = getattr(snapshot, "version", -1)
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        version = -1
    if not mission_id or version < 0:
        raise ValueError("mission_identity_or_version_invalid")
    tokens_used = _non_negative_int(budget.get("tokens_used"))
    provider_calls = _non_negative_int(budget.get("provider_calls"))
    usage, token_breakdown_source = _token_usage_from_mapping(
        budget, tokens_used=tokens_used, output_ratio=output_ratio
    )

    recorded_cost = budget.get("cost_usd")
    if recorded_cost is not None:
        if not _is_finite_non_negative_number(recorded_cost):
            raise ValueError("mission_recorded_cost_invalid")
        estimated_cost = float(recorded_cost)
        cost_source = "recorded"
    else:
        estimated_cost = _cost_for_usage(usage, price)
        cost_source = "estimated"

    per_agent: list[AgentCost] = []
    for agent_id, agent in sorted(_mapping(state.get("agents")).items()):
        agent = _mapping(agent)
        contribution = _mapping(agent.get("contribution"))
        usage_tokens = _non_negative_int(contribution.get("usage_tokens"))
        agent_usage, _ = _token_usage_from_mapping(
            contribution, tokens_used=usage_tokens, output_ratio=output_ratio
        )
        per_agent.append(
            AgentCost(
                agent_id=_text(agent_id),
                task_id=_text(agent.get("task_id")),
                engine_id=_text(
                    agent.get("engine_id") or contribution.get("engine_id")
                ),
                capability=_text(
                    agent.get("capability") or contribution.get("capability")
                ),
                usage_tokens=usage_tokens,
                input_tokens=agent_usage.input_tokens,
                output_tokens=agent_usage.output_tokens,
                cached_tokens=agent_usage.cached_tokens,
                reasoning_tokens=agent_usage.reasoning_tokens,
                estimated_cost_usd=_cost_for_usage(agent_usage, price),
            )
        )
    per_engine = _aggregate_attributed(per_agent, "engine_id")
    per_capability = _aggregate_attributed(per_agent, "capability")

    max_tokens = _optional_non_negative_int(budget.get("max_tokens"))
    max_calls = _optional_non_negative_int(budget.get("max_provider_calls"))
    configured_max_cost = (
        max_cost_usd if max_cost_usd is not None else budget.get("max_cost_usd")
    )
    if configured_max_cost is not None and not _is_finite_non_negative_number(
        configured_max_cost
    ):
        raise ValueError("mission_cost_ceiling_invalid")

    remaining_tokens = max_tokens - tokens_used if max_tokens is not None else None
    remaining_calls = max_calls - provider_calls if max_calls is not None else None
    remaining_cost = (
        float(configured_max_cost) - estimated_cost
        if configured_max_cost is not None
        else None
    )

    exhausted = bool(budget.get("exhausted"))
    exhaustion_reason = _text(budget.get("exhaustion_reason"))
    if configured_max_cost is not None and estimated_cost >= float(configured_max_cost):
        exhausted = True
        exhaustion_reason = exhaustion_reason or "mission_cost_ceiling_reached"
    if isinstance(max_tokens, int) and tokens_used >= max_tokens:
        exhausted = True
        exhaustion_reason = exhaustion_reason or "mission_token_ceiling_reached"
    if isinstance(max_calls, int) and provider_calls >= max_calls:
        exhausted = True
        exhaustion_reason = exhaustion_reason or "mission_provider_call_ceiling_reached"

    dispatch = _assess_dispatch_budget(
        budget=budget,
        price=price,
        output_ratio=output_ratio,
        estimated_tokens=estimated_tokens,
        estimated_provider_calls=estimated_provider_calls,
        estimated_cost_usd=estimated_cost_usd,
        current_cost_usd=estimated_cost,
        configured_max_cost=configured_max_cost,
        status=_text(getattr(snapshot, "status", "")),
    )

    rationale = [
        f"model:{model_name}",
        f"cost_source:{cost_source}",
        f"token_breakdown:{token_breakdown_source}",
        f"output_ratio:{output_ratio}",
        (
            f"cost_ceiling:{configured_max_cost}"
            if configured_max_cost is not None
            else "cost_ceiling:not_configured"
        ),
        f"per_engine_attribution:{len(per_engine)}",
        f"per_capability_attribution:{len(per_capability)}",
        f"dispatch_permitted:{dispatch.dispatch_permitted}",
    ]
    if exhausted:
        rationale.extend(["budget_exhausted", f"exhaustion_reason:{exhaustion_reason}"])
    if dispatch.warning:
        rationale.extend(
            f"dispatch_warning:{code}" for code in dispatch.warning_reason_codes
        )

    return CostProjection(
        mission_id=mission_id,
        workspace_id=getattr(snapshot, "workspace_id", None),
        mission_version=version,
        model=model_name,
        price=price,
        tokens_used=tokens_used,
        provider_calls=provider_calls,
        estimated_input_tokens=usage.input_tokens,
        estimated_output_tokens=usage.output_tokens,
        cached_tokens=usage.cached_tokens,
        reasoning_tokens=usage.reasoning_tokens,
        estimated_cached_cost_usd=_cached_cost_for_usage(usage, price),
        estimated_reasoning_cost_usd=_reasoning_cost_for_usage(usage, price),
        token_breakdown_source=token_breakdown_source,
        estimated_cost_usd=estimated_cost,
        cost_source=cost_source,
        per_agent=tuple(per_agent),
        per_engine=per_engine,
        per_capability=per_capability,
        budget={
            "max_tokens": max_tokens,
            "max_provider_calls": max_calls,
            "max_cost_usd": configured_max_cost,
            "remaining_tokens": remaining_tokens,
            "remaining_provider_calls": remaining_calls,
            "remaining_cost_usd": (
                round(remaining_cost, 6) if remaining_cost is not None else None
            ),
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cached_tokens": usage.cached_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            "token_breakdown_source": token_breakdown_source,
            "exhausted": exhausted,
            "exhaustion_reason": exhaustion_reason or None,
        },
        dispatch=dispatch,
        rationale=tuple(rationale),
    )
