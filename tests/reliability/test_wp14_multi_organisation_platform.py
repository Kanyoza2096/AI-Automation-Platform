"""WP14 — multi-organisation platform proof.

Strict tenant isolation, explicit cross-organisation authorization, per-tenant
policies/budgets/observability and adversarial isolation. Local deterministic
tests only; the isolation store is disposable in-memory sqlite.
"""
from __future__ import annotations

import pytest

from core.decision_gate import (
    DecisionGate,
    DecisionGateError,
    DecisionSource,
    PlatformSystemIssuer,
)
from services.v68_16_multi_tenant_adversarial_certification import (
    run_adversarial_certification,
)
from services.v71_1_agent_identity import AgentIdentityRegistry, AgentStatus
from services.v71_2_agent_capability_permissions import (
    AgentCapabilityPermissionRegistry,
    PermissionBlock,
)
from services.v71_6_agent_budgets import AgentBudgetRegistry, BudgetBlock
from services.v82_tenant_workspace_isolation import (
    IsolationViolation,
    TenantWorkspaceIsolation,
)

TENANT_A = "tenant-A"
TENANT_B = "tenant-B"
WS_A = "ws-A"
WS_B = "ws-B"


def _identity(workspace_id, agent_id, capability="research.analyze"):
    registry = AgentIdentityRegistry(workspace_id)
    registry.register(
        agent_id=agent_id,
        name=f"agent {agent_id}",
        purpose="WP14 tenant isolation proof",
        declared_capabilities=(capability,),
    )
    registry.transition(agent_id=agent_id, status=AgentStatus.ACTIVE)
    return registry


@pytest.fixture()
def isolation():
    store = TenantWorkspaceIsolation(":memory:")
    yield store
    store.close()



def test_durable_organisation_store_resolves_exact_workspace_binding(tmp_path):
    from services.director.multi_organisation import (
        MultiOrganisationError,
        SQLiteMultiOrganisationStore,
        TenantWorkspace,
    )

    store = SQLiteMultiOrganisationStore(
        str(tmp_path / "organisations.sqlite3"),
        "x" * 32,
    )
    try:
        store.put_tenant(TenantWorkspace(
            tenant_id=TENANT_A,
            workspace_id=WS_A,
            policy_version="v1",
        ))
        store.put_tenant(TenantWorkspace(
            tenant_id=TENANT_B,
            workspace_id=WS_B,
            policy_version="v1",
        ))

        resolved = store.resolve_workspace(WS_A)
        assert resolved == TenantWorkspace(
            tenant_id=TENANT_A,
            workspace_id=WS_A,
            policy_version="v1",
        )
        assert store.resolve_workspace("missing-workspace") is None

        with pytest.raises(MultiOrganisationError, match="tenant_workspace_already_registered_or_bound"):
            store.put_tenant(TenantWorkspace(
                tenant_id="tenant-other",
                workspace_id=WS_A,
                policy_version="v1",
            ))
    finally:
        store.close()


def test_durable_organisation_store_detects_tampered_workspace_binding(tmp_path):
    from services.director.multi_organisation import (
        MultiOrganisationError,
        SQLiteMultiOrganisationStore,
        TenantWorkspace,
    )

    store = SQLiteMultiOrganisationStore(
        str(tmp_path / "organisations.sqlite3"),
        "y" * 32,
    )
    try:
        store.put_tenant(TenantWorkspace(
            tenant_id=TENANT_A,
            workspace_id=WS_A,
            policy_version="v1",
        ))
        store._db.execute(
            "UPDATE organisation_tenants SET payload=? WHERE workspace_id=?",
            ('{"tenant_id":"tenant-B","workspace_id":"ws-B","policy_version":"v1","enabled":true}', WS_A),
        )
        store._db.commit()
        with pytest.raises(MultiOrganisationError, match="durable_organisation_record_integrity_failed"):
            store.resolve_workspace(WS_A)
    finally:
        store.close()



