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

DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_OUTPUT_RATIO = 0.25


@dataclass(frozen=True)
class ModelPrice:
    input_per_million_usd: float
    output_per_million_usd: float

    def __post_init__(self) -> None:
        for name in ("input_per_million_usd", "output_per_million_usd"):
            value = getattr(self, name)
            try:
                valid = (
                    not isinstance(value, bool)
                    and isinstance(value, (int, float))
                    and math.isfinite(float(value))
                    and value >= 0
                )
            except (OverflowError, TypeError, ValueError):
                valid = False
            if not valid:
                raise ValueError(f"{name}_must_be_finite_non_negative_number")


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
    usage_tokens: int
    estimated_cost_usd: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "task_id": self.task_id,
            "usage_tokens": self.usage_tokens,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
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
    estimated_cost_usd: float
    cost_source: str
    per_agent: tuple[AgentCost, ...]
    budget: dict[str, Any]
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
            },
            "tokens_used": self.tokens_used,
            "provider_calls": self.provider_calls,
            "estimated_input_tokens": self.estimated_input_tokens,
            "estimated_output_tokens": self.estimated_output_tokens,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "cost_source": self.cost_source,
            "per_agent": [item.to_dict() for item in self.per_agent],
            "budget": dict(self.budget),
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


def _estimate_cost(
    tokens: int, price: ModelPrice, output_ratio: float
) -> tuple[int, int, float]:
    output_tokens = int(round(tokens * output_ratio))
    input_tokens = tokens - output_tokens
    cost = (
        (input_tokens / 1_000_000) * price.input_per_million_usd
        + (output_tokens / 1_000_000) * price.output_per_million_usd
    )
    return input_tokens, output_tokens, cost


def project_mission_cost(
    snapshot: MissionRuntimeSnapshot,
    *,
    model: str = DEFAULT_MODEL,
    prices: Mapping[str, ModelPrice] | None = None,
    max_cost_usd: float | None = None,
    output_ratio: float = DEFAULT_OUTPUT_RATIO,
) -> CostProjection:
    """Estimate mission cost without mutating state or calling a provider."""
    if (
        isinstance(output_ratio, bool)
        or not isinstance(output_ratio, (int, float))
        or not math.isfinite(float(output_ratio))
        or not 0.0 <= output_ratio <= 1.0
    ):
        raise ValueError("output_ratio_must_be_finite_and_between_0_and_1")
    if max_cost_usd is not None and (
        isinstance(max_cost_usd, bool)
        or not isinstance(max_cost_usd, (int, float))
        or not math.isfinite(float(max_cost_usd))
        or max_cost_usd < 0
    ):
        raise ValueError("max_cost_usd_must_be_finite_non_negative_number")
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

    recorded_cost = budget.get("cost_usd")
    if (
        recorded_cost is not None
        and not isinstance(recorded_cost, bool)
        and isinstance(recorded_cost, (int, float))
        and recorded_cost >= 0
    ):
        estimated_cost = float(recorded_cost)
        cost_source = "recorded"
        input_tokens = _non_negative_int(budget.get("input_tokens"))
        output_tokens = _non_negative_int(budget.get("output_tokens"))
        if input_tokens + output_tokens != tokens_used:
            input_tokens, output_tokens, _ = _estimate_cost(
                tokens_used, price, output_ratio
            )
    else:
        input_tokens, output_tokens, estimated_cost = _estimate_cost(
            tokens_used, price, output_ratio
        )
        cost_source = "estimated"

    per_agent: list[AgentCost] = []
    for agent_id, agent in sorted(_mapping(state.get("agents")).items()):
        agent = _mapping(agent)
        contribution = _mapping(agent.get("contribution"))
        usage_tokens = _non_negative_int(contribution.get("usage_tokens"))
        _, _, agent_cost = _estimate_cost(usage_tokens, price, output_ratio)
        per_agent.append(
            AgentCost(
                agent_id=_text(agent_id),
                task_id=_text(agent.get("task_id")),
                usage_tokens=usage_tokens,
                estimated_cost_usd=agent_cost,
            )
        )

    max_tokens = _optional_non_negative_int(budget.get("max_tokens"))
    max_calls = _optional_non_negative_int(budget.get("max_provider_calls"))
    configured_max_cost = max_cost_usd if max_cost_usd is not None else budget.get("max_cost_usd")
    if (
        isinstance(configured_max_cost, bool)
        or not isinstance(configured_max_cost, (int, float))
        or configured_max_cost < 0
    ):
        configured_max_cost = None

    remaining_tokens = (
        max_tokens - tokens_used if max_tokens is not None else None
    )
    remaining_calls = (
        max_calls - provider_calls if max_calls is not None else None
    )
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

    rationale = [
        f"model:{model_name}",
        f"cost_source:{cost_source}",
        f"output_ratio:{output_ratio}",
        (
            f"cost_ceiling:{configured_max_cost}"
            if configured_max_cost is not None
            else "cost_ceiling:not_configured"
        ),
    ]
    if exhausted:
        rationale.extend(["budget_exhausted", f"exhaustion_reason:{exhaustion_reason}"])

    return CostProjection(
        mission_id=mission_id,
        workspace_id=getattr(snapshot, "workspace_id", None),
        mission_version=version,
        model=model_name,
        price=price,
        tokens_used=tokens_used,
        provider_calls=provider_calls,
        estimated_input_tokens=input_tokens,
        estimated_output_tokens=output_tokens,
        estimated_cost_usd=estimated_cost,
        cost_source=cost_source,
        per_agent=tuple(per_agent),
        budget={
            "max_tokens": max_tokens,
            "max_provider_calls": max_calls,
            "max_cost_usd": configured_max_cost,
            "remaining_tokens": remaining_tokens,
            "remaining_provider_calls": remaining_calls,
            "remaining_cost_usd": (
                round(remaining_cost, 6) if remaining_cost is not None else None
            ),
            "exhausted": exhausted,
            "exhaustion_reason": exhaustion_reason or None,
        },
        rationale=tuple(rationale),
    )
