import asyncio

import pytest

from services.director import Director
from services.director.governance import GovernedExecutionRouter
from services.director.models import (
    Authority,
    Capability,
    ExecutionGovernanceMode,
    Proposal,
    ProposalStatus,
    Risk,
    Sector,
    Status,
)


def _capability(mode, *, handoff=None):
    return Capability(
        name="test_capability",
        sector=Sector.HEALTH,
        description="test",
        handler=lambda _params: {"ok": True},
        authority=Authority.AUTO,
        risk=Risk.LOW,
        governance_mode=mode,
        governed_handoff=handoff,
        action_kernel_handler=(
            (lambda _params: {"ok": True})
            if mode == ExecutionGovernanceMode.ACTION_KERNEL else None
        ),
    )


def _proposal():
    return Proposal(
        id="proposal-1",
        workspace_id="workspace-1",
        sector=Sector.CONTENT,
        title="Test proposal",
        rationale="Test rationale",
        capability="test_capability",
        params={},
        target_param_value=None,
        expected_benefit="Test benefit",
        estimated_cost="0",
        risk=Risk.LOW,
        confidence=0.9,
        signal_ids=[],
        status=ProposalStatus.APPROVED,
    )


def test_read_only_and_action_kernel_boundaries_allow_handler_execution():
    router = GovernedExecutionRouter()

    read_only = router.preflight(_capability(ExecutionGovernanceMode.READ_ONLY))
    assert read_only.allowed is True
    assert read_only.path == "director_task_handler_read_only"
    assert read_only.audit_required is False

    # The catalog preserves the legacy read-only path label for API clients.
    assert Director(supabase_client=None).capability_catalog()["run_health_scan"][
        "execution_path"
    ] == "director_task_handler"

    action_kernel = router.preflight(_capability(ExecutionGovernanceMode.ACTION_KERNEL))
    assert action_kernel.allowed is True
    assert action_kernel.path == "canonical_action_kernel_handler"
    assert action_kernel.receipt_expected is True


def test_proposal_boundary_requires_proposal_and_governed_handoff():
    router = GovernedExecutionRouter()
    capability = _capability(ExecutionGovernanceMode.PROPOSAL_ACTION_KERNEL)

    missing_proposal = router.preflight(capability)
    assert missing_proposal.allowed is False
    assert missing_proposal.reason == "approved_proposal_required"

    missing_handoff = router.preflight(
        capability, proposal=_proposal(), proposal_id="proposal-1"
    )
    assert missing_handoff.allowed is False
    assert missing_handoff.reason == "governed_handoff_not_configured"

    capability.governed_handoff = lambda **_kwargs: {"ok": True}
    allowed = router.preflight(
        capability, proposal=_proposal(), proposal_id="proposal-1"
    )
    assert allowed.allowed is True
    assert allowed.path == "proposal_governed_handoff"


def test_legacy_blocked_and_unclassified_boundaries_are_explicit():
    router = GovernedExecutionRouter()

    legacy = router.preflight(_capability(ExecutionGovernanceMode.LEGACY_DIRECT))
    assert legacy.allowed is True
    assert legacy.audit_required is True

    blocked = router.preflight(_capability(ExecutionGovernanceMode.BLOCKED))
    assert blocked.allowed is False
    assert blocked.reason == "capability_safety_blocked"

    unclassified = router.preflight(_capability(ExecutionGovernanceMode.UNCLASSIFIED))
    assert unclassified.allowed is False
    assert unclassified.reason == "execution_governance_mode_unclassified"


def test_canonical_receipt_detection_reads_nested_handler_envelope():
    router = GovernedExecutionRouter()
    assert router.canonical_receipt({
        "ok": True,
        "result": {"execution_id": "exec-1", "intent_id": "intent-1"},
    }) == {"execution_id": "exec-1", "intent_id": "intent-1"}
    assert router.canonical_receipt({"ok": True}) is None