def test_multi_organisation_platform_resolves_only_enabled_registered_workspaces():
    from services.director.multi_organisation import (
        MultiOrganisationError,
        MultiOrganisationPlatform,
        TenantWorkspace,
    )

    platform = MultiOrganisationPlatform(require_durable=False)
    registered = platform.register(
        tenant_id=TENANT_A,
        workspace_id=WS_A,
        policy_version="v1",
    )
    assert platform.resolve_workspace(WS_A) == registered

    with pytest.raises(MultiOrganisationError, match="workspace_tenant_binding_not_found"):
        platform.resolve_workspace("workspace-missing")

    platform._tenants[(TENANT_B, WS_B)] = TenantWorkspace(
        tenant_id=TENANT_B,
        workspace_id=WS_B,
        policy_version="v1",
        enabled=False,
    )
    with pytest.raises(MultiOrganisationError, match="workspace_tenant_binding_disabled"):
        platform.resolve_workspace(WS_B)



def test_durable_organisation_store_detects_tampered_index_columns(tmp_path):
    from services.director.multi_organisation import (
        MultiOrganisationError,
        SQLiteMultiOrganisationStore,
        TenantWorkspace,
    )

    store = SQLiteMultiOrganisationStore(
        str(tmp_path / "organisations.sqlite3"),
        "z" * 32,
    )
    try:
        store.put_tenant(TenantWorkspace(
            tenant_id=TENANT_A,
            workspace_id=WS_A,
            policy_version="v1",
        ))
        # The HMAC covers the payload; indexed lookup columns must also agree
        # with that authenticated payload or a row could be misdirected.
        store._db.execute(
            "UPDATE organisation_tenants SET tenant_id=? WHERE workspace_id=?",
            (TENANT_B, WS_A),
        )
        store._db.commit()
        with pytest.raises(MultiOrganisationError, match="tenant_workspace_registry_binding_mismatch"):
            store.resolve_workspace(WS_A)
    finally:
        store.close()


def test_isolation_binding_is_fail_closed(isolation):
    binding = isolation.bind("mission", "mission-1", TENANT_A, WS_A)

    assert binding.authority == "none"
    assert binding.can_authorize is False
    assert binding.can_execute is False
    assert isolation.assert_access("mission", "mission-1", TENANT_A, WS_A).fingerprint == binding.fingerprint

    with pytest.raises(IsolationViolation, match="tenant_mismatch"):
        isolation.assert_access("mission", "mission-1", TENANT_B, WS_A)
    with pytest.raises(IsolationViolation, match="workspace_mismatch"):
        isolation.assert_access("mission", "mission-1", TENANT_A, WS_B)
    with pytest.raises(IsolationViolation, match="resource_scope_unknown"):
        isolation.assert_access("mission", "missing", TENANT_A, WS_A)
    with pytest.raises(IsolationViolation, match="resource_scope_rebinding_denied"):
        isolation.bind("mission", "mission-1", TENANT_B, WS_B)


def test_isolation_record_tamper_is_detected(isolation):
    isolation.bind("mission", "mission-1", TENANT_A, WS_A)
    isolation._db.execute(
        "UPDATE isolation_bindings SET tenant_id=? WHERE resource_type=? AND resource_id=?",
        (TENANT_B, "mission", "mission-1"),
    )
    isolation._db.commit()

    with pytest.raises(IsolationViolation, match="isolation_record_tampered"):
        isolation.assert_access("mission", "mission-1", TENANT_B, WS_A)


def test_scope_observability_does_not_leak_across_tenants(isolation):
    isolation.bind("mission", "mission-a", TENANT_A, WS_A)
    isolation.bind("task", "task-a", TENANT_A, WS_A)
    isolation.bind("mission", "mission-b", TENANT_B, WS_B)

    scope_a = isolation.list_scope(TENANT_A, WS_A)
    scope_b = isolation.list_scope(TENANT_B, WS_B)

    assert {b.resource_id for b in scope_a} == {"mission-a", "task-a"}
    assert {b.resource_id for b in scope_b} == {"mission-b"}


