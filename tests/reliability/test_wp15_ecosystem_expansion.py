"""WP15 — ecosystem expansion proof.

Safe extension points, provider capability contracts, versioning, governance
and compatibility. Local deterministic tests only; no provider is contacted.
"""
from __future__ import annotations

import pytest

from core.plugin_execution import PluginWorkspaceError, run_plugin
from core.request_context import (
    RequestContext,
    clear_request_context,
    set_request_context,
)
from core.service_registry import ServiceRegistry
from services.sector_provider_binding_contracts import (
    build_sector_provider_binding_contracts,
)
from services.v67_provider_certification_contract import certify_adapter

WORKSPACE = "ws-extension"


class _CertifiedAdapter:
    provider_name = "synthetic-extension-provider"
    sandbox = True

    def submit(self, *, idempotency_key, correlation_id, **kwargs):
        return {"accepted": True}

    def reconcile(self, *, idempotency_key, correlation_id):
        return {"state": "terminal"}

    def isolation_evidence(self):
        return {"isolated": True, "production_access": False}

    def idempotency_evidence(self):
        return {"atomic": True, "key_scoped": True}

    def termination_evidence(self):
        return {
            "worker_termination_supported": True,
            "side_effect_after_kill_testable": True,
        }


class _UnsafeAdapter(_CertifiedAdapter):
    sandbox = False


class _NonIdempotentAdapter(_CertifiedAdapter):
    def idempotency_evidence(self):
        return {"atomic": False, "key_scoped": False}


class _NoReconcileAdapter:
    provider_name = "no-reconcile"
    sandbox = True

    def submit(self, *, idempotency_key, correlation_id, **kwargs):
        return {}

    def isolation_evidence(self):
        return {"isolated": True, "production_access": False}

    def idempotency_evidence(self):
        return {"atomic": True, "key_scoped": True}

    def termination_evidence(self):
        return {
            "worker_termination_supported": True,
            "side_effect_after_kill_testable": True,
        }


def _operator_context():
    return RequestContext(
        principal_id="user-extension",
        workspace_id=WORKSPACE,
        role="operator",
    )


def test_plugin_execution_uses_authenticated_workspace_and_strips_client_hint():
    calls = []

    def execute(command, params, *, workspace_id):
        calls.append((command, params, workspace_id))
        return {"ok": True}

    set_request_context(_operator_context())
    try:
        result = run_plugin(
            execute,
            "extension.run",
            {"workspace_id": "ws-attacker", "payload": "safe"},
            client_workspace_id="ws-attacker",
        )
    finally:
        clear_request_context()

    assert result == {"ok": True}
    assert calls == [("extension.run", {"payload": "safe"}, WORKSPACE)]


def test_plugin_execution_fails_closed_without_request_context():
    clear_request_context()
    with pytest.raises(PluginWorkspaceError, match="authenticated RequestContext"):
        run_plugin(lambda *args, **kwargs: {}, "extension.run", {})


def test_species_operator_can_explicitly_select_extension_workspace():
    calls = []
    context = RequestContext(
        principal_id="species-operator",
        workspace_id="species",
        role="species",
        species_privileges=True,
    )

    def execute(command, params, *, workspace_id):
        calls.append(workspace_id)
        return {}

    set_request_context(context)
    try:
        run_plugin(execute, "extension.run", {}, client_workspace_id="ws-selected")
    finally:
        clear_request_context()

    assert calls == ["ws-selected"]


def test_service_registry_accepts_instances_and_rejects_classes_or_routines():
    registry = ServiceRegistry()
    extension = object()
    registry.register("extension-instance", extension)

    assert registry.get("extension-instance") is extension
    assert registry.get_names() == ["extension-instance"]

    with pytest.raises(TypeError, match="live instance"):
        registry.register("extension-class", _CertifiedAdapter)
    with pytest.raises(TypeError, match="live instance"):
        registry.register("extension-routine", lambda: None)


def test_provider_certification_contract_requires_independent_verification():
    declared = certify_adapter(_CertifiedAdapter())
    assert declared.status == "declared_only"
    assert declared.independent is False
    assert declared.checks["independent_verification"] is False

    passed = certify_adapter(
        _CertifiedAdapter(),
        verifier_evidence={
            "verifier_id": "independent-security-reviewer",
            "attested": True,
            "evidence_refs": ["audit://provider/synthetic-extension-provider/2026-12"],
        },
    )
    assert passed.status == "passed"
    assert passed.independent is True
    assert all(passed.checks.values())
    assert passed.errors == ()

    self_attested = certify_adapter(
        _CertifiedAdapter(),
        verifier_evidence={
            "verifier_id": "synthetic-extension-provider",
            "attested": True,
            "evidence_refs": ["self://claim"],
        },
    )
    assert self_attested.status == "declared_only"
    assert self_attested.independent is False


def test_provider_certification_contract_blocks_unsafe_or_incompatible_adapters():
    unsafe = certify_adapter(_UnsafeAdapter())
    assert unsafe.status == "blocked"
    assert unsafe.checks["sandbox_declared"] is False
    assert "certification adapters must explicitly declare sandbox=True" in unsafe.errors

    non_idempotent = certify_adapter(_NonIdempotentAdapter())
    assert non_idempotent.status == "blocked"
    assert non_idempotent.checks["provider_idempotency_documented"] is False

    no_reconcile = certify_adapter(_NoReconcileAdapter())
    assert no_reconcile.status == "blocked"
    assert no_reconcile.checks["protocol"] is False
    assert "adapter does not implement the certification protocol" in no_reconcile.errors


def test_provider_binding_contracts_are_versioned_read_only_and_complete():
    contracts = build_sector_provider_binding_contracts()

    assert contracts["schema"] == "KDO.SectorProviderBindingContracts/v1"
    assert contracts["read_only"] is True
    assert contracts["count"] == len(contracts["bindings"]) > 0
    assert contracts["authority"] == {
        "sector_pack_grants_execution": False,
        "action_kernel_is_execution_authority": True,
        "connector_fabric_is_provider_authority": True,
    }

    for binding in contracts["bindings"]:
        assert binding["status"] == "BOUND"
        assert binding["governed_provider_action"]
        assert binding["provider"]
        assert set(binding["required_gates"]) <= set(binding["satisfied_gates"])
        assert binding["authority"] == "ACTION_KERNEL_THEN_CONNECTOR_FABRIC"
