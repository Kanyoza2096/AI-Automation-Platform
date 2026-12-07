"""Real-ActionKernel tests for governed brand-schedule execution.

These tests exercise the actual ActionKernel authorization boundary and the
authoritative proposal -> DecisionGate decision binding. A proposal id is never
treated as a decision id.
"""
from types import SimpleNamespace

import pytest

from core.decision_gate import DecisionGate, DecisionSource
from services.action_kernel import ActionKernel
from services.director_bindings import _make_brand_schedule_governed_handoff
from services.sector_brand_schedule_execution import (
    BRAND_UPDATE_POSTING_SCHEDULE,
    register_brand_schedule_action,
)


class FakeBrandRepository:
    def __init__(self, brand):
        self.brand = brand
        self.saved = []

    def find_by_id(self, brand_id):
        return self.brand if self.brand and self.brand.id == brand_id else None

    def save(self, brand):
        self.saved.append(brand)
        return brand


def make_brand(workspace_id="ws-1"):
    return SimpleNamespace(
        id="brand-1",
        workspace_id=workspace_id,
        posting_schedule={"content_hours": [8, 18]},
    )


def build_kernel(brand, *, gate=None):
    gate = gate or DecisionGate()
    kernel = ActionKernel(None, allow_in_memory=True, decision_gate=gate)
    repo = FakeBrandRepository(brand)
    register_brand_schedule_action(kernel, brand_repository=repo)
    return kernel, gate, repo


def issue(
    gate,
    *,
    workspace_id="ws-1",
    action_name=BRAND_UPDATE_POSTING_SCHEDULE,
    approved=True,
    metadata=None,
):
    return gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id=workspace_id,
        action_name=action_name,
        approved=approved,
        reason="test authorization",
        metadata=metadata or {},
    )


async def execute(kernel, decision_id, *, workspace_id="ws-1", hours=None):
    parameters = {"brand_id": "brand-1", "posting_hours": hours or [9, 17]}
    if decision_id is not None:
        parameters["decision_id"] = decision_id
    return await kernel.execute(
        workspace_id=workspace_id,
        action_type=BRAND_UPDATE_POSTING_SCHEDULE,
        parameters=parameters,
        risk_level="medium",
        decision_id=decision_id,
        idempotency_key=f"test-{decision_id or 'none'}",
        source="director_proposal",
    )


@pytest.mark.asyncio
async def test_valid_decision_authorizes_domain_handler_and_canonical_receipt():
    brand = make_brand()
    kernel, gate, repo = build_kernel(brand)
    decision = issue(gate)

    result = await execute(kernel, decision.decision_id)

    assert result["status"] == "succeeded"
    assert result["execution_id"]
    assert result["intent_id"]
    assert len(repo.saved) == 1
    assert brand.posting_schedule["content_hours"] == [9, 17]
    assert result["output"]["internal_receipt"]["object_id"] == "brand-1"


@pytest.mark.asyncio
async def test_proposal_id_is_not_a_decision_and_is_refused_before_side_effects():
    brand = make_brand()
    kernel, _gate, repo = build_kernel(brand)

    result = await execute(kernel, "approved-proposal-1")

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert repo.saved == []
    assert brand.posting_schedule["content_hours"] == [8, 18]


@pytest.mark.asyncio
async def test_missing_decision_is_refused_before_side_effects():
    brand = make_brand()
    kernel, _gate, repo = build_kernel(brand)

    result = await execute(kernel, None)

    assert result["status"] == "governance_required"
    assert repo.saved == []
    assert brand.posting_schedule["content_hours"] == [8, 18]


@pytest.mark.asyncio
async def test_cross_workspace_decision_is_refused():
    brand = make_brand()
    kernel, gate, repo = build_kernel(brand)
    decision = issue(gate, workspace_id="other-workspace")

    result = await execute(kernel, decision.decision_id)

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert repo.saved == []


@pytest.mark.asyncio
async def test_decision_for_another_action_is_refused():
    brand = make_brand()
    kernel, gate, repo = build_kernel(brand)
    decision = issue(gate, action_name="publish")

    result = await execute(kernel, decision.decision_id)

    assert result["status"] == "approval_required"
    assert repo.saved == []


@pytest.mark.asyncio
async def test_unapproved_decision_is_refused():
    brand = make_brand()
    kernel, gate, repo = build_kernel(brand)
    decision = issue(gate, approved=False)

    result = await execute(kernel, decision.decision_id)

    assert result["status"] == "approval_required"
    assert repo.saved == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata",
    [
        {"revoked": True},
        {"revoked_at": "2026-01-01T00:00:00+00:00"},
        {"consumed": True},
        {"consumed_at": "2026-01-01T00:00:00+00:00"},
        {"expires_at": "2000-01-01T00:00:00+00:00"},
    ],
)
async def test_revoked_consumed_or_expired_decision_is_refused(metadata):
    brand = make_brand()
    kernel, gate, repo = build_kernel(brand)
    decision = issue(gate, metadata=metadata)

    result = await execute(kernel, decision.decision_id)

    assert result["status"] == "approval_required"
    assert repo.saved == []


