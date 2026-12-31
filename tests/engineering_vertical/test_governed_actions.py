from types import SimpleNamespace

import pytest

from core.decision_gate import DecisionGate, DecisionSource
from services.action_kernel import ActionContract, ActionKernel
from services.kdo_engineering_governed_actions import (
    GovernedEngineeringActionError,
    execute_governed_engineering_action,
)
from services.kdo_engineering_team_events import TeamEventStore

TASK = {"tenant_id": "tenant-a", "workspace_id": "workspace-a", "task_id": "task-a"}


class FakeKernel:
    def __init__(self, result=None, contract=True, decision_gate=None):
        self.calls = []
        self.result = result or {"status": "succeeded", "execution_id": "exec-1", "intent_id": "intent-1", "action_type": "run_tests"}
        self.contract = contract
        self.decision_gate = decision_gate

    def get_contract_metadata(self, action_type):
        if not self.contract:
            return None
        return {"action_type": action_type, "risk_level": "low", "decision_action": action_type}

    async def execute(self, **kwargs):
        self.calls.append(kwargs)
        return self.result


def governance_decision(*, approved=True, decision_id="governance-decision-1"):
    return SimpleNamespace(is_approved=approved, is_blocked=not approved,
                           needs_escalation=False, decision_id=decision_id)


def _mint_test_director_decision(
    gate, *, task, action_type, parameters, agent_id, tool_name,
    risk_level, approved_by, idempotency_key,
):
    from services.governed_decision_binding import resolve_or_mint_director_decision

    scoped = dict(parameters or {})
    scoped.pop("decision_id", None)
    scoped.update({
        "tenant_id": task["tenant_id"],
        "workspace_id": task["workspace_id"],
        "task_id": task["task_id"],
        "agent_id": agent_id,
        "tool_name": tool_name,
    })
    decision_action = action_type
    effective_key = idempotency_key or (
        f"engineering:{task['tenant_id']}:{task['workspace_id']}:"
        f"{task['task_id']}:{decision_action}"
    )
    import hashlib
    consumption_key = "act_" + hashlib.sha256(
        f"{task['workspace_id']}|{effective_key}".encode()
    ).hexdigest()[:24]
    return resolve_or_mint_director_decision(
        gate,
        director_approval_id=effective_key,
        workspace_id=task["workspace_id"],
        action_name=decision_action,
        approved=True,
        approved_by=approved_by,
        source=DecisionSource.DIRECTOR_AUTO,
        risk_level=risk_level,
        reason=f"test_durable_director_approval:{approved_by}",
        parameter_digest=DecisionGate.canonical_parameter_digest(scoped),
        consumption_key=consumption_key,
        correlation_id=(
            f"director:{task['tenant_id']}:{task['workspace_id']}:"
            f"{task['task_id']}:{decision_action}:{effective_key}"
        ),
        metadata={
            "tenant_id": task["tenant_id"],
            "task_id": task["task_id"],
            "approval_record_source": "test_durable_plan_review",
        },
    )


async def director_action(**overrides):
    kwargs = dict(
        task=TASK,
        action_type="run_tests",
        parameters={},
        agent_id="test-agent",
        tool_name="pytest",
        objective="Run bounded test suite",
        director_approved=True,
        director_approved_by="director-1",
        receipt_verifier=lambda scope, receipt: True,
    )
    kwargs.update(overrides)
    if not kwargs.get("director_decision_id"):
        gate = getattr(kwargs.get("action_kernel"), "decision_gate", None)
        approver = str(kwargs.get("director_approved_by") or "").strip()
        if gate is not None and approver:
            contract = kwargs["action_kernel"].get_contract_metadata(kwargs["action_type"])
            bound = _mint_test_director_decision(
                gate,
                task=kwargs["task"],
                action_type=kwargs["action_type"],
                parameters=kwargs["parameters"],
                agent_id=kwargs["agent_id"],
                tool_name=kwargs["tool_name"],
                risk_level=str(contract.get("risk_level") or "high"),
                approved_by=approver,
                idempotency_key=kwargs.get("idempotency_key"),
            )
            kwargs["director_decision_id"] = bound.decision_id
    return await execute_governed_engineering_action(**kwargs)


