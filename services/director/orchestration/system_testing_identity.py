"""Trusted composition for Director's System Testing service principal.

This factory joins two independently injected authorities:
* the durable organisation registry resolves workspace -> tenant; and
* a workload identity issuer returns a verified, short-lived service identity.

It deliberately does not read environment variables, task inputs, legacy MCP
headers, or user sessions to invent either binding. Production activation still
requires the real durable registry and issuer to be provisioned and injected.
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, FrozenSet

from services.kdo_system_testing_engine import MUTATE_SCOPE, TestingPrincipal
from .contracts import MissionTaskContext


SYSTEM_TESTING_AUDIENCE = "kdo-system-testing"


@dataclass(frozen=True)
class VerifiedSystemTestingServiceIdentity:
    """Identity assertion returned by a trusted workload-token verifier."""

    authenticated: bool
    principal_type: str
    audience: str
    tenant_id: str
    workspace_id: str
    actor_id: str
    scopes: FrozenSet[str]
    expires_at: datetime


class CanonicalSystemTestingPrincipalFactory:
    """Resolve canonical tenant scope and obtain a narrow service identity.

    The resolver and issuer are trusted composition dependencies, not request
    data. The issuer must authenticate a live workload identity (including its
    grant and token expiry) before returning the verified assertion.
    """

    def __init__(
        self,
        *,
        workspace_tenant_resolver: Any,
        service_identity_issuer: Any,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if not callable(getattr(workspace_tenant_resolver, "resolve_workspace", None)):
            raise ValueError("canonical_workspace_tenant_resolver_required")
        if not callable(getattr(service_identity_issuer, "issue", None)):
            raise ValueError("verified_service_identity_issuer_required")
        self._workspace_tenant_resolver = workspace_tenant_resolver
        self._service_identity_issuer = service_identity_issuer
        self._now = now or (lambda: datetime.now(timezone.utc))

    async def __call__(self, context: MissionTaskContext) -> TestingPrincipal:
        if context.scope_type != "workspace" or not str(context.workspace_id or "").strip():
            raise ValueError("system_testing_workspace_scope_required")

        binding = self._workspace_tenant_resolver.resolve_workspace(context.workspace_id)
        if inspect.isawaitable(binding):
            binding = await binding
        if binding is None:
            raise ValueError("canonical_workspace_tenant_binding_missing")

        tenant_id = str(getattr(binding, "tenant_id", "") or "").strip()
        workspace_id = str(getattr(binding, "workspace_id", "") or "").strip()
        enabled = getattr(binding, "enabled", None)
        if (
            not tenant_id
            or workspace_id != context.workspace_id
            or enabled is not True
        ):
            raise ValueError("canonical_workspace_tenant_binding_invalid")

        assertion = self._service_identity_issuer.issue(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            audience=SYSTEM_TESTING_AUDIENCE,
            required_scopes=frozenset({MUTATE_SCOPE}),
        )
        if inspect.isawaitable(assertion):
            assertion = await assertion
        if not isinstance(assertion, VerifiedSystemTestingServiceIdentity):
            raise ValueError("verified_system_testing_service_identity_required")

        if (
            assertion.authenticated is not True
            or assertion.principal_type != "service"
            or assertion.audience != SYSTEM_TESTING_AUDIENCE
            or assertion.tenant_id != tenant_id
            or assertion.workspace_id != workspace_id
            or not isinstance(assertion.actor_id, str)
            or not assertion.actor_id.strip()
            or not isinstance(assertion.scopes, (set, frozenset))
            or frozenset(assertion.scopes) != frozenset({MUTATE_SCOPE})
        ):
            raise ValueError("system_testing_service_identity_scope_invalid")
        expiry = assertion.expires_at
        if not isinstance(expiry, datetime) or expiry.tzinfo is None:
            raise ValueError("system_testing_service_identity_expiry_invalid")
        now = self._now()
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise ValueError("system_testing_clock_invalid")
        if expiry <= now:
            raise ValueError("system_testing_service_identity_expired")

        return TestingPrincipal(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            actor_id=assertion.actor_id,
            role="operator",
            scopes=(MUTATE_SCOPE,),
        )
