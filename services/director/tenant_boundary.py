"""Director tenant/workspace boundary over the canonical isolation service.

The boundary is fail-closed: a verified workload identity, a concrete
workspace, and an existing resource binding are all required. Identity is
proven against the canonical identity/session authority; a caller-supplied
boolean is never accepted as proof. Platform-admin or legacy unclassified
scopes are not a bypass.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Protocol

from services.v82_tenant_workspace_isolation import (
    IsolationBinding,
    IsolationViolation,
    TenantWorkspaceIsolation,
)
from services.v83_identity_access_hardening import (
    IdentityAccessHardening,
    IdentityAccessViolation,
)


class TenantBoundaryError(ValueError):
    pass


@dataclass(frozen=True)
class VerifiedWorkloadIdentity:
    """Proof returned by a trusted identity verifier, never by the caller."""

    principal_id: str
    tenant_id: str
    workspace_id: str
    session_id: str
    assurance_level: str
    verified_at: str
    authority: str = "none"
    execution_authority_granted: bool = False

    def __post_init__(self) -> None:
        for name in (
            "principal_id",
            "tenant_id",
            "workspace_id",
            "session_id",
            "assurance_level",
            "verified_at",
        ):
            if not str(getattr(self, name) or "").strip():
                raise TenantBoundaryError(f"verified_identity_{name}_required")
        if self.authority != "none" or self.execution_authority_granted:
            raise TenantBoundaryError("verified_identity_cannot_grant_authority")


class WorkloadIdentityVerifier(Protocol):
    def verify(
        self,
        *,
        principal_id: str,
        session_id: str,
        tenant_id: str,
        workspace_id: str,
        now: datetime | None = None,
    ) -> VerifiedWorkloadIdentity: ...


class IdentityAccessVerifier:
    """Adapter over the canonical v8.3 identity/session authority."""

    def __init__(self, authority: IdentityAccessHardening | None = None) -> None:
        self.authority = authority or IdentityAccessHardening()

    def verify(
        self,
        *,
        principal_id: str,
        session_id: str,
        tenant_id: str,
        workspace_id: str,
        now: datetime | None = None,
    ) -> VerifiedWorkloadIdentity:
        try:
            session = self.authority.validate_session(
                session_id,
                tenant_id,
                workspace_id,
                now=(now or datetime.now(timezone.utc)).isoformat(),
            )
        except IdentityAccessViolation as exc:
            raise TenantBoundaryError(
                f"tenant_identity_verification_failed:{exc}"
            ) from exc
        if str(session.principal_id) != str(principal_id).strip():
            raise TenantBoundaryError("tenant_identity_principal_mismatch")
        return VerifiedWorkloadIdentity(
            principal_id=session.principal_id,
            tenant_id=session.tenant_id,
            workspace_id=session.workspace_id,
            session_id=session.session_id,
            assurance_level=session.assurance_level,
            verified_at=session.observed_at,
        )


@dataclass(frozen=True)
class TenantContext:
    tenant_id: str
    workspace_id: str
    actor_id: str
    principal_id: str
    session_id: str
    platform_admin: bool = False

    def __post_init__(self) -> None:
        for name in ("tenant_id", "workspace_id", "actor_id", "principal_id", "session_id"):
            value = str(getattr(self, name) or "").strip()
            if not value:
                raise TenantBoundaryError(f"tenant_context_{name}_required")
            object.__setattr__(self, name, value)
        if self.workspace_id.lower() in {"platform", "unbound", "legacy_unclassified"}:
            raise TenantBoundaryError("tenant_context_workspace_unbound")


class DirectorTenantBoundary:
    def __init__(
        self,
        isolation: TenantWorkspaceIsolation | None = None,
        *,
        identity_verifier: WorkloadIdentityVerifier | None = None,
        now: Any = None,
    ) -> None:
        self.isolation = isolation or TenantWorkspaceIsolation()
        self.identity_verifier = identity_verifier
        self._now = now or (lambda: datetime.now(timezone.utc))

    def _verify(self, context: TenantContext) -> VerifiedWorkloadIdentity:
        if context.platform_admin:
            raise TenantBoundaryError("platform_admin_is_not_a_tenant_bypass")
        if self.identity_verifier is None:
            raise TenantBoundaryError("tenant_identity_verifier_unavailable")
        try:
            proof = self.identity_verifier.verify(
                principal_id=context.principal_id,
                session_id=context.session_id,
                tenant_id=context.tenant_id,
                workspace_id=context.workspace_id,
                now=self._now(),
            )
        except TenantBoundaryError:
            raise
        except Exception as exc:
            raise TenantBoundaryError(
                f"tenant_identity_verification_failed:{type(exc).__name__}"
            ) from exc
        if (
            proof.principal_id != context.principal_id
            or proof.tenant_id != context.tenant_id
            or proof.workspace_id != context.workspace_id
        ):
            raise TenantBoundaryError("tenant_identity_scope_mismatch")
        return proof

    def verify_context(self, context: TenantContext) -> VerifiedWorkloadIdentity:
        """Return identity proof for an explicitly scoped tenant context."""
        return self._verify(context)

    def bind(
        self,
        context: TenantContext,
        *,
        resource_type: str,
        resource_id: str,
    ) -> IsolationBinding:
        self._verify(context)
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
        self._verify(context)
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

    def authorize_cross_tenant_resource(
        self,
        context: TenantContext,
        *,
        target_tenant_id: str,
        target_workspace_id: str,
        resource_type: str,
        resource_id: str,
    ) -> IsolationBinding:
        """Verify the caller in its source scope and the resource in target scope.

        The caller must still present a valid source-tenant session. This method
        does not create or validate a grant; MultiOrganisationPlatform must do
        that first and supply the exact grant target.
        """
        self._verify(context)
        try:
            return self.isolation.assert_access(
                resource_type,
                resource_id,
                target_tenant_id,
                target_workspace_id,
            )
        except IsolationViolation as exc:
            raise TenantBoundaryError(str(exc)) from exc

    def assert_mission_scope(
        self,
        context: TenantContext,
        mission: Any,
    ) -> None:
        self._verify(context)
        workspace_id = str(getattr(mission, "workspace_id", "") or "").strip()
        if not workspace_id:
            raise TenantBoundaryError("mission_workspace_missing")
        if workspace_id != context.workspace_id:
            raise TenantBoundaryError("mission_workspace_mismatch")


__all__ = [
    "DirectorTenantBoundary",
    "IdentityAccessVerifier",
    "TenantBoundaryError",
    "TenantContext",
    "VerifiedWorkloadIdentity",
    "WorkloadIdentityVerifier",
]
