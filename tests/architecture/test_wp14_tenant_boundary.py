"""WP-09 tenant/workspace boundary tests."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.director.tenant_boundary import (
    DirectorTenantBoundary,
    TenantBoundaryError,
    TenantContext,
)
from services.v82_tenant_workspace_isolation import TenantWorkspaceIsolation


def _context(**overrides):
    values = {
        "tenant_id": "tenant-1",
        "workspace_id": "ws-1",
        "actor_id": "operator-1",
        "identity_verified": True,
    }
    values.update(overrides)
    return TenantContext(**values)


def _boundary():
    return DirectorTenantBoundary(TenantWorkspaceIsolation(":memory:"))


def test_missing_identity_is_rejected():
    boundary = _boundary()
    context = _context(identity_verified=False)
    boundary.bind(_context(), resource_type="mission", resource_id="mission-1")

    with pytest.raises(TenantBoundaryError, match="tenant_identity_not_verified"):
        boundary.authorize(context, resource_type="mission", resource_id="mission-1")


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
            _context(tenant_id="tenant-2"),
            resource_type="mission",
            resource_id="mission-1",
        )
    with pytest.raises(TenantBoundaryError, match="workspace_mismatch"):
        boundary.authorize(
            _context(workspace_id="ws-2"),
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
            _context(tenant_id="tenant-2"),
            resource_type="mission",
            resource_id="mission-1",
        )


def test_visible_resources_filters_other_tenants():
    boundary = _boundary()
    boundary.bind(_context(), resource_type="mission", resource_id="mission-1")
    boundary.bind(
        _context(tenant_id="tenant-2"),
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
