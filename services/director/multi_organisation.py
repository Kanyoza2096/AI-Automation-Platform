"""Multi-organisation platform boundary.

Tenants and workspaces are registered explicitly. Resource access is fenced by
the canonical tenant isolation service, budgets are independent per workspace,
and cross-tenant access requires an explicit, audited, expiring grant.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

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
        require_durable: bool = True,
        resource_ledger: Any = None,
        grant_store: Any = None,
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
        self._grant_store = grant_store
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
            if self._grant_store is None:
                raise MultiOrganisationError(
                    "durable_cross_tenant_grant_store_required"
                )
        self._governor = governor or ResourceGovernor(
            resource_ledger, require_durable=require_durable
        )
        if self._require_durable and not bool(getattr(self._governor, "durable", False)):
            raise MultiOrganisationError("durable_workspace_resource_ledger_required")
        self._tenants: dict[tuple[str, str], TenantWorkspace] = {}
        self._grants: dict[str, CrossTenantGrant] = {}
        self._audit: list[dict[str, Any]] = []
        if self._grant_store is not None:
            try:
                for row in self._grant_store.list_workspaces():
                    entry = TenantWorkspace(
                        tenant_id=str(row.get("tenant_id") or ""),
                        workspace_id=str(row.get("workspace_id") or ""),
                        policy_version=str(row.get("policy_version") or ""),
                        enabled=row.get("enabled") is True,
                    )
                    self._tenants[(entry.tenant_id, entry.workspace_id)] = entry
            except Exception as exc:
                if self._require_durable:
                    raise MultiOrganisationError(
                        "durable_tenant_workspace_registry_unavailable"
                    ) from exc

    @staticmethod
    def _grant_from_store(row: Mapping[str, Any]) -> CrossTenantGrant:
        try:
            expires_at = row.get("expires_at")
            if isinstance(expires_at, str):
                expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if not isinstance(expires_at, datetime) or expires_at.tzinfo is None:
                raise ValueError("grant_expiry_invalid")
            revoked_at = row.get("revoked_at")
            return CrossTenantGrant(
                grant_id=str(row["grant_id"]),
                source_tenant_id=str(row["source_tenant_id"]),
                source_workspace_id=str(row["source_workspace_id"]),
                target_tenant_id=str(row["target_tenant_id"]),
                target_workspace_id=str(row["target_workspace_id"]),
                resource_type=str(row["resource_type"]),
                resource_id=str(row["resource_id"]),
                granted_by=str(row["granted_by"]),
                reason=str(row["reason"]),
                expires_at=expires_at.astimezone(timezone.utc),
                revoked=revoked_at is not None,
            )
        except Exception as exc:
            raise MultiOrganisationError("durable_cross_tenant_grant_record_invalid") from exc

    def _record_audit(self, event: Mapping[str, Any]) -> None:
        value = dict(event)
        if self._grant_store is not None:
            try:
                self._grant_store.record_audit(value)
            except Exception as exc:
                if self._require_durable:
                    raise MultiOrganisationError("cross_tenant_audit_unavailable") from exc
        self._audit.append(value)

    def register_authenticated(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        policy_version: str,
        actor_id: str,
        principal_id: str,
        session_id: str,
        limits: ResourceLimits | None = None,
    ) -> TenantWorkspace:
        context = TenantContext(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            principal_id=principal_id,
            session_id=session_id,
        )
        try:
            proof = self._boundary.verify_context(context)
        except TenantBoundaryError as exc:
            raise CrossTenantAccessDenied(str(exc)) from exc
        if proof.workspace_id != workspace_id or proof.tenant_id != tenant_id:
            raise CrossTenantAccessDenied("tenant_identity_scope_mismatch")
        entry = self.register(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            policy_version=policy_version,
            limits=limits,
            registered_by=actor_id,
        )
        self._record_audit({
            "event": "organisation.registered_by_verified_identity",
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "granted_by": actor_id,
            "principal_id": principal_id,
            "reason": "workspace registration by verified identity",
        })
        return entry

    def register(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        policy_version: str,
        limits: ResourceLimits | None = None,
        registered_by: str = "system_registration",
    ) -> TenantWorkspace:
        entry = TenantWorkspace(
            tenant_id=_text(tenant_id, "organisation_tenant_id"),
            workspace_id=_text(workspace_id, "organisation_workspace_id"),
            policy_version=_text(policy_version, "organisation_policy_version"),
        )
        key = (entry.tenant_id, entry.workspace_id)
        if key in self._tenants:
            existing = self._tenants[key]
            if (
                self._grant_store is not None
                and existing.enabled
                and existing.policy_version == entry.policy_version
            ):
                return existing
            raise MultiOrganisationError("tenant_workspace_already_registered")
        if any(
            existing.workspace_id == entry.workspace_id
            for existing in self._tenants.values()
        ):
            raise MultiOrganisationError("workspace_already_bound_to_another_tenant")
        if self._grant_store is not None:
            try:
                self._grant_store.register_workspace(
                    tenant_id=entry.tenant_id,
                    workspace_id=entry.workspace_id,
                    policy_version=entry.policy_version,
                    registered_by=registered_by,
                )
            except Exception as exc:
                raise MultiOrganisationError(
                    "tenant_workspace_durable_registration_failed"
                ) from exc
        self._tenants[key] = entry
        self._governor.configure(
            limits
            or ResourceLimits(workspace_id=entry.workspace_id)
        )
        self._record_audit(
            {
                "event": "organisation.registered",
                "tenant_id": entry.tenant_id,
                "workspace_id": entry.workspace_id,
                "policy_version": entry.policy_version,
                "granted_by": registered_by,
                "reason": "workspace registered",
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
            self._record_audit(
                {
                    "event": "organisation.access_denied",
                    "source_tenant_id": tenant_id,
                    "source_workspace_id": workspace_id,
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                    "principal_id": principal_id,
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
        if self._require_durable and self._grant_store is None:
            raise MultiOrganisationError("durable_cross_tenant_grant_store_required")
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
        if self._grant_store is not None:
            try:
                self._grant_store.create_grant({
                    "grant_id": grant.grant_id,
                    "source_tenant_id": grant.source_tenant_id,
                    "source_workspace_id": grant.source_workspace_id,
                    "target_tenant_id": grant.target_tenant_id,
                    "target_workspace_id": grant.target_workspace_id,
                    "resource_type": grant.resource_type,
                    "resource_id": grant.resource_id,
                    "granted_by": grant.granted_by,
                    "reason": grant.reason,
                    "expires_at": grant.expires_at.isoformat(),
                })
            except Exception as exc:
                raise MultiOrganisationError(
                    "cross_tenant_grant_durable_write_failed"
                ) from exc
        self._grants[grant.grant_id] = grant
        self._record_audit(
            {
                "event": "organisation.cross_tenant_granted",
                "grant_id": grant.grant_id,
                "source_tenant_id": source_tenant_id,
                "source_workspace_id": source_workspace_id,
                "target_tenant_id": target_tenant_id,
                "target_workspace_id": target_workspace_id,
                "resource_id": resource_id,
                "granted_by": grant.granted_by,
                "reason": grant.reason,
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
        if self._grant_store is not None:
            try:
                stored = self._grant_store.get_grant(str(grant_id))
                grant = self._grant_from_store(stored) if stored is not None else None
            except Exception as exc:
                raise CrossTenantAccessDenied(
                    "durable_cross_tenant_grant_lookup_unavailable"
                ) from exc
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
            self._record_audit(
                {
                    "event": "organisation.cross_tenant_denied",
                    "grant_id": grant.grant_id,
                    "source_tenant_id": grant.source_tenant_id,
                    "source_workspace_id": grant.source_workspace_id,
                    "target_tenant_id": grant.target_tenant_id,
                    "target_workspace_id": grant.target_workspace_id,
                    "principal_id": principal_id,
                    "reason": str(exc),
                }
            )
            raise CrossTenantAccessDenied(str(exc)) from exc
        self._record_audit(
            {
                "event": "organisation.cross_tenant_access",
                "grant_id": grant.grant_id,
                "source_tenant_id": grant.source_tenant_id,
                "source_workspace_id": grant.source_workspace_id,
                "target_tenant_id": grant.target_tenant_id,
                "target_workspace_id": grant.target_workspace_id,
                "resource_id": grant.resource_id,
                "principal_id": principal_id,
                "reason": "verified cross-tenant resource access",
            }
        )
        return grant

    def revoke_cross_tenant(
        self,
        grant_id: str,
        *,
        actor_id: str,
        principal_id: str,
        session_id: str,
        reason: str,
    ) -> CrossTenantGrant:
        grant = self._grants.get(str(grant_id))
        if self._grant_store is not None:
            try:
                stored = self._grant_store.get_grant(str(grant_id))
                grant = self._grant_from_store(stored) if stored is not None else None
            except Exception as exc:
                raise MultiOrganisationError("durable_cross_tenant_grant_lookup_unavailable") from exc
        if grant is None:
            raise MultiOrganisationError("cross_tenant_grant_not_found")
        context = self._context(
            grant.source_tenant_id,
            grant.source_workspace_id,
            actor_id,
            principal_id,
            session_id,
        )
        try:
            self._boundary.verify_context(context)
        except TenantBoundaryError as exc:
            raise CrossTenantAccessDenied(str(exc)) from exc
        if not str(reason or "").strip():
            raise MultiOrganisationError("cross_tenant_grant_revocation_reason_required")
        if self._grant_store is not None:
            try:
                stored = self._grant_store.revoke_grant(
                    grant_id=grant_id,
                    revoked_by=actor_id,
                    reason=reason,
                )
                revoked = self._grant_from_store(stored)
            except Exception as exc:
                raise MultiOrganisationError("cross_tenant_grant_revocation_failed") from exc
        else:
            revoked = CrossTenantGrant(**{**grant.__dict__, "revoked": True})
        self._grants[grant_id] = revoked
        self._record_audit({
            "event": "organisation.cross_tenant_revoked",
            "grant_id": grant_id,
            "source_tenant_id": grant.source_tenant_id,
            "source_workspace_id": grant.source_workspace_id,
            "target_tenant_id": grant.target_tenant_id,
            "target_workspace_id": grant.target_workspace_id,
            "revoked_by": actor_id,
            "principal_id": principal_id,
            "reason": reason,
        })
        return revoked

    def reserve(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        request: ResourceRequest,
    ) -> ResourceDecision:
        entry = self._tenants.get((tenant_id, workspace_id))
        if entry is None or not entry.enabled:
            raise MultiOrganisationError("tenant_workspace_not_registered_or_disabled")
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
        entry = self._tenants.get((tenant_id, workspace_id))
        if entry is None or not entry.enabled:
            raise MultiOrganisationError("tenant_workspace_not_registered_or_disabled")
        return TenantContext(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            principal_id=principal_id,
            session_id=session_id,
        )

    def list_cross_tenant_grants(
        self,
        *,
        source_tenant_id: str,
        source_workspace_id: str,
        limit: int = 200,
    ) -> tuple[CrossTenantGrant, ...]:
        if self._grant_store is not None:
            try:
                rows = self._grant_store.list_grants(
                    source_tenant_id=source_tenant_id,
                    source_workspace_id=source_workspace_id,
                    limit=limit,
                )
                return tuple(self._grant_from_store(row) for row in rows)
            except Exception as exc:
                raise MultiOrganisationError("durable_cross_tenant_grant_list_unavailable") from exc
        return tuple(
            item for item in self._grants.values()
            if item.source_tenant_id == source_tenant_id
            and item.source_workspace_id == source_workspace_id
        )[:limit]

    def audit_for_workspace(
        self, *, workspace_id: str, limit: int = 200
    ) -> tuple[dict[str, Any], ...]:
        if self._grant_store is not None:
            try:
                return tuple(
                    self._grant_store.list_audit(
                        workspace_id=workspace_id,
                        limit=limit,
                    )
                )
            except Exception as exc:
                raise MultiOrganisationError("durable_cross_tenant_audit_unavailable") from exc
        return tuple(
            item for item in self._audit
            if item.get("workspace_id") == workspace_id
            or item.get("source_workspace_id") == workspace_id
            or item.get("target_workspace_id") == workspace_id
        )[-limit:]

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
