"""WP-09 tenant/workspace boundary tests."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.director.tenant_boundary import (
    DirectorTenantBoundary,
    IdentityAccessVerifier,
    TenantBoundaryError,
    TenantContext,
)
from services.v82_tenant_workspace_isolation import TenantWorkspaceIsolation
from services.v83_identity_access_hardening import IdentityAccessHardening

SESSION_EXPIRY = "2099-01-01T00:00:00+00:00"


def _authority():
    authority = IdentityAccessHardening(":memory:")
    for principal_id, tenant_id, workspace_id in (
        ("principal-1", "tenant-1", "ws-1"),
        ("principal-2", "tenant-2", "ws-2"),
        ("principal-3", "tenant-1", "ws-2"),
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


def _context(**overrides):
    values = {
        "tenant_id": "tenant-1",
        "workspace_id": "ws-1",
        "actor_id": "operator-1",
        "principal_id": "principal-1",
        "session_id": "session-1",
    }
    values.update(overrides)
    return TenantContext(**values)


def _boundary(authority=None):
    return DirectorTenantBoundary(
        TenantWorkspaceIsolation(":memory:"),
        identity_verifier=IdentityAccessVerifier(authority or _authority()),
    )


def test_caller_boolean_identity_claim_is_not_accepted():
    with pytest.raises(TypeError):
        TenantContext(
            tenant_id="tenant-1",
            workspace_id="ws-1",
            actor_id="operator-1",
            identity_verified=True,
        )


def test_missing_verifier_fails_closed():
    boundary = DirectorTenantBoundary(TenantWorkspaceIsolation(":memory:"))

    with pytest.raises(
        TenantBoundaryError, match="tenant_identity_verifier_unavailable"
    ):
        boundary.bind(_context(), resource_type="mission", resource_id="mission-1")


def test_unknown_or_expired_session_is_rejected():
    boundary = _boundary()
    boundary.bind(_context(), resource_type="mission", resource_id="mission-1")

    with pytest.raises(
        TenantBoundaryError, match="tenant_identity_verification_failed:session_unknown"
    ):
        boundary.authorize(
            _context(session_id="forged-session"),
            resource_type="mission",
            resource_id="mission-1",
        )


def test_unbound_or_platform_workspace_is_rejected():
    with pytest.raises(TenantBoundaryError, match="tenant_context_workspace_unbound"):
        _context(workspace_id="platform")


def test_platform_admin_is_not_a_bypass():
    boundary = _boundary()
    boundary.bind(_context(), resource_type="mission", resource_id="mission-1")

    with pytest.raises(TenantBoundaryError, match="platform_admin_is_not_a_tenant_bypass"):
        boundary.authorize(
            _context(platform_admin=True),
            resource_type="mission",
            resource_id="mission-1",
        )


def test_unknown_resource_scope_is_denied():
    boundary = _boundary()

    with pytest.raises(TenantBoundaryError, match="resource_scope_unknown"):
        boundary.authorize(_context(), resource_type="mission", resource_id="missing")


def test_wrong_tenant_and_workspace_are_denied():
    boundary = _boundary()
    boundary.bind(_context(), resource_type="mission", resource_id="mission-1")

    with pytest.raises(TenantBoundaryError, match="tenant_mismatch"):
        boundary.authorize(
            _context(
                tenant_id="tenant-2",
                workspace_id="ws-2",
                principal_id="principal-2",
                session_id="session-2",
            ),
            resource_type="mission",
            resource_id="mission-1",
        )
    with pytest.raises(TenantBoundaryError, match="workspace_mismatch"):
        boundary.authorize(
            _context(
                workspace_id="ws-2",
                principal_id="principal-3",
                session_id="session-3",
            ),
            resource_type="mission",
            resource_id="mission-1",
        )


def test_identity_scope_mismatch_is_denied():
    boundary = _boundary()

    with pytest.raises(
        TenantBoundaryError,
        match="tenant_identity_verification_failed:session_tenant_mismatch",
    ):
        boundary.bind(
            _context(
                tenant_id="tenant-2",
                workspace_id="ws-2",
                principal_id="principal-1",
                session_id="session-1",
            ),
            resource_type="mission",
            resource_id="mission-1",
        )


def test_same_tenant_workspace_is_allowed():
    boundary = _boundary()
    binding = boundary.bind(_context(), resource_type="mission", resource_id="mission-1")
    allowed = boundary.authorize(_context(), resource_type="mission", resource_id="mission-1")

    assert binding.resource_id == "mission-1"
    assert allowed.tenant_id == "tenant-1"
    assert allowed.workspace_id == "ws-1"
    assert allowed.authority == "none"


def test_resource_scope_rebinding_is_denied():
    boundary = _boundary()
    boundary.bind(_context(), resource_type="mission", resource_id="mission-1")

    with pytest.raises(TenantBoundaryError, match="resource_scope_rebinding_denied"):
        boundary.bind(
            _context(
                tenant_id="tenant-2",
                workspace_id="ws-2",
                principal_id="principal-2",
                session_id="session-2",
            ),
            resource_type="mission",
            resource_id="mission-1",
        )


def test_visible_resources_filters_other_tenants():
    boundary = _boundary()
    boundary.bind(_context(), resource_type="mission", resource_id="mission-1")
    boundary.bind(
        _context(
            tenant_id="tenant-2",
            workspace_id="ws-2",
            principal_id="principal-2",
            session_id="session-2",
        ),
        resource_type="mission",
        resource_id="mission-2",
    )

    assert boundary.visible_resources(
        _context(),
        resource_type="mission",
        resource_ids=["mission-1", "mission-2", "missing"],
    ) == ("mission-1",)


def test_mission_workspace_scope_is_enforced():
    boundary = _boundary()
    boundary.assert_mission_scope(_context(), SimpleNamespace(workspace_id="ws-1"))

    with pytest.raises(TenantBoundaryError, match="mission_workspace_mismatch"):
        boundary.assert_mission_scope(_context(), SimpleNamespace(workspace_id="ws-2"))
    with pytest.raises(TenantBoundaryError, match="mission_workspace_missing"):
        boundary.assert_mission_scope(_context(), SimpleNamespace())
