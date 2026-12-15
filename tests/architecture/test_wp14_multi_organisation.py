"""WP-14 multi-organisation platform tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.director.multi_organisation import (
    CrossTenantAccessDenied,
    MultiOrganisationError,
    MultiOrganisationPlatform,
)
from services.director.resource_governor import ResourceLimits, ResourceRequest
from services.v82_tenant_workspace_isolation import TenantWorkspaceIsolation
from services.v83_identity_access_hardening import IdentityAccessHardening
from services.director.tenant_boundary import (
    DirectorTenantBoundary,
    IdentityAccessVerifier,
)


NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
SESSION_EXPIRY = "2099-01-01T00:00:00+00:00"


def _identity_authority():
    authority = IdentityAccessHardening(":memory:")
    for principal_id, tenant_id, workspace_id in (
        ("principal-a", "tenant-a", "ws-a"),
        ("principal-b", "tenant-b", "ws-b"),
    ):
        authority.register_identity(principal_id, tenant_id, workspace_id)
        authority.open_session(
            f"session-{principal_id[-1]}",
            principal_id,
            tenant_id,
            workspace_id,
            SESSION_EXPIRY,
        )
    return authority




class MemoryMultiOrganisationStore:
    """Durable-store contract test double shared by recreated platform instances."""

    def __init__(self):
        self.workspaces = {}
        self.grants = {}
        self.audit_records = []

    def list_workspaces(self):
        return tuple(dict(value) for value in self.workspaces.values())

    def register_workspace(self, *, tenant_id, workspace_id, policy_version, registered_by):
        key = (tenant_id, workspace_id)
        prior = self.workspaces.get(key)
        row = {
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "policy_version": policy_version,
            "enabled": True,
            "registered_by": registered_by,
        }
        if prior is not None and prior != row:
            raise ValueError("workspace_conflict")
        if any(
            value["workspace_id"] == workspace_id and value["tenant_id"] != tenant_id
            for value in self.workspaces.values()
        ):
            raise ValueError("workspace_tenant_conflict")
        self.workspaces[key] = row
        return dict(row)

    def create_grant(self, grant):
        row = {**dict(grant), "revoked_at": None, "revoked_by": None, "revocation_reason": None}
        prior = self.grants.get(row["grant_id"])
        if prior is not None and prior != row:
            raise ValueError("grant_idempotency_conflict")
        self.grants[row["grant_id"]] = row
        return dict(row)

    def get_grant(self, grant_id):
        row = self.grants.get(grant_id)
        return dict(row) if row is not None else None

    def revoke_grant(self, *, grant_id, revoked_by, reason):
        row = self.grants.get(grant_id)
        if row is None:
            raise ValueError("grant_not_found")
        if row["revoked_at"] is None:
            row = {
                **row,
                "revoked_at": NOW.isoformat(),
                "revoked_by": revoked_by,
                "revocation_reason": reason,
            }
            self.grants[grant_id] = row
        return dict(row)

    def record_audit(self, event):
        self.audit_records.append(dict(event))

    def list_audit(self, *, workspace_id, limit=200):
        rows = [
            dict(item) for item in self.audit_records
            if item.get("source_workspace_id") == workspace_id
            or item.get("target_workspace_id") == workspace_id
            or item.get("workspace_id") == workspace_id
        ]
        return tuple(rows[:limit])


def _durable_boundary(authority):
    isolation = TenantWorkspaceIsolation(":memory:")
    return DirectorTenantBoundary(
        isolation,
        identity_verifier=IdentityAccessVerifier(authority),
        now=lambda: NOW,
    )


def platform(**overrides):
    subject = MultiOrganisationPlatform(
        now=lambda: NOW,
        identity_authority=_identity_authority(),
        require_durable=False,
    )
    for tenant_id, workspace_id in (("tenant-a", "ws-a"), ("tenant-b", "ws-b")):
        subject.register(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            policy_version="v1",
            limits=ResourceLimits(
                workspace_id=workspace_id,
                max_tokens=overrides.get("max_tokens", 1000),
                max_provider_calls=10,
                max_cost_usd=1.0,
                max_concurrent_tasks=2,
            ),
        )
    return subject




def _bind_target_resource(subject, resource_id="mission-1"):
    subject.bind_resource(
        tenant_id="tenant-b",
        workspace_id="ws-b",
        actor_id="actor-b",
        principal_id="principal-b",
        session_id="session-b",
        resource_type="mission",
        resource_id=resource_id,
    )


def test_resource_access_is_tenant_fenced():
    subject = platform()
    subject.bind_resource(
        tenant_id="tenant-a",
        workspace_id="ws-a",
        actor_id="actor-a",
        principal_id="principal-a",
        session_id="session-a",
        resource_type="mission",
        resource_id="mission-1",
    )

    assert subject.authorize_resource(
        tenant_id="tenant-a",
        workspace_id="ws-a",
        actor_id="actor-a",
        principal_id="principal-a",
        session_id="session-a",
        resource_type="mission",
        resource_id="mission-1",
    ) is True
    with pytest.raises(CrossTenantAccessDenied):
        subject.authorize_resource(
            tenant_id="tenant-b",
            workspace_id="ws-b",
            actor_id="actor-b",
            principal_id="principal-b",
            session_id="session-b",
            resource_type="mission",
            resource_id="mission-1",
        )


def test_unverified_identity_is_denied():
    subject = platform()
    with pytest.raises(
        CrossTenantAccessDenied,
        match="tenant_identity_verification_failed:session_unknown",
    ):
        subject.authorize_resource(
            tenant_id="tenant-a",
            workspace_id="ws-a",
            actor_id="actor-a",
            principal_id="principal-a",
            session_id="forged-session",
            resource_type="mission",
            resource_id="mission-1",
        )


def test_cross_tenant_access_requires_explicit_grant():
    subject = platform()
    with pytest.raises(CrossTenantAccessDenied, match="cross_tenant_grant_not_found"):
        subject.authorize_cross_tenant(
            "grant:missing",
            actor_id="actor-a",
            principal_id="principal-a",
            session_id="session-a",
        )

    _bind_target_resource(subject)
    grant = subject.grant_cross_tenant(
        source_tenant_id="tenant-a",
        source_workspace_id="ws-a",
        target_tenant_id="tenant-b",
        target_workspace_id="ws-b",
        resource_type="mission",
        resource_id="mission-1",
        granted_by="actor-a",
        reason="shared audit",
        grantor_actor_id="actor-a",
        grantor_principal_id="principal-a",
        grantor_session_id="session-a",
    )
    subject.bind_resource(
        tenant_id="tenant-b",
        workspace_id="ws-b",
        actor_id="actor-b",
        principal_id="principal-b",
        session_id="session-b",
        resource_type="mission",
        resource_id="mission-1",
    )
    assert subject.authorize_cross_tenant(
        grant.grant_id,
        actor_id="actor-a",
        principal_id="principal-a",
        session_id="session-a",
    ) == grant
    assert subject.audit[-1]["event"] == "organisation.cross_tenant_access"


def test_expired_cross_tenant_grant_is_denied():
    clock = [NOW]
    subject = MultiOrganisationPlatform(
        now=lambda: clock[0],
        identity_authority=_identity_authority(),
        require_durable=False,
    )
    subject.register(tenant_id="tenant-a", workspace_id="ws-a", policy_version="v1")
    subject.register(tenant_id="tenant-b", workspace_id="ws-b", policy_version="v1")
    _bind_target_resource(subject)
    grant = subject.grant_cross_tenant(
        source_tenant_id="tenant-a",
        source_workspace_id="ws-a",
        target_tenant_id="tenant-b",
        target_workspace_id="ws-b",
        resource_type="mission",
        resource_id="mission-1",
        granted_by="actor-a",
        reason="temporary",
        grantor_actor_id="actor-a",
        grantor_principal_id="principal-a",
        grantor_session_id="session-a",
        ttl_seconds=60,
    )
    clock[0] = NOW + timedelta(seconds=61)

    with pytest.raises(CrossTenantAccessDenied, match="cross_tenant_grant_inactive"):
        subject.authorize_cross_tenant(
            grant.grant_id,
            actor_id="actor-a",
            principal_id="principal-a",
            session_id="session-a",
        )


def test_revoked_cross_tenant_grant_is_denied():
    subject = platform()
    _bind_target_resource(subject)
    grant = subject.grant_cross_tenant(
        source_tenant_id="tenant-a",
        source_workspace_id="ws-a",
        target_tenant_id="tenant-b",
        target_workspace_id="ws-b",
        resource_type="mission",
        resource_id="mission-1",
        granted_by="actor-a",
        reason="temporary",
        grantor_actor_id="actor-a",
        grantor_principal_id="principal-a",
        grantor_session_id="session-a",
    )
    subject.revoke_cross_tenant(
        grant.grant_id,
        actor_id="actor-a",
        principal_id="principal-a",
        session_id="session-a",
        reason="operator revoked grant",
    )

    with pytest.raises(CrossTenantAccessDenied, match="cross_tenant_grant_inactive"):
        subject.authorize_cross_tenant(
            grant.grant_id,
            actor_id="actor-a",
            principal_id="principal-a",
            session_id="session-a",
        )


def test_budgets_are_independent_per_tenant():
    subject = platform()
    first = subject.reserve(
        tenant_id="tenant-a",
        workspace_id="ws-a",
        request=ResourceRequest(
            request_id="req-a",
            workspace_id="ws-a",
            mission_id="mission-a",
            tokens=1000,
        ),
    )
    second = subject.reserve(
        tenant_id="tenant-b",
        workspace_id="ws-b",
        request=ResourceRequest(
            request_id="req-b",
            workspace_id="ws-b",
            mission_id="mission-b",
            tokens=100,
        ),
    )

    assert first.allowed is True
    assert second.allowed is True
    assert second.remaining_tokens == 900


def test_cross_tenant_grant_requires_registered_scopes():
    subject = platform()
    with pytest.raises(MultiOrganisationError, match="cross_tenant_grant_scope_not_registered"):
        subject.grant_cross_tenant(
            source_tenant_id="tenant-a",
            source_workspace_id="ws-a",
            target_tenant_id="tenant-c",
            target_workspace_id="ws-c",
            resource_type="mission",
            resource_id="mission-1",
            granted_by="actor-a",
            reason="shared",
            grantor_actor_id="actor-a",
            grantor_principal_id="principal-a",
            grantor_session_id="session-a",
        )


def test_workspace_cannot_be_bound_to_two_tenants():
    subject = platform()
    with pytest.raises(
        MultiOrganisationError, match="workspace_already_bound_to_another_tenant"
    ):
        subject.register(
            tenant_id="tenant-c",
            workspace_id="ws-a",
            policy_version="v1",
        )

def test_cross_tenant_grant_requires_verified_source_session_and_bound_target_resource():
    subject = platform()
    with pytest.raises(CrossTenantAccessDenied, match="resource_scope_unknown"):
        subject.grant_cross_tenant(
            source_tenant_id="tenant-a",
            source_workspace_id="ws-a",
            target_tenant_id="tenant-b",
            target_workspace_id="ws-b",
            resource_type="mission",
            resource_id="mission-not-bound",
            granted_by="actor-a",
            reason="shared audit",
            grantor_actor_id="actor-a",
            grantor_principal_id="principal-a",
            grantor_session_id="session-a",
        )

    _bind_target_resource(subject, "mission-not-bound")
    grant = subject.grant_cross_tenant(
        source_tenant_id="tenant-a",
        source_workspace_id="ws-a",
        target_tenant_id="tenant-b",
        target_workspace_id="ws-b",
        resource_type="mission",
        resource_id="mission-not-bound",
        granted_by="actor-a",
        reason="shared audit",
        grantor_actor_id="actor-a",
        grantor_principal_id="principal-a",
        grantor_session_id="session-a",
    )
    with pytest.raises(CrossTenantAccessDenied, match="session_unknown"):
        subject.authorize_cross_tenant(
            grant.grant_id,
            actor_id="actor-a",
            principal_id="principal-a",
            session_id="forged-session",
        )


def test_durable_mode_fails_closed_without_persistent_identity_and_isolation():
    with pytest.raises(
        MultiOrganisationError,
        match="durable_identity_and_isolation_authorities_required",
    ):
        MultiOrganisationPlatform(
            identity_authority=_identity_authority(),
            require_durable=True,
        )


def test_durable_cross_tenant_grants_fail_closed_without_persistent_store():
    subject = platform()
    subject._require_durable = True

    with pytest.raises(
        MultiOrganisationError,
        match="durable_cross_tenant_grant_store_required",
    ):
        subject.grant_cross_tenant(
            source_tenant_id="tenant-a",
            source_workspace_id="ws-a",
            target_tenant_id="tenant-b",
            target_workspace_id="ws-b",
            resource_type="mission",
            resource_id="mission-1",
            granted_by="actor-a",
            reason="must not be process-local",
            grantor_actor_id="actor-a",
            grantor_principal_id="principal-a",
            grantor_session_id="session-a",
        )

def test_multi_organisation_defaults_to_durable_fail_closed_mode():
    with pytest.raises(
        MultiOrganisationError,
        match="durable_identity_and_isolation_authorities_required",
    ):
        MultiOrganisationPlatform()

def test_cross_tenant_grant_survives_platform_recreation_and_revocation_is_durable():
    authority = _identity_authority()
    boundary = _durable_boundary(authority)
    store = MemoryMultiOrganisationStore()

    first = MultiOrganisationPlatform(
        boundary=boundary,
        identity_authority=authority,
        now=lambda: NOW,
        require_durable=False,
        grant_store=store,
    )
    for tenant, workspace, actor, principal, session in (
        ("tenant-a", "ws-a", "actor-a", "principal-a", "session-a"),
        ("tenant-b", "ws-b", "actor-b", "principal-b", "session-b"),
    ):
        first.register_authenticated(
            tenant_id=tenant,
            workspace_id=workspace,
            policy_version="v1",
            actor_id=actor,
            principal_id=principal,
            session_id=session,
        )
    first.bind_resource(
        tenant_id="tenant-b",
        workspace_id="ws-b",
        actor_id="actor-b",
        principal_id="principal-b",
        session_id="session-b",
        resource_type="mission",
        resource_id="mission-persisted",
    )
    grant = first.grant_cross_tenant(
        source_tenant_id="tenant-a",
        source_workspace_id="ws-a",
        target_tenant_id="tenant-b",
        target_workspace_id="ws-b",
        resource_type="mission",
        resource_id="mission-persisted",
        granted_by="actor-a",
        reason="shared verified audit",
        grantor_actor_id="actor-a",
        grantor_principal_id="principal-a",
        grantor_session_id="session-a",
    )

    # Recreate the platform object while retaining only the durable authority,
    # isolation binding and grant store. Its process-local grant cache is empty.
    restarted = MultiOrganisationPlatform(
        boundary=boundary,
        identity_authority=authority,
        now=lambda: NOW,
        require_durable=False,
        grant_store=store,
    )
    assert restarted.authorize_cross_tenant(
        grant.grant_id,
        actor_id="actor-a",
        principal_id="principal-a",
        session_id="session-a",
    ) == grant

    revoked = restarted.revoke_cross_tenant(
        grant.grant_id,
        actor_id="actor-a",
        principal_id="principal-a",
        session_id="session-a",
        reason="workspace owner revoked the grant",
    )
    assert revoked.revoked is True
    assert store.get_grant(grant.grant_id)["revoked_at"] is not None
    with pytest.raises(CrossTenantAccessDenied, match="cross_tenant_grant_inactive"):
        restarted.authorize_cross_tenant(
            grant.grant_id,
            actor_id="actor-a",
            principal_id="principal-a",
            session_id="session-a",
        )
    assert any(
        item.get("event") == "organisation.cross_tenant_revoked"
        for item in store.audit_records
    )