@pytest.mark.asyncio
async def test_missing_director_authorization_fails_closed_before_governance():
    kernel = FakeKernel(decision_gate=DecisionGate())
    called = []

    async def should_not_call(**kwargs):
        called.append(kwargs)
        return governance_decision()

    with pytest.raises(GovernedEngineeringActionError, match="director_authorization_required"):
        await execute_governed_engineering_action(
            task=TASK, action_type="run_tests", parameters={}, agent_id="test-agent",
            tool_name="pytest", objective="Run tests", action_kernel=kernel,
            governance_deliberate=should_not_call,
        )
    assert called == []
    assert kernel.calls == []


@pytest.mark.asyncio
async def test_caller_boolean_and_approver_string_do_not_mint_authority():
    kernel = FakeKernel(decision_gate=DecisionGate())
    with pytest.raises(GovernedEngineeringActionError, match="director_decision_id_required"):
        await execute_governed_engineering_action(
            task=TASK,
            action_type="run_tests",
            parameters={},
            agent_id="test-agent",
            tool_name="pytest",
            objective="Run bounded test suite",
            action_kernel=kernel,
            director_approved=True,
            director_approved_by="director-1",
        )
    assert kernel.calls == []


@pytest.mark.asyncio
async def test_unbound_director_auto_decision_is_not_engineering_authority():
    gate = DecisionGate()
    kernel = FakeKernel(decision_gate=gate)
    unbound = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id=TASK["workspace_id"],
        action_name="run_tests",
        approved=True,
        reason="unbound decision",
        metadata={"tenant_id": TASK["tenant_id"], "task_id": TASK["task_id"]},
        parameter_digest=DecisionGate.canonical_parameter_digest({
            "tenant_id": "tenant-a",
            "workspace_id": "workspace-a",
            "task_id": "task-a",
            "agent_id": "test-agent",
            "tool_name": "pytest",
        }),
    )
    with pytest.raises(GovernedEngineeringActionError, match="durable_director_approval_binding_required"):
        await director_action(action_kernel=kernel, director_decision_id=unbound.decision_id)
    assert kernel.calls == []


@pytest.mark.asyncio
async def test_caller_cannot_substitute_a_different_director_approver():
    gate = DecisionGate()
    kernel = FakeKernel(decision_gate=gate)
    decision = _mint_test_director_decision(
        gate,
        task=TASK,
        action_type="run_tests",
        parameters={},
        agent_id="test-agent",
        tool_name="pytest",
        risk_level="low",
        approved_by="director-1",
        idempotency_key=None,
    )
    with pytest.raises(GovernedEngineeringActionError, match="director_approver_identity_mismatch"):
        await director_action(
            action_kernel=kernel,
            director_decision_id=decision.decision_id,
            director_approved_by="spoofed-reviewer",
        )
    assert kernel.calls == []


@pytest.mark.asyncio
async def test_caller_supplied_decision_id_is_not_used_as_authority():
    kernel = FakeKernel(decision_gate=DecisionGate())
    result = await director_action(action_kernel=kernel, parameters={"decision_id": "forged"})
    assert result["status"] == "succeeded"
    call = kernel.calls[0]
    assert call["decision_id"] != "forged"
    assert "decision_id" not in call["parameters"]


@pytest.mark.asyncio
async def test_unknown_action_contract_fails_before_director_or_execution():
    kernel = FakeKernel(contract=False)
    with pytest.raises(GovernedEngineeringActionError, match="registered_action_contract_required"):
        await director_action(action_kernel=kernel, action_type="unknown_action")
    assert kernel.calls == []


@pytest.mark.asyncio
async def test_director_approved_action_uses_director_decision_and_exact_scope():
    gate = DecisionGate()
    kernel = FakeKernel(decision_gate=gate)
    result = await director_action(action_kernel=kernel, parameters={"command": ["pytest"]})
    assert result["status"] == "succeeded"
    call = kernel.calls[0]
    assert call["decision_id"].startswith("dec_")
    assert call["workspace_id"] == TASK["workspace_id"]
    assert call["parameters"]["tenant_id"] == TASK["tenant_id"]
    assert "decision_id" not in call["parameters"]
    bound = gate.get(call["decision_id"])
    assert bound is not None
    assert bound.action_name == "run_tests"
    assert bound.workspace_id == "workspace-a"
    assert bound.source == DecisionSource.DIRECTOR_AUTO
    assert bound.metadata["decision_binding"]["kind"] == "director_handoff"
    assert bound.metadata["decision_binding"]["approved_by"] == "director-1"


