"""Route-aware deadline planning.

A wave budget that is smaller than the provider fallback chain turns a healthy
fallback into an ``outcome_unknown`` agent. That is the defect behind the
2026-12-17 mission: a 75s adapter timeout inside a 120s wave, against a chain
whose first attempt alone allows 90s.

This module makes the arithmetic explicit *before* dispatch. It never truncates
a timeout silently: if the chain does not fit the budget it reports
``within_budget=False`` and the caller must fail closed (extend the budget or
refuse the wave), rather than discovering the mismatch as an uncertainty.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

DEADLINE_SCHEMA = "kdo.director.deadline-plan.v1"

REASON_CHAIN_EXCEEDS_BUDGET = "route_chain_exceeds_budget"


class DeadlineContractError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _positive(value: Any, *, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise DeadlineContractError(f"{name}_invalid") from None
    if not math.isfinite(number) or number <= 0:
        raise DeadlineContractError(f"{name}_must_be_positive")
    return number


def _non_negative(value: Any, *, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise DeadlineContractError(f"{name}_invalid") from None
    if not math.isfinite(number) or number < 0:
        raise DeadlineContractError(f"{name}_must_be_non_negative")
    return number


@dataclass(frozen=True)
class RouteAttempt:
    provider: str
    timeout_seconds: float

    def __post_init__(self) -> None:
        provider = "" if self.provider is None else str(self.provider).strip()
        if not provider:
            raise DeadlineContractError("route_attempt_provider_required")
        object.__setattr__(self, "provider", provider[:64])
        object.__setattr__(self, "timeout_seconds", _positive(self.timeout_seconds, name="attempt_timeout"))


@dataclass(frozen=True)
class DeadlinePlan:
    attempts: tuple[RouteAttempt, ...]
    budget_seconds: float
    attempt_deadlines: tuple[float, ...]
    total_required_seconds: float
    within_budget: bool
    reason_codes: tuple[str, ...] = ()
    schema_version: str = DEADLINE_SCHEMA

    @property
    def headroom_seconds(self) -> float:
        return round(self.budget_seconds - self.total_required_seconds, 6)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "budget_seconds": self.budget_seconds,
            "total_required_seconds": self.total_required_seconds,
            "headroom_seconds": self.headroom_seconds,
            "within_budget": self.within_budget,
            "reason_codes": list(self.reason_codes),
            "attempts": [
                {
                    "provider": attempt.provider,
                    "timeout_seconds": attempt.timeout_seconds,
                    "cumulative_deadline_seconds": deadline,
                }
                for attempt, deadline in zip(self.attempts, self.attempt_deadlines)
            ],
        }


def plan_deadlines(
    attempts: Iterable[RouteAttempt],
    *,
    budget_seconds: float,
    safety_margin_seconds: float = 0.0,
) -> DeadlinePlan:
    """Compute cumulative deadlines for a provider chain against a budget."""

    ordered = tuple(attempts or ())
    if not ordered:
        raise DeadlineContractError("route_chain_empty")
    for attempt in ordered:
        if not isinstance(attempt, RouteAttempt):
            raise DeadlineContractError("route_attempt_invalid")

    budget = _positive(budget_seconds, name="budget_seconds")
    margin = _non_negative(safety_margin_seconds, name="safety_margin_seconds")

    cumulative: list[float] = []
    running = 0.0
    for attempt in ordered:
        running += attempt.timeout_seconds
        cumulative.append(round(running, 6))

    total = round(running + margin, 6)
    within = total <= budget

    return DeadlinePlan(
        attempts=ordered,
        budget_seconds=budget,
        attempt_deadlines=tuple(cumulative),
        total_required_seconds=total,
        within_budget=within,
        reason_codes=() if within else (REASON_CHAIN_EXCEEDS_BUDGET,),
    )


def plan_from_route(route: Mapping[str, Any], *, budget_seconds: float, safety_margin_seconds: float = 0.0) -> DeadlinePlan:
    """Build a plan from a provider-chain mapping.

    Accepts either ``{"attempts": [{"provider": ..., "timeout_seconds": ...}]}``
    or ``{"providers": ["gemini", ...], "timeouts_seconds": {...}}``.
    """

    if "attempts" in route:
        attempts = [
            RouteAttempt(provider=str(item.get("provider") or ""), timeout_seconds=item.get("timeout_seconds"))
            for item in route.get("attempts") or ()
            if isinstance(item, Mapping)
        ]
    else:
        timeouts = route.get("timeouts_seconds") or {}
        attempts = [
            RouteAttempt(provider=str(provider), timeout_seconds=timeouts.get(str(provider)))
            for provider in route.get("providers") or ()
        ]
    return plan_deadlines(attempts, budget_seconds=budget_seconds, safety_margin_seconds=safety_margin_seconds)
