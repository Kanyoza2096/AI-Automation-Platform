"""Director tenant/workspace boundary over the canonical isolation service.

The boundary is fail-closed: a verified tenant context, a concrete workspace,
and an existing resource binding are all required. Platform-admin or legacy
unclassified scopes are not a bypass.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from services.v82_tenant_workspace_isolation import (
    IsolationBinding,
    IsolationViolation,
    TenantWorkspaceIsolation,
)


class TenantBoundaryError(ValueError):
    pass


@dataclass(frozen=True)
class TenantContext:
    tenant_id: str
    workspace_id: str
    actor_id: str
    identity_verified: bool
    platform_admin: bool = False

    def __post_init__(self) -> None:
        for name in ("tenant_id", "workspace_id", "actor_id"):
            value = str(getattr(self, name) or "").strip()
            if not value:
                raise TenantBoundaryError(f"tenant_context_{name}_required")
            object.__setattr__(self, name, value)
        if not isinstance(self.identity_verified, bool):
            raise TenantBoundaryError("tenant_context_identity_flag_invalid")
        if self.workspace_id.lower() in {"platform", "unbound", "legacy_unclassified"}:
            raise TenantBoundaryError("tenant_context_workspace_unbound")

    def assert_usable(self) -> None:
        if not self.identity_verified:
            raise TenantBoundaryError("tenant_identity_not_verified")
        if self.platform_admin:
            raise TenantBoundaryError("platform_admin_is_not_a_tenant_bypass")


class DirectorTenantBoundary:
    def __init__(self, isolation: TenantWorkspaceIsolation | None = None) -> None:
        self.isolation = isolation or TenantWorkspaceIsolation()

    def bind(
        self,
        context: TenantContext,
        *,
        resource_type: str,
        resource_id: str,
    ) -> IsolationBinding:
        context.assert_usable()
        try:
            return self.isolation.bind(
                resource_type,
                resource_id,
                context.tenant_id,
                context.workspace_id,
            )
        except IsolationViolation as exc:
            raise TenantBoundaryError(str(exc)) from exc

    def authorize(
        self,
        context: TenantContext,
        *,
        resource_type: str,
        resource_id: str,
    ) -> IsolationBinding:
        context.assert_usable()
        try:
            return self.isolation.assert_access(
                resource_type,
                resource_id,
                context.tenant_id,
                context.workspace_id,
            )
        except IsolationViolation as exc:
            raise TenantBoundaryError(str(exc)) from exc

    def visible_resources(
        self,
        context: TenantContext,
        *,
        resource_type: str,
        resource_ids: Iterable[str],
    ) -> tuple[str, ...]:
        visible: list[str] = []
        for resource_id in resource_ids:
            try:
                self.authorize(
                    context,
                    resource_type=resource_type,
                    resource_id=str(resource_id),
                )
            except TenantBoundaryError:
                continue
            visible.append(str(resource_id))
        return tuple(visible)

    def assert_mission_scope(
        self,
        context: TenantContext,
        mission: Any,
    ) -> None:
        context.assert_usable()
        workspace_id = str(getattr(mission, "workspace_id", "") or "").strip()
        if not workspace_id:
            raise TenantBoundaryError("mission_workspace_missing")
        if workspace_id != context.workspace_id:
            raise TenantBoundaryError("mission_workspace_mismatch")


__all__ = [
    "DirectorTenantBoundary",
    "TenantBoundaryError",
    "TenantContext",
]