@pytest.mark.asyncio
async def test_governance_denial_is_advisory_and_does_not_block_director_authorization():
    kernel = FakeKernel(decision_gate=DecisionGate())

    async def deny(**kwargs):
        return governance_decision(approved=False)

    result = await director_action(action_kernel=kernel, governance_deliberate=deny)
    assert result["status"] == "succeeded"
    assert result["governance_decision_id"] == "governance-decision-1"
    assert result["governance_advisory"]["approved"] is False
    assert len(kernel.calls) == 1


@pytest.mark.asyncio
async def test_governance_exception_is_advisory_when_director_authorized():
    kernel = FakeKernel(decision_gate=DecisionGate())

    async def fail(**kwargs):
        raise TimeoutError("governance unavailable")

    result = await director_action(action_kernel=kernel, governance_deliberate=fail)
    assert result["status"] == "succeeded"
    assert result["governance_advisory"] == {"error": "TimeoutError"}
    assert result["governance_decision_id"] is None
    assert len(kernel.calls) == 1


@pytest.mark.asyncio
async def test_governance_is_not_invoked_by_default():
    import services.kdo_engineering_governed_actions as bridge

    assert not hasattr(bridge, "_deliberate_action")
    kernel = FakeKernel(decision_gate=DecisionGate())
    result = await director_action(action_kernel=kernel)
    assert result["status"] == "succeeded"
    assert result["governance_decision_id"] is None
    assert result["governance_advisory"] is None
    assert len(kernel.calls) == 1


@pytest.mark.asyncio
async def test_director_decision_binding_reuses_decision_on_replay():
    kernel = FakeKernel(decision_gate=DecisionGate())
    first = await director_action(action_kernel=kernel, idempotency_key="same-key")
    replay = await director_action(action_kernel=kernel, idempotency_key="same-key")
    assert first["decision_id"] == replay["decision_id"]
    assert len(kernel.calls) == 2


@pytest.mark.asyncio
async def test_event_store_records_director_approval_and_receipt():
    store = TeamEventStore()
    result = await director_action(action_kernel=FakeKernel(decision_gate=DecisionGate()), event_store=store)
    events = store.list_events(task_id="task-a", tenant_id="tenant-a", workspace_id="workspace-a")
    assert [event["event_type"] for event in events] == [
        "governed_action_proposed", "governed_action_approved", "governed_action_receipt_verified"
    ]
    assert events[1]["actor_id"] == "director-1"
    assert events[1]["payload"]["authority"] == "director"
    assert store.verify_chain(task_id="task-a", tenant_id="tenant-a", workspace_id="workspace-a")
    assert result["status"] == "succeeded"


def _governed_kernel(called):
    gate = DecisionGate()
    kernel = ActionKernel(allow_in_memory=True, decision_gate=gate)

    async def handler(parameters, intent):
        called.append((parameters["task_id"], intent.decision_id))
        return {
            "status": "succeeded",
            "provider_object_id": "test-run-receipt-1",
            "output": {"test_exit_code": 0},
        }

    kernel.register(
        ActionContract(
            action_type="run_tests",
            risk_level="high",
            required_parameters=("task_id",),
            requires_approval=True,
            inline_with_decision=True,
            decision_action="run_tests",
            handler=handler,
        )
    )
    return kernel, gate


@pytest.mark.asyncio
async def test_real_kernel_authorizes_director_decision_without_governance_advisory():
    called = []
    kernel, gate = _governed_kernel(called)
    result = await director_action(action_kernel=kernel)
    assert result["status"] == "succeeded"
    assert result["receipt_verified"] is True
    assert result["governance_decision_id"] is None
    assert len(called) == 1
    task_id, kernel_decision_id = called[0]
    assert task_id == "task-a"
    bound = gate.get(kernel_decision_id)
    assert bound is not None
    assert bound.action_name == "run_tests"
    assert bound.workspace_id == "workspace-a"
    assert bound.source == DecisionSource.DIRECTOR_AUTO
    assert bound.metadata["decision_binding"]["kind"] == "director_handoff"


