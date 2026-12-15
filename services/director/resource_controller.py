"""Unified resource leases and accountable model routing.

A lease binds a workspace, mission and task to a bounded amount of tokens,
provider calls, cost and concurrency. A route records the provider/model
actually selected and its reason. Neither a lease nor a route grants execution
authority; the Action Kernel remains the execution boundary.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .resource_governor import (
    ResourceGovernor,
    ResourceGovernorError,
    ResourceLimits,
    ResourceRequest,
    ResourceReservation,
)


class ResourceControllerError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _text(value: Any, name: str, *, limit: int = 128) -> str:
    value = str(value or "").strip()
    if not value:
        raise ResourceControllerError(f"{name}_required")
    if len(value) > limit:
        raise ResourceControllerError(f"{name}_too_long")
    return value


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ResourceControllerError(f"{name}_invalid")
    return float(value)


@dataclass(frozen=True)
class ResourceLease:
    lease_id: str
    workspace_id: str
    mission_id: str
    task_id: str
    tokens: int
    provider_calls: int
    cost_usd: float
    concurrency: int
    issued_at: datetime
    expires_at: datetime
    released: bool = False
    schema_version: str = "kdo.resource-lease.v1"

    def __post_init__(self) -> None:
        for name in ("lease_id", "workspace_id", "mission_id", "task_id"):
            _text(getattr(self, name), f"lease_{name}")
        for name in ("tokens", "provider_calls", "concurrency"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ResourceControllerError(f"lease_{name}_invalid")
        _number(self.cost_usd, "lease_cost_usd")
        if self.expires_at <= self.issued_at:
            raise ResourceControllerError("lease_expiry_invalid")

    def active(self, now: datetime) -> bool:
        return not self.released and now < self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "lease_id": self.lease_id,
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "tokens": self.tokens,
            "provider_calls": self.provider_calls,
            "cost_usd": round(self.cost_usd, 6),
            "concurrency": self.concurrency,
            "issued_at": self.issued_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "released": self.released,
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class ModelRoute:
    route_id: str
    lease_id: str
    workspace_id: str
    mission_id: str
    task_id: str
    provider: str
    model: str
    reason: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int
    fallback_from: str | None = None
    fallback_reason: str | None = None
    schema_version: str = "kdo.model-route.v1"

    def __post_init__(self) -> None:
        for name in ("route_id", "lease_id", "workspace_id", "mission_id", "task_id", "provider", "model", "reason"):
            _text(getattr(self, name), f"route_{name}")
        for name in ("input_tokens", "output_tokens", "latency_ms"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ResourceControllerError(f"route_{name}_invalid")
        _number(self.cost_usd, "route_cost_usd")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "route_id": self.route_id,
            "lease_id": self.lease_id,
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "provider": self.provider,
            "model": self.model,
            "reason": self.reason,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": round(self.cost_usd, 6),
            "latency_ms": self.latency_ms,
            "fallback_from": self.fallback_from,
            "fallback_reason": self.fallback_reason,
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class ResourceAdmission:
    allowed: bool
    reason: str
    lease: ResourceLease | None
    remaining_tokens: int = 0
    remaining_provider_calls: int = 0
    remaining_cost_usd: float = 0.0
    remaining_concurrency: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "lease": self.lease.to_dict() if self.lease else None,
            "remaining_tokens": self.remaining_tokens,
            "remaining_provider_calls": self.remaining_provider_calls,
            "remaining_cost_usd": round(self.remaining_cost_usd, 6),
            "remaining_concurrency": self.remaining_concurrency,
            "execution_authority_granted": False,
        }


class ResourceController:
    def __init__(
        self,
        *,
        lease_ttl_seconds: int = 300,
        governor: ResourceGovernor | None = None,
        now: Any = None,
        require_durable: bool = False,
    ) -> None:
        if isinstance(lease_ttl_seconds, bool) or not isinstance(lease_ttl_seconds, int):
            raise ResourceControllerError("lease_ttl_invalid")
        if not 1 <= lease_ttl_seconds <= 3600:
            raise ResourceControllerError("lease_ttl_invalid")
        self._ttl = timedelta(seconds=lease_ttl_seconds)
        try:
            self._governor = governor or ResourceGovernor(
                require_durable=require_durable
            )
        except ResourceGovernorError as exc:
            raise ResourceControllerError(str(exc)) from exc
        self.durable = self._governor.durable
        self._now = now or _now
        self._routes: list[ModelRoute] = []

    @staticmethod
    def _lease_from_reservation(reservation: ResourceReservation) -> ResourceLease:
        return ResourceLease(
            lease_id=reservation.request_id,
            workspace_id=reservation.workspace_id,
            mission_id=reservation.mission_id,
            task_id=reservation.task_id,
            tokens=reservation.tokens,
            provider_calls=reservation.provider_calls,
            cost_usd=reservation.cost_usd,
            concurrency=reservation.concurrency,
            issued_at=reservation.reserved_at,
            expires_at=reservation.expires_at,
            released=reservation.released_at is not None,
        )

    def configure(self, limits: ResourceLimits) -> None:
        self._governor.configure(limits, now=self._now())

    def admit(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        task_id: str,
        tokens: int,
        provider_calls: int,
        cost_usd: float,
        concurrency: int = 1,
    ) -> ResourceAdmission:
        workspace_id = _text(workspace_id, "resource_workspace_id")
        mission_id = _text(mission_id, "resource_mission_id")
        task_id = _text(task_id, "resource_task_id")
        issued_at = self._now()
        lease_id = "lease:" + hashlib.sha256(
            f"{workspace_id}:{mission_id}:{task_id}:{issued_at.isoformat()}".encode()
        ).hexdigest()[:32]
        try:
            decision = self._governor.reserve(
                ResourceRequest(
                    request_id=lease_id,
                    workspace_id=workspace_id,
                    mission_id=mission_id,
                    task_id=task_id,
                    tokens=tokens,
                    provider_calls=provider_calls,
                    cost_usd=cost_usd,
                    concurrency=concurrency,
                ),
                now=issued_at,
                reservation_ttl_seconds=int(self._ttl.total_seconds()),
            )
        except ResourceGovernorError as exc:
            return ResourceAdmission(False, str(exc), None)
        if not decision.allowed:
            return ResourceAdmission(
                False,
                decision.reason,
                None,
                decision.remaining_tokens,
                decision.remaining_provider_calls,
                decision.remaining_cost_usd,
                decision.remaining_concurrency,
            )
        lease = ResourceLease(
            lease_id=lease_id,
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            tokens=tokens,
            provider_calls=provider_calls,
            cost_usd=float(cost_usd),
            concurrency=concurrency,
            issued_at=issued_at,
            expires_at=issued_at + self._ttl,
        )
        return ResourceAdmission(
            True,
            "resource_lease_issued",
            lease,
            decision.remaining_tokens,
            decision.remaining_provider_calls,
            decision.remaining_cost_usd,
            decision.remaining_concurrency,
        )

    def validate(self, lease_id: str) -> ResourceLease:
        reservation = self._governor.reservation(_text(lease_id, "lease_id"))
        if reservation is None:
            raise ResourceControllerError("resource_lease_not_found")
        if reservation.released_at is not None:
            raise ResourceControllerError("resource_lease_released")
        if not reservation.active(self._now()):
            raise ResourceControllerError("resource_lease_expired")
        return self._lease_from_reservation(reservation)

    def release(self, lease_id: str) -> ResourceLease:
        lease = self.validate(lease_id)
        try:
            reservation = self._governor.release(
                lease.lease_id, now=self._now()
            )
        except ResourceGovernorError as exc:
            raise ResourceControllerError(str(exc)) from exc
        return self._lease_from_reservation(reservation)

    def record_route(
        self,
        *,
        lease_id: str,
        provider: str,
        model: str,
        reason: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
        latency_ms: int,
        fallback_from: str | None = None,
        fallback_reason: str | None = None,
    ) -> ModelRoute:
        lease = self.validate(lease_id)
        if input_tokens + output_tokens > lease.tokens:
            raise ResourceControllerError("route_tokens_exceed_lease")
        if cost_usd > lease.cost_usd + 1e-9:
            raise ResourceControllerError("route_cost_exceeds_lease")
        route = ModelRoute(
            route_id="route:" + hashlib.sha256(
                f"{lease.lease_id}:{provider}:{model}:{len(self._routes)}".encode()
            ).hexdigest()[:32],
            lease_id=lease.lease_id,
            workspace_id=lease.workspace_id,
            mission_id=lease.mission_id,
            task_id=lease.task_id,
            provider=provider,
            model=model,
            reason=reason,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=float(cost_usd),
            latency_ms=latency_ms,
            fallback_from=fallback_from,
            fallback_reason=fallback_reason,
        )
        self._routes.append(route)
        return route

    def routes_for(self, workspace_id: str, mission_id: str) -> tuple[ModelRoute, ...]:
        return tuple(
            route
            for route in self._routes
            if route.workspace_id == workspace_id and route.mission_id == mission_id
        )


__all__ = [
    "ModelRoute",
    "ResourceAdmission",
    "ResourceController",
    "ResourceControllerError",
    "ResourceLease",
]