@pytest.mark.asyncio
async def test_unclassified_capability_fails_closed_without_handler_invocation():
    director = Director(supabase_client=None)
    calls = []
    director.capabilities["unclassified_test"] = Capability(
        name="unclassified_test",
        sector=Sector.HEALTH,
        description="unclassified test",
        handler=lambda params: calls.append(params) or {"ok": True},
        authority=Authority.AUTO,
        risk=Risk.LOW,
    )
    task = director._create_task(
        Sector.HEALTH, "Unclassified test", "unclassified_test", "test",
    )

    result = await director._execute_async(task.id)

    assert result.status is Status.APPROVAL
    assert result.error == "execution_governance_denied:execution_governance_mode_unclassified"
    assert calls == []


@pytest.mark.asyncio
async def test_legacy_direct_capability_executes_with_audit_event(monkeypatch):
    director = Director(supabase_client=None)
    events = []
    monkeypatch.setattr(
        "services.director.core._publish_event",
        lambda name, payload=None: events.append((name, payload or {})),
    )
    director.capabilities["legacy_test"] = Capability(
        name="legacy_test",
        sector=Sector.HEALTH,
        description="legacy test",
        handler=lambda _params: {"ok": True, "status": "executed"},
        authority=Authority.AUTO,
        risk=Risk.LOW,
        governance_mode=ExecutionGovernanceMode.LEGACY_DIRECT,
    )
    task = director._create_task(
        Sector.HEALTH, "Legacy test", "legacy_test", "test",
    )

    result = await director._execute_async(task.id)

    assert result.status is Status.COMPLETED
    assert any(name == "legacy_direct_execution" for name, _ in events)


@pytest.mark.asyncio
async def test_proposal_capability_without_proposal_never_reaches_handler():
    director = Director(supabase_client=None)
    calls = []
    capability = director.capabilities["update_brand_posting_schedule"]
    capability.handler = lambda params: calls.append(params) or {"ok": True}
    task = director._create_task(
        Sector.CONTENT, "Schedule update", "update_brand_posting_schedule", "test",
        params={"brand_id": "brand-1"},
    )
    task.status = Status.APPROVED

    result = await director._execute_async(task.id)

    assert result.status is Status.APPROVAL
    assert result.error == "execution_governance_denied:approved_proposal_required"
    assert calls == []


@pytest.mark.asyncio
async def test_action_kernel_boundary_audits_missing_receipt(monkeypatch):
    director = Director(supabase_client=None)
    events = []
    monkeypatch.setattr(
        "services.director.core._publish_event",
        lambda name, payload=None: events.append((name, payload or {})),
    )
    director.capabilities["kernel_test"] = Capability(
        name="kernel_test",
        sector=Sector.HEALTH,
        description="kernel test",
        handler=lambda _params: {"ok": True, "status": "executed"},
        authority=Authority.AUTO,
        risk=Risk.LOW,
        governance_mode=ExecutionGovernanceMode.ACTION_KERNEL,
        action_kernel_handler=lambda _params: {"ok": True, "status": "executed"},
    )
    task = director._create_task(
        Sector.HEALTH, "Kernel test", "kernel_test", "test",
    )

    result = await director._execute_async(task.id)

    assert result.status is Status.FLAGGED
    assert result.error == "action_kernel_receipt_missing_outcome_unknown"
    assert result.result["status"] == "outcome_unknown"
    assert any(name == "action_kernel_receipt_missing" for name, _ in events)
    assert any(name == "action_kernel_outcome_unknown" for name, _ in events)


@pytest.mark.asyncio
async def test_action_kernel_capability_without_separate_handler_fails_closed():
    director = Director(supabase_client=None)
    calls = []

    async def ordinary_handler(_params):
        calls.append("ordinary")
        return {"ok": True, "status": "executed"}

    director.capabilities["unbound_kernel_test"] = Capability(
        name="unbound_kernel_test",
        sector=Sector.HEALTH,
        description="unbound kernel test",
        handler=ordinary_handler,
        authority=Authority.AUTO,
        risk=Risk.LOW,
        governance_mode=ExecutionGovernanceMode.ACTION_KERNEL,
    )
    task = director._create_task(
        Sector.HEALTH, "Unbound kernel test", "unbound_kernel_test", "test",
    )

    result = await director._execute_async(task.id)

    assert result.status is Status.APPROVAL
    assert result.error == "execution_governance_denied:action_kernel_handler_not_configured"
    assert calls == []