@pytest.mark.asyncio
async def test_real_kernel_authorizes_director_decision_with_governance_audit():
    called = []
    kernel, gate = _governed_kernel(called)
    store = TeamEventStore()
    result = await director_action(
        action_kernel=kernel,
        event_store=store,
        governance_deliberate=lambda **kwargs: governance_decision(),
    )
    assert result["status"] == "succeeded"
    assert result["receipt_verified"] is True
    assert len(called) == 1
    task_id, kernel_decision_id = called[0]
    assert task_id == "task-a"
    # Governance advice remains advisory evidence, persisted beside—not inside—the
    # Director authority record. The Action Kernel receives a real decision.
    assert kernel_decision_id != "governance-decision-1"
    bound = gate.get(kernel_decision_id)
    assert bound is not None
    assert bound.action_name == "run_tests"
    assert bound.workspace_id == "workspace-a"
    assert bound.metadata["decision_binding"]["kind"] == "director_handoff"
    assert "governance_decision_id" not in bound.metadata
    events = store.list_events(task_id="task-a", tenant_id="tenant-a", workspace_id="workspace-a")
    approval = next(event for event in events if event["event_type"] == "governed_action_approved")
    assert approval["payload"]["governance_decision_id"] == "governance-decision-1"
    assert approval["payload"]["governance_advisory"]["approved"] is True
    assert result["decision_id"] == kernel_decision_id
    assert result["governance_decision_id"] == "governance-decision-1"
    assert result["governance_advisory"]["approved"] is True


@pytest.mark.asyncio
async def test_real_kernel_refuses_director_decision_for_another_workspace():
    called = []
    kernel, gate = _governed_kernel(called)
    existing = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="other-workspace",
        action_name="run_tests",
        approved=True,
        reason="wrong workspace",
    )
    with pytest.raises(GovernedEngineeringActionError, match="director_decision_not_authorized"):
        await director_action(action_kernel=kernel, director_decision_id=existing.decision_id)
    assert called == []


@pytest.mark.asyncio
async def test_real_kernel_refuses_revoked_director_decision():
    called = []
    kernel, gate = _governed_kernel(called)
    existing = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="workspace-a",
        action_name="run_tests",
        approved=True,
        reason="revoked later",
        metadata={"revoked": True},
    )
    with pytest.raises(GovernedEngineeringActionError, match="director_decision_not_authorized"):
        await director_action(action_kernel=kernel, director_decision_id=existing.decision_id)
    assert called == []


@pytest.mark.asyncio
async def test_director_decision_id_is_used_without_minting():
    called = []
    kernel, gate = _governed_kernel(called)
    existing = _mint_test_director_decision(
        gate,
        task=TASK,
        action_type="run_tests",
        parameters={},
        agent_id="test-agent",
        tool_name="pytest",
        risk_level="high",
        approved_by="director-1",
        idempotency_key=None,
    )
    before = len(gate._decisions)
    result = await director_action(action_kernel=kernel, director_decision_id=existing.decision_id)
    assert result["status"] == "succeeded"
    assert result["decision_id"] == existing.decision_id
    assert len(gate._decisions) == before
    assert len(called) == 1


@pytest.mark.asyncio
async def test_success_without_authoritative_receipt_is_uncertain():
    kernel = FakeKernel(
        result={"status": "succeeded", "execution_id": "", "intent_id": ""},
        decision_gate=DecisionGate(),
    )
    result = await director_action(action_kernel=kernel)
    assert result["status"] == "uncertain"
    assert result["reconciliation_required"] is True


@pytest.mark.asyncio
async def test_kernel_response_without_canonical_receipt_verifier_is_not_success():
    kernel = FakeKernel(decision_gate=DecisionGate())
    result = await director_action(action_kernel=kernel, receipt_verifier=None)
    assert result["status"] == "uncertain"
    assert result["reason"] == "authoritative_receipt_verifier_not_configured"
    assert result["reconciliation_required"] is True


def test_missing_task_scope_fails_before_any_boundary_is_called():
    kernel = FakeKernel(decision_gate=DecisionGate())
    with pytest.raises(GovernedEngineeringActionError, match="complete_task_scope_required"):
        import asyncio
        asyncio.run(execute_governed_engineering_action(
            task={"workspace_id": "workspace-a", "task_id": "task-a"}, action_type="run_tests",
            parameters={}, agent_id="a", tool_name="pytest", objective="test", action_kernel=kernel,
        ))
    assert kernel.calls == []


@pytest.mark.asyncio
async def test_configured_kernel_database_auto_wires_authoritative_receipt_verifier():
    from tests.engineering_vertical.test_durable_receipts import DB
    kernel = FakeKernel(
        result={"status": "succeeded", "execution_id": "exe-1", "intent_id": "intent-1", "action_type": "run_tests"},
        decision_gate=DecisionGate(),
    )
    kernel.db = DB()
    result = await director_action(action_kernel=kernel)
    assert result["status"] == "succeeded"
    assert result["receipt_verified"] is True