def test_cross_org_authorization_requires_platform_scoped_decision():
    gate = DecisionGate()
    tenant_decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id=WS_A,
        action_name="cross_org_action",
        approved=True,
        reason="tenant-scoped approval",
    )

    assert gate.require_for_action(
        tenant_decision.decision_id, action_name="cross_org_action", workspace_id=WS_A
    ).decision_id == tenant_decision.decision_id
    with pytest.raises(DecisionGateError, match="workspace mismatch"):
        gate.require_for_action(
            tenant_decision.decision_id, action_name="cross_org_action", workspace_id=WS_B
        )

    platform_decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="platform",
        action_name="cross_org_action",
        approved=True,
        reason="explicit platform authorization",
        trusted_system_issuer=PlatformSystemIssuer("recovery_guardian.governed_recovery"),
        target_workspace_ids=(WS_A, WS_B),
    )
    assert gate.require_for_action(
        platform_decision.decision_id, action_name="cross_org_action", workspace_id=WS_A
    ).workspace_id == "platform"
    assert gate.require_for_action(
        platform_decision.decision_id, action_name="cross_org_action", workspace_id=WS_B
    ).workspace_id == "platform"

    denied_platform = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="platform",
        action_name="cross_org_action",
        approved=False,
        reason="denied platform authorization",
        trusted_system_issuer=PlatformSystemIssuer("recovery_guardian.governed_recovery"),
        target_workspace_ids=(WS_A,),
    )
    with pytest.raises(DecisionGateError, match="not approved"):
        gate.require_for_action(
            denied_platform.decision_id, action_name="cross_org_action", workspace_id=WS_A
        )


def test_per_tenant_policies_are_isolated():
    identity_a = _identity(WS_A, "agent-a")
    identity_b = _identity(WS_B, "agent-b")
    permissions_a = AgentCapabilityPermissionRegistry(WS_A, identity_a)
    permissions_b = AgentCapabilityPermissionRegistry(WS_B, identity_b)
    permissions_a.grant(
        permission_id="perm-a",
        agent_id="agent-a",
        capability="research.analyze",
        scope={"region": "EU"},
    )

    assert permissions_a.can_request(
        agent_id="agent-a", capability="research.analyze", requested_scope={"region": "EU"}
    )
    assert not permissions_b.can_request(
        agent_id="agent-b", capability="research.analyze", requested_scope={"region": "EU"}
    )

    with pytest.raises(ValueError, match=PermissionBlock.TENANT_MISMATCH.value):
        AgentCapabilityPermissionRegistry(WS_B, identity_a)

    cross_permission = permissions_a.get("perm-a")
    with pytest.raises(ValueError, match=PermissionBlock.TENANT_MISMATCH.value):
        permissions_b.assert_integrity(cross_permission)


def test_per_tenant_budgets_are_isolated():
    identity_a = _identity(WS_A, "agent-a")
    identity_b = _identity(WS_B, "agent-b")
    budgets_a = AgentBudgetRegistry(WS_A, identity_a)
    budgets_b = AgentBudgetRegistry(WS_B, identity_b)
    budgets_a.create(budget_id="budget-a", agent_id="agent-a", max_actions=1)
    budgets_b.create(budget_id="budget-b", agent_id="agent-b", max_actions=2)

    budgets_a.record_usage("budget-a", actions=1)
    assert budgets_a.check("budget-a", actions=1).allowed is False
    assert budgets_b.check("budget-b", actions=1).allowed is True

    with pytest.raises(ValueError, match=BudgetBlock.BUDGET_NOT_FOUND.value):
        budgets_b.check("budget-a")
    with pytest.raises(ValueError, match=BudgetBlock.TENANT_MISMATCH.value):
        AgentBudgetRegistry(WS_B, identity_a)


def test_adversarial_multi_tenant_certification_is_certified():
    report = run_adversarial_certification()

    assert report["status"] == "CERTIFIED"
    assert report["tenants"] == ["tenant_A", "tenant_B"]
    assert report["cross_tenant_lineage_overlap"] == 0
    assert report["external_side_effects"] == 0
    assert report["authority_granted_by_certification"] is False
    assert report["adversarial_cases"] == 6