@pytest.mark.asyncio
async def test_mismatched_parameter_decision_is_refused():
    brand = make_brand()
    kernel, gate, repo = build_kernel(brand)
    argument_decision = issue(gate)
    parameter_decision = issue(gate)

    result = await kernel.execute(
        workspace_id="ws-1",
        action_type=BRAND_UPDATE_POSTING_SCHEDULE,
        parameters={
            "brand_id": "brand-1",
            "posting_hours": [9, 17],
            "decision_id": parameter_decision.decision_id,
        },
        risk_level="medium",
        decision_id=argument_decision.decision_id,
        idempotency_key="test-mismatch",
        source="director_proposal",
    )

    assert result["status"] == "approval_required"
    assert repo.saved == []


def test_brand_schedule_contract_binds_a_decision_action():
    kernel, _gate, _repo = build_kernel(make_brand())
    contract = kernel.get_contract_metadata(BRAND_UPDATE_POSTING_SCHEDULE)
    assert contract["requires_approval"] is True
    assert contract["inline_with_decision"] is True
    assert contract["decision_action"] == BRAND_UPDATE_POSTING_SCHEDULE


def _patch_handoff_kernel(monkeypatch, gate):
    def fake_default_kernel(db=None, *, allow_in_memory=False, **kwargs):
        return ActionKernel(None, allow_in_memory=True, decision_gate=gate)

    monkeypatch.setattr(
        "services.action_kernel.build_default_action_kernel", fake_default_kernel
    )


def _patch_brand_repository(monkeypatch, brand):
    import services.sector_brand_schedule_execution as brand_module

    original = brand_module._update_schedule

    async def fake_update(parameters, intent):
        return await original(
            {**parameters, "_brand_repository": FakeBrandRepository(brand)}, intent
        )

    monkeypatch.setattr(brand_module, "_update_schedule", fake_update)


@pytest.mark.asyncio
async def test_governed_handoff_mints_decision_from_approved_proposal(monkeypatch):
    gate = DecisionGate()
    _patch_handoff_kernel(monkeypatch, gate)
    brand = make_brand()
    _patch_brand_repository(monkeypatch, brand)

    container = SimpleNamespace(supabase_service=SimpleNamespace(client=object()))
    handoff = _make_brand_schedule_governed_handoff(container)
    proposal = SimpleNamespace(
        id="proposal-123",
        workspace_id="ws-1",
        params={"brand_id": "brand-1", "posting_hours": [9, 17]},
        approved_at=object(),
        approved_by="operator-1",
    )

    result = await handoff(
        task=SimpleNamespace(correlation_id="corr-1"),
        proposal=proposal,
        actor="operator-1",
    )

    assert result["status"] == "succeeded"
    assert result["decision_id"] != proposal.id
    assert result["proposal_id"] == proposal.id
    bound = gate.get(result["decision_id"])
    assert bound is not None
    assert bound.action_name == BRAND_UPDATE_POSTING_SCHEDULE
    assert bound.workspace_id == "ws-1"
    assert bound.metadata["decision_binding"]["proposal_id"] == proposal.id
    assert bound.metadata["decision_binding"]["kind"] == "proposal_handoff"


@pytest.mark.asyncio
async def test_governed_handoff_reuses_one_decision_for_same_proposal(monkeypatch):
    gate = DecisionGate()
    _patch_handoff_kernel(monkeypatch, gate)
    brand = make_brand()
    _patch_brand_repository(monkeypatch, brand)

    container = SimpleNamespace(supabase_service=SimpleNamespace(client=object()))
    handoff = _make_brand_schedule_governed_handoff(container)
    proposal = SimpleNamespace(
        id="proposal-xyz",
        workspace_id="ws-1",
        params={"brand_id": "brand-1", "posting_hours": [10]},
        approved_at=object(),
        approved_by="operator-1",
    )
    task = SimpleNamespace(correlation_id="corr-2")

    first = await handoff(task=task, proposal=proposal, actor="operator-1")
    second = await handoff(task=task, proposal=proposal, actor="operator-1")

    assert first["decision_id"] == second["decision_id"]
    decisions = [
        d
        for d in gate._decisions.values()
        if d.metadata.get("decision_binding", {}).get("proposal_id") == "proposal-xyz"
    ]
    assert len(decisions) == 1


@pytest.mark.asyncio
async def test_governed_handoff_refuses_unapproved_proposal():
    container = SimpleNamespace(supabase_service=SimpleNamespace(client=object()))
    handoff = _make_brand_schedule_governed_handoff(container)
    proposal = SimpleNamespace(
        id="proposal-unapproved",
        workspace_id="ws-1",
        params={"brand_id": "brand-1", "posting_hours": [9]},
        approved_at=None,
        approved_by=None,
    )

    result = await handoff(
        task=SimpleNamespace(correlation_id="corr-3"),
        proposal=proposal,
        actor="operator-1",
    )

    assert result["status"] == "approval_required"
    assert result["reason"] == "proposal_approval_not_persisted"
