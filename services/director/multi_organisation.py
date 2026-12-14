"""Multi-organisation platform boundary.

Tenants and workspaces are registered explicitly. Resource access is fenced by
the canonical tenant isolation service, budgets are independent per workspace,
and cross-tenant access requires an explicit, audited, expiring grant.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .resource_governor import (
    ResourceDecision,
    ResourceGovernor,
    ResourceLimits,
    ResourceRequest,
)
from .tenant_boundary import (
    DirectorTenantBoundary,
    IdentityAccessVerifier,
    TenantBoundaryError,
    TenantContext,
)
from services.v83_identity_access_hardening import IdentityAccessHardening


class MultiOrganisationError(ValueError):
    pass


class CrossTenantAccessDenied(PermissionError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _text(value: Any, name: str, *, limit: int = 128) -> str:
    value = str(value or "").strip()
    if not value:
        raise MultiOrganisationError(f"{name}_required")
    if len(value) > limit:
        raise MultiOrganisationError(f"{name}_too_long")
    return value


@dataclass(frozen=True)
class TenantWorkspace:
    tenant_id: str
    workspace_id: str
    policy_version: str
    enabled: bool = True

    def __post_init__(self) -> None:
        for name in ("tenant_id", "workspace_id", "policy_version"):
            _text(getattr(self, name), f"organisation_{name}")
        if not isinstance(self.enabled, bool):
            raise MultiOrganisationError("organisation_enabled_flag_invalid")


@dataclass(frozen=True)
class CrossTenantGrant:
    grant_id: str
    source_tenant_id: str
    source_workspace_id: str
    target_tenant_id: str
    target_workspace_id: str
    resource_type: str
    resource_id: str
    granted_by: str
    reason: str
    expires_at: datetime
    revoked: bool = False

    def __post_init__(self) -> None:
        for name in (
            "grant_id",
            "source_tenant_id",
            "source_workspace_id",
            "target_tenant_id",
            "target_workspace_id",
            "resource_type",
            "resource_id",
            "granted_by",
            "reason",
        ):
            _text(getattr(self, name), f"grant_{name}")

    def active(self, now: datetime) -> bool:
        return not self.revoked and now < self.expires_at


class MultiOrganisationPlatform:
    def __init__(
        self,
        *,
        boundary: DirectorTenantBoundary | None = None,
        governor: ResourceGovernor | None = None,
        now: Any = None,
        identity_authority: IdentityAccessHardening | None = None,
        require_durable: bool = False,
        resource_ledger: Any = None,
    ) -> None:
        self._now = now or _now
        if boundary is None:
            boundary = DirectorTenantBoundary(
                identity_verifier=IdentityAccessVerifier(
                    identity_authority or IdentityAccessHardening()
                ),
                now=self._now,
            )
        self._boundary = boundary
        self._require_durable = bool(require_durable)
        if self._require_durable:
            isolation = getattr(self._boundary, "isolation", None)
            if (
                identity_authority is None
                or getattr(identity_authority, "db_path", ":memory:") == ":memory:"
                or getattr(isolation, "db_path", ":memory:") == ":memory:"
                or getattr(isolation, "integrity_mode", "") != "hmac_sha256"
            ):
                raise MultiOrganisationError(
                    "durable_identity_and_isolation_authorities_required"
                )
        self._governor = governor or ResourceGovernor(
            resource_ledger, require_durable=require_durable
        )
        self._tenants: dict[tuple[str, str], TenantWorkspace] = {}
        self._grants: dict[str, CrossTenantGrant] = {}
        self._audit: list[dict[str, Any]] = []

    def register(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        policy_version: str,
        limits: ResourceLimits | None = None,
    ) -> TenantWorkspace:
        entry = TenantWorkspace(
            tenant_id=_text(tenant_id, "organisation_tenant_id"),
            workspace_id=_text(workspace_id, "organisation_workspace_id"),
            policy_version=_text(policy_version, "organisation_policy_version"),
        )
        key = (entry.tenant_id, entry.workspace_id)
        if key in self._tenants:
            raise MultiOrganisationError("tenant_workspace_already_registered")
        if any(
            existing.workspace_id == entry.workspace_id
            for existing in self._tenants.values()
        ):
            raise MultiOrganisationError("workspace_already_bound_to_another_tenant")
        self._tenants[key] = entry
        self._governor.configure(
            limits
            or ResourceLimits(workspace_id=entry.workspace_id)
        )
        self._audit.append(
            {
                "event": "organisation.registered",
                "tenant_id": entry.tenant_id,
                "workspace_id": entry.workspace_id,
                "policy_version": entry.policy_version,
            }
        )
        return entry

    def bind_resource(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        actor_id: str,
        principal_id: str,
        session_id: str,
        resource_type: str,
        resource_id: str,
    ) -> None:
        context = self._context(
            tenant_id, workspace_id, actor_id, principal_id, session_id
        )
        try:
            self._boundary.bind(
                context, resource_type=resource_type, resource_id=resource_id
            )
        except TenantBoundaryError as exc:
            raise CrossTenantAccessDenied(str(exc)) from exc

    def authorize_resource(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        actor_id: str,
        principal_id: str,
        session_id: str,
        resource_type: str,
        resource_id: str,
    ) -> bool:
        context = self._context(
            tenant_id, workspace_id, actor_id, principal_id, session_id
        )
        try:
            self._boundary.authorize(
                context, resource_type=resource_type, resource_id=resource_id
            )
        except TenantBoundaryError as exc:
            self._audit.append(
                {
                    "event": "organisation.access_denied",
                    "tenant_id": tenant_id,
                    "workspace_id": workspace_id,
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                    "reason": str(exc),
                }
            )
            raise CrossTenantAccessDenied(str(exc)) from exc
        return True

    def grant_cross_tenant(
        self,
        *,
        source_tenant_id: str,
        source_workspace_id: str,
        target_tenant_id: str,
        target_workspace_id: str,
        resource_type: str,
        resource_id: str,
        granted_by: str,
        reason: str,
        grantor_actor_id: str,
        grantor_principal_id: str,
        grantor_session_id: str,
        ttl_seconds: int = 3600,
    ) -> CrossTenantGrant:
        if self._require_durable:
            raise MultiOrganisationError(
                "durable_cross_tenant_grant_store_unavailable"
            )
        if isinstance(ttl_seconds, bool) or not 60 <= ttl_seconds <= 7 * 24 * 3600:
            raise MultiOrganisationError("cross_tenant_grant_ttl_invalid")
        if (source_tenant_id, source_workspace_id) == (target_tenant_id, target_workspace_id):
            raise MultiOrganisationError("cross_tenant_grant_requires_distinct_scope")
        for key in (
            (source_tenant_id, source_workspace_id),
            (target_tenant_id, target_workspace_id),
        ):
            if key not in self._tenants:
                raise MultiOrganisationError("cross_tenant_grant_scope_not_registered")
        source_context = self._context(
            source_tenant_id,
            source_workspace_id,
            grantor_actor_id,
            grantor_principal_id,
            grantor_session_id,
        )
        if str(granted_by).strip() != source_context.actor_id:
            raise CrossTenantAccessDenied("cross_tenant_grantor_identity_mismatch")
        try:
            self._boundary.authorize_cross_tenant_resource(
                source_context,
                target_tenant_id=target_tenant_id,
                target_workspace_id=target_workspace_id,
                resource_type=resource_type,
                resource_id=resource_id,
            )
        except TenantBoundaryError as exc:
            raise CrossTenantAccessDenied(str(exc)) from exc
        current = self._now()
        grant = CrossTenantGrant(
            grant_id="grant:" + hashlib.sha256(
                f"{source_tenant_id}:{target_tenant_id}:{resource_id}:{current.isoformat()}".encode()
            ).hexdigest()[:32],
            source_tenant_id=source_tenant_id,
            source_workspace_id=source_workspace_id,
            target_tenant_id=target_tenant_id,
            target_workspace_id=target_workspace_id,
            resource_type=resource_type,
            resource_id=resource_id,
            granted_by=granted_by,
            reason=reason,
            expires_at=current + timedelta(seconds=ttl_seconds),
        )
        self._grants[grant.grant_id] = grant
        self._audit.append(
            {
                "event": "organisation.cross_tenant_granted",
                "grant_id": grant.grant_id,
                "source_tenant_id": source_tenant_id,
                "target_tenant_id": target_tenant_id,
                "resource_id": resource_id,
                "granted_by": grant.granted_by,
            }
        )
        return grant

    def authorize_cross_tenant(
        self,
        grant_id: str,
        *,
        actor_id: str,
        principal_id: str,
        session_id: str,
    ) -> CrossTenantGrant:
        grant = self._grants.get(str(grant_id))
        if grant is None:
            raise CrossTenantAccessDenied("cross_tenant_grant_not_found")
        if not grant.active(self._now()):
            raise CrossTenantAccessDenied("cross_tenant_grant_inactive")
        context = self._context(
            grant.source_tenant_id,
            grant.source_workspace_id,
            actor_id,
            principal_id,
            session_id,
        )
        try:
            self._boundary.authorize_cross_tenant_resource(
                context,
                target_tenant_id=grant.target_tenant_id,
                target_workspace_id=grant.target_workspace_id,
                resource_type=grant.resource_type,
                resource_id=grant.resource_id,
            )
        except TenantBoundaryError as exc:
            self._audit.append(
                {
                    "event": "organisation.cross_tenant_denied",
                    "grant_id": grant.grant_id,
                    "principal_id": principal_id,
                    "reason": str(exc),
                }
            )
            raise CrossTenantAccessDenied(str(exc)) from exc
        self._audit.append(
            {
                "event": "organisation.cross_tenant_access",
                "grant_id": grant.grant_id,
                "source_tenant_id": grant.source_tenant_id,
                "target_tenant_id": grant.target_tenant_id,
                "resource_id": grant.resource_id,
                "principal_id": principal_id,
            }
        )
        return grant

    def revoke_cross_tenant(self, grant_id: str) -> CrossTenantGrant:
        grant = self._grants.get(str(grant_id))
        if grant is None:
            raise MultiOrganisationError("cross_tenant_grant_not_found")
        revoked = CrossTenantGrant(**{**grant.__dict__, "revoked": True})
        self._grants[grant_id] = revoked
        self._audit.append(
            {
                "event": "organisation.cross_tenant_revoked",
                "grant_id": grant_id,
            }
        )
        return revoked

    def reserve(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        request: ResourceRequest,
    ) -> ResourceDecision:
        if (tenant_id, workspace_id) not in self._tenants:
            raise MultiOrganisationError("tenant_workspace_not_registered")
        if request.workspace_id != workspace_id:
            raise MultiOrganisationError("resource_request_workspace_mismatch")
        return self._governor.reserve(request, now=self._now())

    def _context(
        self,
        tenant_id: str,
        workspace_id: str,
        actor_id: str,
        principal_id: str,
        session_id: str,
    ) -> TenantContext:
        if (tenant_id, workspace_id) not in self._tenants:
            raise MultiOrganisationError("tenant_workspace_not_registered")
        return TenantContext(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            principal_id=principal_id,
            session_id=session_id,
        )

    @property
    def audit(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._audit)


__all__ = [
    "CrossTenantAccessDenied",
    "CrossTenantGrant",
    "MultiOrganisationError",
    "MultiOrganisationPlatform",
    "TenantWorkspace",
]
