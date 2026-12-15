"""WP-14 multi-organisation platform tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.director.multi_organisation import (
    CrossTenantAccessDenied,
    CrossTenantGrant,
    MultiOrganisationError,
    MultiOrganisationPlatform,
    SQLiteMultiOrganisationStore,
    TenantWorkspace,
)
from services.director.resource_governor import ResourceGovernor, ResourceLimits, ResourceRequest, SqliteResourceLedger
from services.director.tenant_boundary import DirectorTenantBoundary, IdentityAccessVerifier
from services.v82_tenant_workspace_isolation import TenantWorkspaceIsolation
from services.v83_identity_access_hardening import IdentityAccessHardening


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
    subject.revoke_cross_tenant(grant.grant_id)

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


def test_durable_mode_does_not_issue_process_local_cross_tenant_grants():
    # Durable identity and isolation must be configured before this mode can
    # construct; this test uses a non-durable platform and asserts the guard is
    # explicit whenever a deployment requests durable-only grant semantics.
    subject = platform()
    subject._require_durable = True
    with pytest.raises(
        MultiOrganisationError,
        match="durable_cross_tenant_grant_store_unavailable",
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



def test_durable_cross_tenant_grant_survives_restart_and_revocation(tmp_path, monkeypatch):
    integrity_key = "test-integrity-key-that-is-at-least-32-bytes"
    monkeypatch.setenv("KDO_ISOLATION_INTEGRITY_KEY", integrity_key)
    identity_path = str(tmp_path / "identity.sqlite")
    isolation_path = str(tmp_path / "isolation.sqlite")
    organisation_path = str(tmp_path / "organisation.sqlite")
    resource_path = str(tmp_path / "resource.sqlite")

    authority = IdentityAccessHardening(identity_path)
    for principal_id, tenant_id, workspace_id in (
        ("principal-a", "tenant-a", "ws-a"),
        ("principal-b", "tenant-b", "ws-b"),
    ):
        authority.register_identity(principal_id, tenant_id, workspace_id)
        authority.open_session(
            f"session-{principal_id[-1]}", principal_id, tenant_id,
            workspace_id, SESSION_EXPIRY,
        )

    isolation = TenantWorkspaceIsolation(isolation_path)
    boundary = DirectorTenantBoundary(
        isolation, identity_verifier=IdentityAccessVerifier(authority), now=lambda: NOW
    )
    store = SQLiteMultiOrganisationStore(organisation_path, integrity_key)
    subject = MultiOrganisationPlatform(
        boundary=boundary, identity_authority=authority, now=lambda: NOW,
        require_durable=True,
        governor=ResourceGovernor(SqliteResourceLedger(resource_path), require_durable=True),
        organisation_store=store,
    )
    subject.register(tenant_id="tenant-a", workspace_id="ws-a", policy_version="v1")
    subject.register(tenant_id="tenant-b", workspace_id="ws-b", policy_version="v1")
    subject.bind_resource(
        tenant_id="tenant-b", workspace_id="ws-b", actor_id="actor-b",
        principal_id="principal-b", session_id="session-b",
        resource_type="mission", resource_id="mission-shared",
    )
    grant = subject.grant_cross_tenant(
        source_tenant_id="tenant-a", source_workspace_id="ws-a",
        target_tenant_id="tenant-b", target_workspace_id="ws-b",
        resource_type="mission", resource_id="mission-shared",
        granted_by="actor-a", reason="approved shared audit",
        grantor_actor_id="actor-a", grantor_principal_id="principal-a",
        grantor_session_id="session-a", ttl_seconds=3600,
    )
    assert subject.audit[-1]["event"] == "organisation.cross_tenant_granted"

    store.close()
    isolation.close()
    authority.close()
    subject._governor.ledger.close()

    authority2 = IdentityAccessHardening(identity_path)
    isolation2 = TenantWorkspaceIsolation(isolation_path)
    boundary2 = DirectorTenantBoundary(
        isolation2, identity_verifier=IdentityAccessVerifier(authority2), now=lambda: NOW
    )
    store2 = SQLiteMultiOrganisationStore(organisation_path, integrity_key)
    restarted = MultiOrganisationPlatform(
        boundary=boundary2, identity_authority=authority2, now=lambda: NOW,
        require_durable=True,
        governor=ResourceGovernor(SqliteResourceLedger(resource_path), require_durable=True),
        organisation_store=store2,
    )
    assert restarted.authorize_cross_tenant(
        grant.grant_id, actor_id="actor-a", principal_id="principal-a",
        session_id="session-a",
    ) == grant
    assert restarted.audit[-1]["event"] == "organisation.cross_tenant_access"

    revoked = restarted.revoke_cross_tenant(grant.grant_id)
    assert revoked.revoked is True
    store2.close()
    store3 = SQLiteMultiOrganisationStore(organisation_path, integrity_key)
    persisted_revocation = store3.get_grant(grant.grant_id)
    assert persisted_revocation is not None and persisted_revocation.revoked is True
    store3.close()
    isolation2.close()
    authority2.close()
    restarted._governor.ledger.close()


def test_durable_organisation_store_detects_tenant_tampering(tmp_path):
    import sqlite3

    store_path = str(tmp_path / "tamper.sqlite")
    store = SQLiteMultiOrganisationStore(
        store_path, "test-integrity-key-that-is-at-least-32-bytes"
    )
    store.put_tenant(TenantWorkspace("tenant-a", "ws-a", "v1"))
    with sqlite3.connect(store_path) as db:
        db.execute(
            "UPDATE organisation_tenants SET payload=? WHERE workspace_id=?",
            ('{"tenant_id":"tenant-b","workspace_id":"ws-a","policy_version":"v1","enabled":true}', "ws-a"),
        )
        db.commit()
    with pytest.raises(MultiOrganisationError, match="durable_organisation_record_integrity_failed"):
        store.list_tenants()
    store.close()



def test_durable_organisation_store_detects_grant_tampering(tmp_path):
    import sqlite3

    store_path = str(tmp_path / "grant-tamper.sqlite")
    key = "test-integrity-key-that-is-at-least-32-bytes"
    store = SQLiteMultiOrganisationStore(store_path, key)
    grant = CrossTenantGrant(
        grant_id="grant:tamper",
        source_tenant_id="tenant-a", source_workspace_id="ws-a",
        target_tenant_id="tenant-b", target_workspace_id="ws-b",
        resource_type="mission", resource_id="mission-1",
        granted_by="actor-a", reason="audit", expires_at=NOW + timedelta(hours=1),
    )
    store.put_grant(grant)
    with sqlite3.connect(store_path) as db:
        db.execute(
            "UPDATE organisation_grants SET payload=? WHERE grant_id=?",
            ('{"grant_id":"grant:tamper","source_tenant_id":"tenant-x"}', "grant:tamper"),
        )
        db.commit()
    with pytest.raises(MultiOrganisationError, match="durable_organisation_record_integrity_failed"):
        store.get_grant(grant.grant_id)
    store.close()



def test_durable_mode_rejects_in_memory_resource_governor(tmp_path, monkeypatch):
    integrity_key = "test-integrity-key-that-is-at-least-32-bytes"
    monkeypatch.setenv("KDO_ISOLATION_INTEGRITY_KEY", integrity_key)
    authority = IdentityAccessHardening(str(tmp_path / "identity.sqlite"))
    isolation = TenantWorkspaceIsolation(str(tmp_path / "isolation.sqlite"))
    boundary = DirectorTenantBoundary(
        isolation, identity_verifier=IdentityAccessVerifier(authority)
    )
    store = SQLiteMultiOrganisationStore(str(tmp_path / "organisation.sqlite"), integrity_key)
    with pytest.raises(MultiOrganisationError, match="durable_resource_ledger_required"):
        MultiOrganisationPlatform(
            boundary=boundary, identity_authority=authority,
            require_durable=True, governor=ResourceGovernor(),
            organisation_store=store,
        )
    store.close()
    isolation.close()
    authority.close()

