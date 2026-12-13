"""Workspace resource budgets, concurrency and rate limits.

The governor reserves bounded resources before a dispatch and releases them
when a task ends. It never executes work, retries automatically, or grants
authority. Budgets and windows are per workspace.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any


class ResourceGovernorError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResourceGovernorError(f"{name}_must_be_number")
    if value < 0:
        raise ResourceGovernorError(f"{name}_must_be_non_negative")
    return float(value)


@dataclass(frozen=True)
class ResourceLimits:
    workspace_id: str
    max_tokens: int = 200_000
    max_provider_calls: int = 500
    max_cost_usd: float = 10.0
    max_concurrent_tasks: int = 4
    window_seconds: int = 3600
    max_requests_per_minute: int = 60

    def __post_init__(self) -> None:
        if not str(self.workspace_id or "").strip():
            raise ResourceGovernorError("resource_workspace_id_required")
        for name in (
            "max_tokens",
            "max_provider_calls",
            "max_concurrent_tasks",
            "window_seconds",
            "max_requests_per_minute",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ResourceGovernorError(f"{name}_must_be_positive_integer")
        if _number(self.max_cost_usd, "max_cost_usd") <= 0:
            raise ResourceGovernorError("max_cost_usd_must_be_positive")


@dataclass(frozen=True)
class ResourceRequest:
    request_id: str
    workspace_id: str
    mission_id: str
    tokens: int = 0
    provider_calls: int = 0
    cost_usd: float = 0.0
    concurrency: int = 1

    def __post_init__(self) -> None:
        for name in ("request_id", "workspace_id", "mission_id"):
            if not str(getattr(self, name) or "").strip():
                raise ResourceGovernorError(f"resource_{name}_required")
        for name in ("tokens", "provider_calls", "concurrency"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ResourceGovernorError(f"resource_{name}_invalid")
        _number(self.cost_usd, "resource_cost_usd")


@dataclass(frozen=True)
class ResourceDecision:
    allowed: bool
    reason: str
    request_id: str
    remaining_tokens: int = 0
    remaining_provider_calls: int = 0
    remaining_cost_usd: float = 0.0
    remaining_concurrency: int = 0
    retry_after_seconds: int = 0
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "request_id": self.request_id,
            "remaining_tokens": self.remaining_tokens,
            "remaining_provider_calls": self.remaining_provider_calls,
            "remaining_cost_usd": round(self.remaining_cost_usd, 6),
            "remaining_concurrency": self.remaining_concurrency,
            "retry_after_seconds": self.retry_after_seconds,
            "execution_authority_granted": False,
        }


@dataclass
class _Window:
    started_at: datetime
    tokens: int = 0
    provider_calls: int = 0
    cost_usd: float = 0.0
    requests: int = 0
    concurrent: int = 0


@dataclass
class _WorkspaceState:
    limits: ResourceLimits
    window: _Window = field(default_factory=lambda: _Window(_now()))


class ResourceGovernor:
    def __init__(self) -> None:
        self._states: dict[str, _WorkspaceState] = {}
        self._reservations: dict[str, tuple[str, int]] = {}

    def configure(self, limits: ResourceLimits) -> None:
        self._states[limits.workspace_id] = _WorkspaceState(limits=limits)

    def _state(self, workspace_id: str) -> _WorkspaceState:
        state = self._states.get(str(workspace_id or "").strip())
        if state is None:
            raise ResourceGovernorError("resource_workspace_not_configured")
        return state

    def _roll(self, state: _WorkspaceState, now: datetime) -> None:
        if now - state.window.started_at >= timedelta(seconds=state.limits.window_seconds):
            state.window = _Window(now)
        elif now < state.window.started_at:
            state.window.started_at = now

    def reserve(
        self,
        request: ResourceRequest,
        *,
        now: datetime | None = None,
    ) -> ResourceDecision:
        state = self._state(request.workspace_id)
        current = now or _now()
        self._roll(state, current)
        window = state.window
        limits = state.limits
        if window.requests >= limits.max_requests_per_minute:
            return ResourceDecision(
                False,
                "resource_rate_limited",
                request.request_id,
                remaining_tokens=max(0, limits.max_tokens - window.tokens),
                remaining_provider_calls=max(0, limits.max_provider_calls - window.provider_calls),
                remaining_cost_usd=max(0.0, limits.max_cost_usd - window.cost_usd),
                remaining_concurrency=max(0, limits.max_concurrent_tasks - window.concurrent),
                retry_after_seconds=60,
            )
        if window.tokens + request.tokens > limits.max_tokens:
            return ResourceDecision(
                False,
                "resource_token_budget_exceeded",
                request.request_id,
                remaining_tokens=max(0, limits.max_tokens - window.tokens),
                remaining_provider_calls=max(0, limits.max_provider_calls - window.provider_calls),
                remaining_cost_usd=max(0.0, limits.max_cost_usd - window.cost_usd),
                remaining_concurrency=max(0, limits.max_concurrent_tasks - window.concurrent),
            )
        if window.provider_calls + request.provider_calls > limits.max_provider_calls:
            return ResourceDecision(
                False,
                "resource_provider_budget_exceeded",
                request.request_id,
                remaining_tokens=max(0, limits.max_tokens - window.tokens),
                remaining_provider_calls=max(0, limits.max_provider_calls - window.provider_calls),
                remaining_cost_usd=max(0.0, limits.max_cost_usd - window.cost_usd),
                remaining_concurrency=max(0, limits.max_concurrent_tasks - window.concurrent),
            )
        if window.cost_usd + request.cost_usd > limits.max_cost_usd + 1e-9:
            return ResourceDecision(
                False,
                "resource_cost_budget_exceeded",
                request.request_id,
                remaining_tokens=max(0, limits.max_tokens - window.tokens),
                remaining_provider_calls=max(0, limits.max_provider_calls - window.provider_calls),
                remaining_cost_usd=max(0.0, limits.max_cost_usd - window.cost_usd),
                remaining_concurrency=max(0, limits.max_concurrent_tasks - window.concurrent),
            )
        if window.concurrent + request.concurrency > limits.max_concurrent_tasks:
            return ResourceDecision(
                False,
                "resource_concurrency_exceeded",
                request.request_id,
                remaining_tokens=max(0, limits.max_tokens - window.tokens),
                remaining_provider_calls=max(0, limits.max_provider_calls - window.provider_calls),
                remaining_cost_usd=max(0.0, limits.max_cost_usd - window.cost_usd),
                remaining_concurrency=max(0, limits.max_concurrent_tasks - window.concurrent),
            )
        window.tokens += request.tokens
        window.provider_calls += request.provider_calls
        window.cost_usd += request.cost_usd
        window.concurrent += request.concurrency
        window.requests += 1
        self._reservations[request.request_id] = (request.workspace_id, request.concurrency)
        return ResourceDecision(
            True,
            "resource_reserved",
            request.request_id,
            remaining_tokens=limits.max_tokens - window.tokens,
            remaining_provider_calls=limits.max_provider_calls - window.provider_calls,
            remaining_cost_usd=limits.max_cost_usd - window.cost_usd,
            remaining_concurrency=limits.max_concurrent_tasks - window.concurrent,
        )

    def release(self, request_id: str) -> None:
        reservation = self._reservations.pop(str(request_id or "").strip(), None)
        if reservation is None:
            raise ResourceGovernorError("resource_reservation_not_found")
        workspace_id, concurrency = reservation
        state = self._state(workspace_id)
        state.window.concurrent = max(0, state.window.concurrent - concurrency)


__all__ = [
    "ResourceDecision",
    "ResourceGovernor",
    "ResourceGovernorError",
    "ResourceLimits",
    "ResourceRequest",
]
