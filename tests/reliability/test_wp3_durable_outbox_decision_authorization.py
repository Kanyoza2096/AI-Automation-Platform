"""Durable outbox DecisionGate authorization regressions.

Approval metadata and a non-blank decision id are references, never authority.
Every governed durable action must be revalidated by the authoritative
DecisionGate immediately before handler execution.
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

import pytest

from core.decision_gate import DecisionGate, DecisionGateError, DecisionSource
from services.action_kernel import ActionContract, ActionKernel


class _Result:
    def __init__(self, data: Any) -> None:
        self.data = data

    def execute(self) -> "_Result":
        return self


class _Not:
    def __init__(self, table: "_Table") -> None:
        self.table = table

    def is_(self, column: str, value: Any) -> "_Table":
        self.table.filters[f"not_is:{column}"] = value
        return self.table


class _Table:
    def __init__(self, db: "_RecordingDB") -> None:
        self.db = db
        self.fields: Optional[dict[str, Any]] = None
        self.filters: dict[str, Any] = {}
        self.is_select = False

    def select(self, *args: Any, **kwargs: Any) -> "_Table":
        self.is_select = True
        return self

    def update(self, fields: dict[str, Any]) -> "_Table":
        self.fields = dict(fields)
        return self

    def eq(self, column: str, value: Any) -> "_Table":
        self.filters[column] = value
        return self

    def maybe_single(self) -> "_Table":
        return self

    @property
    def not_(self) -> _Not:
        return _Not(self)

    def execute(self) -> _Result:
        if self.is_select:
            return _Result(self.db.select_data)
        self.db.updates.append(
            {"fields": dict(self.fields or {}), "filters": dict(self.filters)}
        )
        return _Result(self.db.update_data)


class _RecordingDB:
    def __init__(self) -> None:
        self.select_data: Any = None
        self.update_data: Any = [{"ok": True}]
        self.updates: list[dict[str, Any]] = []

    def table(self, name: str) -> _Table:
        return _Table(self)


class _RaisingGate:
    def require_for_action(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("decision store unavailable")


def _issue(
    gate: DecisionGate,
    *,
    action_name: str = "danger",
    workspace_id: str = "ws-1",
    approved: bool = True,
    metadata: Optional[dict[str, Any]] = None,
    parameters: Optional[dict[str, Any]] = None,
):
    return gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id=workspace_id,
        action_name=action_name,
        approved=approved,
        parameter_digest=DecisionGate.canonical_parameter_digest(parameters or {}),
        metadata=dict(metadata or {}),
    )


def _kernel(
    *,
    gate: Any,
    action_type: str = "danger",
    calls: Optional[list[int]] = None,
    db: Optional[_RecordingDB] = None,
) -> ActionKernel:
    calls = calls if calls is not None else []
    kernel = ActionKernel(db=db, allow_in_memory=db is None, decision_gate=gate)
    kernel.register(
        ActionContract(
            action_type,
            risk_level="high",
            requires_approval=True,
            handler=lambda p, i: calls.append(1)
            or {"ok": True, "object_id": "obj-1"},
        )
    )
    return kernel


def _row(
    *,
    decision_id: Any,
    action_type: str = "danger",
    workspace_id: str = "ws-1",
    lease_token: Optional[str] = "lease-1",
    parameters: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    return {
        "intent_id": "act-1",
        "workspace_id": workspace_id,
        "action_type": action_type,
        "parameters": parameters or {},
        "risk_level": "high",
        "decision_id": decision_id,
        "idempotency_key": "idem-1",
        "source": "test",
        "status": "processing",
        "lease_token": lease_token,
        "approved": True,
        "approved_by": "operator-1",
        "approved_role": "operator",
        "approved_at": "2026-01-01T00:00:00+00:00",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision_id",
    ["dec_forged", "dec_missing", "species_override:bad"],
)
async def test_forged_nonexistent_or_malformed_decision_is_rejected(decision_id: str):
    calls: list[int] = []
    gate = DecisionGate()
    kernel = _kernel(gate=gate, calls=calls)

    result = await kernel.process_outbox_row(_row(decision_id=decision_id))

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert calls == []


@pytest.mark.asyncio
async def test_blank_or_whitespace_decision_is_rejected():
    calls: list[int] = []
    kernel = _kernel(gate=DecisionGate(), calls=calls)

    result = await kernel.process_outbox_row(_row(decision_id="   "))

    assert result["status"] == "governance_required"
    assert calls == []


@pytest.mark.asyncio
async def test_expired_decision_is_rejected():
    calls: list[int] = []
    gate = DecisionGate()
    decision = _issue(
        gate, metadata={"expires_at": "2000-01-01T00:00:00+00:00"}
    )
    kernel = _kernel(gate=gate, calls=calls)

    result = await kernel.process_outbox_row(_row(decision_id=decision.decision_id))

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert "expired" in result["output"]["reason"].lower()
    assert calls == []


@pytest.mark.asyncio
async def test_revoked_decision_is_rejected():
    calls: list[int] = []
    gate = DecisionGate()
    decision = _issue(gate, metadata={"revoked": True})
    kernel = _kernel(gate=gate, calls=calls)

    result = await kernel.process_outbox_row(_row(decision_id=decision.decision_id))

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert "revoked" in result["output"]["reason"].lower()
    assert calls == []


@pytest.mark.asyncio
async def test_wrong_action_decision_is_rejected():
    calls: list[int] = []
    gate = DecisionGate()
    decision = _issue(gate, action_name="some_other_action")
    kernel = _kernel(gate=gate, calls=calls)

    result = await kernel.process_outbox_row(_row(decision_id=decision.decision_id))

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert calls == []


@pytest.mark.asyncio
async def test_cross_workspace_decision_is_rejected():
    calls: list[int] = []
    gate = DecisionGate()
    decision = _issue(gate, workspace_id="ws-other")
    kernel = _kernel(gate=gate, calls=calls)

    result = await kernel.process_outbox_row(_row(decision_id=decision.decision_id))

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert calls == []


@pytest.mark.asyncio
async def test_gate_exception_fails_closed():
    calls: list[int] = []
    kernel = _kernel(gate=_RaisingGate(), calls=calls)

    result = await kernel.process_outbox_row(_row(decision_id="dec-any"))

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert calls == []


@pytest.mark.asyncio
async def test_gate_unavailable_fails_closed():
    calls: list[int] = []
    kernel = _kernel(gate=object(), calls=calls)

    result = await kernel.process_outbox_row(_row(decision_id="dec-any"))

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert calls == []


@pytest.mark.asyncio
async def test_parameter_decision_mismatch_is_rejected():
    calls: list[int] = []
    gate = DecisionGate()
    decision = _issue(gate)
    kernel = _kernel(gate=gate, calls=calls)

    result = await kernel.process_outbox_row(
        _row(
            decision_id=decision.decision_id,
            parameters={"decision_id": "dec_other"},
        )
    )

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert "binding mismatch" in result["output"]["reason"].lower()
    assert calls == []


@pytest.mark.asyncio
async def test_valid_decision_executes_handler_once():
    calls: list[int] = []
    gate = DecisionGate()
    decision = _issue(gate)
    kernel = _kernel(gate=gate, calls=calls)

    result = await kernel.process_outbox_row(_row(decision_id=decision.decision_id))

    assert result["status"] == "succeeded"
    assert calls == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata,action_name,workspace_id",
    [
        ({"expires_at": "2000-01-01T00:00:00+00:00"}, "danger", "ws-1"),
        ({"revoked": True}, "danger", "ws-1"),
        ({}, "some_other_action", "ws-1"),
        ({}, "danger", "ws-other"),
    ],
)
async def test_approval_rejects_invalid_decisions(
    metadata: dict[str, Any], action_name: str, workspace_id: str
):
    calls: list[int] = []
    gate = DecisionGate()
    decision = _issue(
        gate,
        action_name=action_name,
        workspace_id=workspace_id,
        metadata=metadata,
    )
    kernel = _kernel(gate=gate, calls=calls)
    queued = await kernel.enqueue(
        workspace_id="ws-1",
        action_type="danger",
        risk_level="high",
        decision_id=decision.decision_id,
        idempotency_key="approval-invalid",
    )

    with pytest.raises(DecisionGateError):
        await kernel.approve(
            workspace_id="ws-1",
            intent_id=queued["intent_id"],
            approver_id="operator-1",
            approver_role="operator",
        )

    assert kernel._memory_intents[queued["intent_id"]]["status"] == "approval_required"
    assert kernel._memory_intents[queued["intent_id"]]["approved"] is False
    assert calls == []


@pytest.mark.asyncio
async def test_approval_rejects_forged_decision():
    calls: list[int] = []
    kernel = _kernel(gate=DecisionGate(), calls=calls)
    queued = await kernel.enqueue(
        workspace_id="ws-1",
        action_type="danger",
        risk_level="high",
        decision_id="dec_forged",
        idempotency_key="approval-forged",
    )

    with pytest.raises(DecisionGateError):
        await kernel.approve(
            workspace_id="ws-1",
            intent_id=queued["intent_id"],
            approver_id="operator-1",
            approver_role="operator",
        )

    assert kernel._memory_intents[queued["intent_id"]]["status"] == "approval_required"
    assert calls == []


@pytest.mark.asyncio
async def test_approval_rejects_parameter_decision_mismatch():
    calls: list[int] = []
    gate = DecisionGate()
    decision = _issue(gate)
    kernel = _kernel(gate=gate, calls=calls)
    queued = await kernel.enqueue(
        workspace_id="ws-1",
        action_type="danger",
        risk_level="high",
        decision_id=decision.decision_id,
        parameters={"decision_id": "dec_other"},
        idempotency_key="approval-binding-mismatch",
    )

    with pytest.raises(DecisionGateError):
        await kernel.approve(
            workspace_id="ws-1",
            intent_id=queued["intent_id"],
            approver_id="operator-1",
            approver_role="operator",
        )

    assert kernel._memory_intents[queued["intent_id"]]["status"] == "approval_required"
    assert calls == []


@pytest.mark.asyncio
async def test_execution_revalidates_decision_after_approval_revocation():
    calls: list[int] = []
    gate = DecisionGate()
    decision = _issue(gate)
    kernel = _kernel(gate=gate, calls=calls)
    queued = await kernel.enqueue(
        workspace_id="ws-1",
        action_type="danger",
        risk_level="high",
        decision_id=decision.decision_id,
        idempotency_key="revoked-after-approval",
    )
    await kernel.approve(
        workspace_id="ws-1",
        intent_id=queued["intent_id"],
        approver_id="operator-1",
        approver_role="operator",
    )

    decision.metadata["revoked"] = True
    result = await kernel.process_outbox_row(
        kernel._memory_intents[queued["intent_id"]]
    )

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert calls == []


def test_db_approval_rejects_invalid_decision_before_update():
    db = _RecordingDB()
    db.select_data = {
        "intent_id": "act-1",
        "workspace_id": "ws-1",
        "action_type": "danger",
        "risk_level": "high",
        "decision_id": "dec_forged",
        "status": "approval_required",
    }
    kernel = _kernel(gate=DecisionGate(), db=db)

    with pytest.raises(DecisionGateError):
        asyncio.run(
            kernel.approve(
                workspace_id="ws-1",
                intent_id="act-1",
                approver_id="operator-1",
                approver_role="operator",
            )
        )

    assert db.updates == []


def test_db_approval_rejects_parameter_decision_mismatch():
    db = _RecordingDB()
    gate = DecisionGate()
    decision = _issue(gate)
    db.select_data = {
        "intent_id": "act-1",
        "workspace_id": "ws-1",
        "action_type": "danger",
        "risk_level": "high",
        "decision_id": decision.decision_id,
        "parameters": {"decision_id": "dec_other"},
        "status": "approval_required",
    }
    kernel = _kernel(gate=gate, db=db)

    with pytest.raises(DecisionGateError):
        asyncio.run(
            kernel.approve(
                workspace_id="ws-1",
                intent_id="act-1",
                approver_id="operator-1",
                approver_role="operator",
            )
        )

    assert db.updates == []


def test_db_decision_hold_is_lease_fenced():
    db = _RecordingDB()
    db.update_data = []
    kernel = _kernel(gate=DecisionGate(), db=db)

    result = asyncio.run(
        kernel.process_outbox_row(_row(decision_id="dec_forged", lease_token="lease-1"))
    )

    assert result["status"] == "uncertain"
    assert result["reconciliation_required"] is True
    assert db.updates
    filters = db.updates[-1]["filters"]
    assert filters["status"] == "processing"
    assert filters["lease_token"] == "lease-1"


def test_db_decision_hold_uses_lease_fenced_status():
    db = _RecordingDB()
    kernel = _kernel(gate=DecisionGate(), db=db)

    result = asyncio.run(
        kernel.process_outbox_row(_row(decision_id="dec_forged", lease_token="lease-1"))
    )

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert db.updates[-1]["fields"]["status"] == "approval_required"
    assert db.updates[-1]["filters"]["status"] == "processing"
    assert db.updates[-1]["filters"]["lease_token"] == "lease-1"


# ── Parameter-bound durable decisions (approve + outbox execution) ─────────


@pytest.mark.asyncio
async def test_memory_approval_accepts_parameter_bound_decision():
    calls: list[int] = []
    gate = DecisionGate()
    parameters = {"to": "a@example.com", "body": "hello"}
    decision = _issue(gate, parameters=parameters)
    kernel = _kernel(gate=gate, calls=calls)

    queued = await kernel.enqueue(
        workspace_id="ws-1",
        action_type="danger",
        parameters=parameters,
        risk_level="high",
        decision_id=decision.decision_id,
        idempotency_key="bound-approval",
    )
    approved = await kernel.approve(
        workspace_id="ws-1",
        intent_id=queued["intent_id"],
        approver_id="operator-1",
        approver_role="operator",
    )

    assert approved["status"] == "pending"
    assert kernel._memory_intents[queued["intent_id"]]["approved"] is True


@pytest.mark.asyncio
async def test_memory_approval_rejects_tampered_payload():
    calls: list[int] = []
    gate = DecisionGate()
    parameters = {"to": "a@example.com", "body": "hello"}
    decision = _issue(gate, parameters=parameters)
    kernel = _kernel(gate=gate, calls=calls)

    queued = await kernel.enqueue(
        workspace_id="ws-1",
        action_type="danger",
        parameters=parameters,
        risk_level="high",
        decision_id=decision.decision_id,
        idempotency_key="bound-approval-tamper",
    )
    kernel._memory_intents[queued["intent_id"]]["parameters"]["to"] = "attacker@example.com"

    with pytest.raises(DecisionGateError, match="parameter binding"):
        await kernel.approve(
            workspace_id="ws-1",
            intent_id=queued["intent_id"],
            approver_id="operator-1",
            approver_role="operator",
        )

    row = kernel._memory_intents[queued["intent_id"]]
    assert row["status"] == "approval_required"
    assert row["approved"] is False
    assert calls == []


@pytest.mark.asyncio
async def test_outbox_execution_rejects_tampered_payload_after_approval():
    calls: list[int] = []
    gate = DecisionGate()
    parameters = {"to": "a@example.com", "body": "hello"}
    decision = _issue(gate, parameters=parameters)
    kernel = _kernel(gate=gate, calls=calls)

    queued = await kernel.enqueue(
        workspace_id="ws-1",
        action_type="danger",
        parameters=parameters,
        risk_level="high",
        decision_id=decision.decision_id,
        idempotency_key="bound-exec-tamper",
    )
    await kernel.approve(
        workspace_id="ws-1",
        intent_id=queued["intent_id"],
        approver_id="operator-1",
        approver_role="operator",
    )
    row = dict(kernel._memory_intents[queued["intent_id"]])
    row["parameters"] = {**row["parameters"], "to": "attacker@example.com"}

    result = await kernel.process_outbox_row(row)

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert "parameter binding" in result["output"]["reason"].lower()
    assert calls == []


@pytest.mark.asyncio
async def test_outbox_execution_accepts_bound_payload_after_approval():
    calls: list[int] = []
    gate = DecisionGate()
    parameters = {"to": "a@example.com", "body": "hello"}
    decision = _issue(gate, parameters=parameters)
    kernel = _kernel(gate=gate, calls=calls)

    queued = await kernel.enqueue(
        workspace_id="ws-1",
        action_type="danger",
        parameters=parameters,
        risk_level="high",
        decision_id=decision.decision_id,
        idempotency_key="bound-exec-ok",
    )
    await kernel.approve(
        workspace_id="ws-1",
        intent_id=queued["intent_id"],
        approver_id="operator-1",
        approver_role="operator",
    )
    result = await kernel.process_outbox_row(
        kernel._memory_intents[queued["intent_id"]]
    )

    assert result["status"] == "succeeded"
    assert calls == [1]


def test_db_approval_accepts_parameter_bound_decision():
    db = _RecordingDB()
    gate = DecisionGate()
    parameters = {"to": "a@example.com", "body": "hello"}
    decision = _issue(gate, parameters=parameters)
    db.select_data = {
        "intent_id": "act-1",
        "workspace_id": "ws-1",
        "action_type": "danger",
        "risk_level": "high",
        "decision_id": decision.decision_id,
        "parameters": parameters,
        "status": "approval_required",
    }
    kernel = _kernel(gate=gate, db=db)

    approved = asyncio.run(
        kernel.approve(
            workspace_id="ws-1",
            intent_id="act-1",
            approver_id="operator-1",
            approver_role="operator",
        )
    )

    assert approved["status"] == "pending"
    assert len(db.updates) == 1
    assert db.updates[0]["fields"]["approved"] is True


def test_db_approval_rejects_tampered_bound_payload():
    db = _RecordingDB()
    gate = DecisionGate()
    decision = _issue(gate, parameters={"to": "a@example.com", "body": "hello"})
    db.select_data = {
        "intent_id": "act-1",
        "workspace_id": "ws-1",
        "action_type": "danger",
        "risk_level": "high",
        "decision_id": decision.decision_id,
        "parameters": {"to": "attacker@example.com", "body": "hello"},
        "status": "approval_required",
    }
    kernel = _kernel(gate=gate, db=db)

    with pytest.raises(DecisionGateError, match="parameter binding"):
        asyncio.run(
            kernel.approve(
                workspace_id="ws-1",
                intent_id="act-1",
                approver_id="operator-1",
                approver_role="operator",
            )
        )

    assert db.updates == []