@pytest.mark.asyncio
async def test_action_kernel_boundary_completes_only_with_canonical_receipt():
    director = Director(supabase_client=None)
    director.capabilities["kernel_receipt_test"] = Capability(
        name="kernel_receipt_test",
        sector=Sector.HEALTH,
        description="kernel receipt test",
        handler=lambda _params: {
            "ok": True,
            "status": "executed",
            "result": {"execution_id": "exec-1", "intent_id": "intent-1"},
        },
        authority=Authority.AUTO,
        risk=Risk.LOW,
        governance_mode=ExecutionGovernanceMode.ACTION_KERNEL,
        action_kernel_handler=lambda _params: {
            "ok": True,
            "status": "executed",
            "result": {"execution_id": "exec-1", "intent_id": "intent-1"},
        },
    )
    task = director._create_task(
        Sector.HEALTH, "Kernel receipt test", "kernel_receipt_test", "test",
    )

    result = await director._execute_async(task.id)

    assert result.status is Status.COMPLETED
    assert result.error is None


@pytest.mark.asyncio
async def test_direct_execute_api_returns_unknown_when_action_kernel_receipt_missing():
    director = Director(supabase_client=None)
    async def missing_receipt_handler(_params):
        return {"ok": True, "status": "executed"}

    director.capabilities["kernel_direct_test"] = Capability(
        name="kernel_direct_test",
        sector=Sector.HEALTH,
        description="kernel direct test",
        handler=missing_receipt_handler,
        authority=Authority.AUTO,
        risk=Risk.LOW,
        governance_mode=ExecutionGovernanceMode.ACTION_KERNEL,
        action_kernel_handler=missing_receipt_handler,
    )

    result = await director.execute_capability(
        "kernel_direct_test", {"decision_id": "dec-1"}
    )

    assert result["ok"] is False
    assert result["status"] == "outcome_unknown"
    assert result["error"] == "canonical_action_kernel_receipt_missing"


@pytest.mark.asyncio
async def test_direct_execute_api_requires_decision_for_action_kernel():
    director = Director(supabase_client=None)
    calls = []

    async def handler(_params):
        calls.append(True)
        return {"ok": True, "status": "executed"}

    director.capabilities["kernel_direct_test"] = Capability(
        name="kernel_direct_test",
        sector=Sector.HEALTH,
        description="kernel direct test",
        handler=handler,
        authority=Authority.AUTO,
        risk=Risk.LOW,
        governance_mode=ExecutionGovernanceMode.ACTION_KERNEL,
        action_kernel_handler=handler,
    )

    result = await director.execute_capability("kernel_direct_test", {})

    assert result["ok"] is False
    assert result["status"] == "governance_required"
    assert result["error"] == "decision_context_required"
    assert calls == []


@pytest.mark.asyncio
async def test_direct_execute_api_blocks_unclassified_capability():
    director = Director(supabase_client=None)
    calls = []
    director.capabilities["unclassified_api_test"] = Capability(
        name="unclassified_api_test",
        sector=Sector.HEALTH,
        description="unclassified api test",
        handler=lambda params: calls.append(params) or {"ok": True},
        authority=Authority.AUTO,
        risk=Risk.LOW,
    )

    result = await director.execute_capability("unclassified_api_test", {})

    assert result["ok"] is False
    assert result["error"] == "execution_governance_mode_unclassified"
    assert calls == []


def test_capability_catalog_exposes_declared_governance_boundaries():
    director = Director(supabase_client=None)
    catalog = director.capability_catalog()

    assert catalog["optimize_content_schedule"]["governance_mode"] == "action_kernel"
    assert catalog["optimize_content_schedule"]["execution_path"] == "canonical_action_kernel_handler"
    assert catalog["restart_failed_service"]["governance_mode"] == "legacy_direct"
    assert catalog["restart_failed_service"]["legacy_direct_audit_required"] is True
    assert "legacy_direct_execution_boundary" in catalog["restart_failed_service"]["issues"]
    assert catalog["drop_database"]["governance_mode"] == "blocked"
    assert catalog["drop_database"]["governance_ready"] is False
