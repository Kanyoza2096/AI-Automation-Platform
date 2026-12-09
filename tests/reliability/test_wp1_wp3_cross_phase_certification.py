"""WP4 cross-phase regression certification for WP1, WP2, and WP3.

The suite deliberately uses local fakes for the outbox and execution ledger
protocols. It does not touch a production database or a real provider.

Security invariant under test: an invalid decision must never reach a handler
through either the inline Action Kernel path or the durable outbox worker path.
"""
from __future__ import annotations

import asyncio
import hashlib
from typing import Any, Optional

import pytest

from core.decision_gate import DecisionGate, DecisionSource
from services.action_kernel import ActionContract, ActionKernel
from services.action_outbox_worker import ActionOutboxWorker
from services.director.execution_authority import (
    InMemoryMissionAuthorityStore,
    MissionAuthorityDenied,
    MissionExecutionAuthority,
)
from services.director.models import (
    Authority,
    Capability,
    ExecutionGovernanceMode,
    Risk,
    Sector,
    Status,
    Task,
)
from services.execution_ledger import ExecutionLedger
from services.external_action_executor import ExternalActionExecutor


class _Result:
    def __init__(self, data: Any) -> None:
        self.data = data

    def execute(self) -> "_Result":
        return self


class _FakeTable:
    """Small Supabase-shaped table supporting the calls used by this suite."""

    def __init__(self, db: "CertificationOutboxDB", name: str) -> None:
        self.db = db
        self.name = name
        self.mode: Optional[str] = None
        self.fields: Optional[dict[str, Any]] = None
        self.filters: dict[str, Any] = {}
        self.limit_value: Optional[int] = None

    def select(self, *args: Any, **kwargs: Any) -> "_FakeTable":
        self.mode = "select"
        return self

    def upsert(self, payload: dict[str, Any], **kwargs: Any) -> "_FakeTable":
        self.mode = "upsert"
        self.fields = dict(payload)
        return self

    def update(self, fields: dict[str, Any]) -> "_FakeTable":
        self.mode = "update"
        self.fields = dict(fields)
        return self

    def eq(self, column: str, value: Any) -> "_FakeTable":
        self.filters[column] = value
        return self

    def limit(self, value: int) -> "_FakeTable":
        self.limit_value = value
        return self

    def maybe_single(self) -> "_FakeTable":
        return self

    def execute(self) -> _Result:
        if self.name == "decisions":
            if self.mode == "upsert":
                self.db.decisions[self.fields["decision_id"]] = dict(self.fields)
                return _Result([dict(self.fields)])
            if self.mode == "select":
                key = self.filters.get("decision_id")
                row = self.db.decisions.get(key)
                return _Result([dict(row)] if row else [])
            return _Result([])

        if self.name == "action_outbox" and self.mode == "update":
            row = self.db.row
            if all(row.get(k) == v for k, v in self.filters.items()):
                row.update(self.fields or {})
                self.db.updates.append(
                    {"fields": dict(self.fields or {}), "filters": dict(self.filters)}
                )
                return _Result([dict(row)])
            return _Result([])

        return _Result([])


class CertificationOutboxDB:
    """Deterministic outbox lease model plus DecisionGate persistence."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.row = dict(row)
        self.decisions: dict[str, dict[str, Any]] = {}
        self.claimed: list[dict[str, Any]] = []
        self.finalized: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self._token = 0

    def table(self, name: str) -> _FakeTable:
        return _FakeTable(self, name)

    def rpc(self, name: str, payload: dict[str, Any]) -> _Result:
        if name == "claim_action_outbox":
            if self.row.get("status") != "pending":
                return _Result([])
            self._token += 1
            token = f"tok-{self._token}"
            self.row.update(
                {
                    "status": "processing",
                    "lease_owner": payload.get("p_worker_id"),
                    "lease_token": token,
                    "lease_expires_at": 999999,
                    "attempts": int(self.row.get("attempts", 0)) + 1,
                }
            )
            self.claimed.append(dict(self.row))
            return _Result([dict(self.row)])

        if name == "finalize_action_outbox":
            if (
                self.row.get("status") == "processing"
                and self.row.get("lease_token") == payload.get("p_lease_token")
            ):
                self.row.update(
                    {
                        "status": payload.get("p_status"),
                        "lease_owner": None,
                        "lease_token": None,
                        "lease_expires_at": None,
                        "execution_id": payload.get("p_execution_id"),
                        "provider_object_id": payload.get("p_provider_object_id"),
                        "output": payload.get("p_output"),
                        "error": payload.get("p_error"),
                    }
                )
                self.finalized.append(dict(self.row))
                return _Result(True)
            return _Result(False)

        if name == "renew_action_outbox_lease":
            return _Result(
                self.row.get("status") == "processing"
                and self.row.get("lease_token") == payload.get("p_lease_token")
            )

        return _Result(True)


def _valid_decision(gate: DecisionGate):
    return gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="ws-1",
        action_name="danger",
        approved=True,
        parameter_digest=DecisionGate.canonical_parameter_digest({}),
    )


def _invalid_decision(gate: DecisionGate, case: str) -> str:
    if case == "forged":
        return "dec_forged"
    if case == "blank":
        return "   "
    if case == "expired":
        return gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id="ws-1",
            action_name="danger",
            approved=True,
            metadata={"expires_at": "2000-01-01T00:00:00+00:00"},
        ).decision_id
    if case == "revoked":
        return gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id="ws-1",
            action_name="danger",
            approved=True,
            metadata={"revoked": True},
        ).decision_id
    if case == "wrong_action":
        return gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id="ws-1",
            action_name="other_action",
            approved=True,
        ).decision_id
    if case == "wrong_workspace":
        return gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id="ws-2",
            action_name="danger",
            approved=True,
        ).decision_id
    raise AssertionError(f"unknown case: {case}")


def _kernel(
    gate: DecisionGate,
    calls: list[int],
    *,
    db: Optional[CertificationOutboxDB] = None,
) -> ActionKernel:
    gate._get_db = lambda: None
    kernel = ActionKernel(
        db=db,
        allow_in_memory=db is None,
        decision_gate=gate,
    )
    kernel.register(
        ActionContract(
            "danger",
            risk_level="high",
            requires_approval=True,
            inline_with_decision=True,
            decision_action="danger",
            handler=lambda params, intent: calls.append(1)
            or {"ok": True, "object_id": "obj-1"},
        )
    )
    if db is not None:
        # Keep the provider-side execution ledger local and deterministic while
        # the outbox lease/finalization remains the real code path.
        kernel.executor = ExternalActionExecutor(
            ExecutionLedger(db=None, allow_in_memory=True)
        )
    return kernel


def _row(
    decision_id: Any,
    *,
    status: str = "pending",
    lease_token: Optional[str] = None,
    approved: bool = True,
    idempotency_key: str = "idem-1",
) -> dict[str, Any]:
    intent_id = "act_" + hashlib.sha256(
        f"ws-1|{idempotency_key}".encode()
    ).hexdigest()[:24]
    return {
        "intent_id": intent_id,
        "workspace_id": "ws-1",
        "action_type": "danger",
        "parameters": {},
        "risk_level": "high",
        "decision_id": decision_id,
        "idempotency_key": idempotency_key,
        "source": "wp4-certification",
        "status": status,
        "approved": approved,
        "approved_by": "operator-1" if approved else None,
        "approved_role": "operator" if approved else None,
        "approved_at": "2026-01-01T00:00:00Z" if approved else None,
        "lease_token": lease_token,
        "attempts": 0,
    }


def _mission_capability() -> Capability:
    return Capability(
        name="review_task",
        sector=Sector.HEALTH,
        description="review",
        handler=lambda _params: {"ok": True},
        authority=Authority.AUTO,
        risk=Risk.LOW,
        governance_mode=ExecutionGovernanceMode.ACTION_KERNEL,
        action_kernel_handler=lambda _params: {"ok": True},
    )


def _mission_task() -> Task:
    return Task(
        id="task-1",
        sector=Sector.HEALTH,
        description="review task",
        capability="review_task",
        authority=Authority.AUTO,
        risk=Risk.LOW,
        params={"decision_id": "dec_forged"},
        status=Status.APPROVED,
        workspace_id="ws-1",
        mission_id="mission-1",
    )



def test_governed_inline_contract_requires_decision_action() -> None:
    kernel = ActionKernel(allow_in_memory=True)
    with pytest.raises(ValueError, match="decision_action"):
        kernel.register(
            ActionContract(
                "danger",
                risk_level="high",
                requires_approval=True,
                inline_with_decision=True,
                handler=lambda params, intent: {"ok": True},
            )
        )


@pytest.mark.parametrize(
    "case",
    ["forged", "blank", "expired", "revoked", "wrong_action", "wrong_workspace"],
)
def test_invalid_decisions_never_reach_inline_handler(case: str) -> None:
    calls: list[int] = []
    gate = DecisionGate()
    decision_id = _invalid_decision(gate, case)
    kernel = _kernel(gate, calls)

    result = asyncio.run(
        kernel.execute(
            workspace_id="ws-1",
            action_type="danger",
            parameters={},
            risk_level="high",
            decision_id=decision_id,
            idempotency_key=f"inline-{case}",
            source="wp4-certification",
        )
    )

    assert result["status"] in {"approval_required", "governance_required"}
    assert calls == []


@pytest.mark.parametrize(
    "case",
    ["forged", "blank", "expired", "revoked", "wrong_action", "wrong_workspace"],
)
def test_invalid_decisions_never_reach_durable_handler(case: str) -> None:
    calls: list[int] = []
    gate = DecisionGate()
    decision_id = _invalid_decision(gate, case)
    kernel = _kernel(gate, calls)

    result = asyncio.run(
        kernel.process_outbox_row(
            _row(decision_id, idempotency_key=f"durable-{case}")
        )
    )

    assert result["status"] in {"approval_required", "governance_required"}
    assert calls == []


def test_valid_decision_executes_once_and_replays_inline() -> None:
    calls: list[int] = []
    gate = DecisionGate()
    decision = _valid_decision(gate)
    kernel = _kernel(gate, calls)

    first = asyncio.run(
        kernel.execute(
            workspace_id="ws-1",
            action_type="danger",
            parameters={},
            risk_level="high",
            decision_id=decision.decision_id,
            idempotency_key="inline-valid",
            source="wp4-certification",
        )
    )
    second = asyncio.run(
        kernel.execute(
            workspace_id="ws-1",
            action_type="danger",
            parameters={},
            risk_level="high",
            decision_id=decision.decision_id,
            idempotency_key="inline-valid",
            source="wp4-certification",
        )
    )

    assert first["status"] == "succeeded"
    assert second["status"] == "succeeded"
    assert second["replayed"] is True
    assert calls == [1]


def test_worker_valid_decision_executes_once_and_replays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    gate = DecisionGate()
    decision = _valid_decision(gate)
    db = CertificationOutboxDB(_row(decision.decision_id))
    kernel = _kernel(gate, calls, db=db)
    monkeypatch.setattr(
        "services.action_kernel.build_default_action_kernel",
        lambda db, allow_in_memory=False: kernel,
    )
    worker = ActionOutboxWorker(db=db, poll_interval=1.0)

    first = asyncio.run(worker.drain_once())
    assert first["claimed"] == 1
    assert first["published"] == 1
    assert first["results"][0]["status"] == "succeeded"
    assert calls == [1]
    assert db.row["status"] == "succeeded"
    assert db.finalized

    # Simulate a later retry of the same durable intent after a finalization
    # failure. The execution ledger must return the terminal receipt without
    # invoking the handler again.
    db.row.update(
        {
            "status": "pending",
            "lease_owner": None,
            "lease_token": None,
            "lease_expires_at": None,
            "approved": True,
        }
    )
    second = asyncio.run(worker.drain_once())
    assert second["claimed"] == 1
    assert second["results"][0]["status"] == "succeeded"
    assert second["results"][0]["replayed"] is True
    assert calls == [1]
    assert db.row["status"] == "succeeded"


def test_worker_forged_decision_holds_before_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    gate = DecisionGate()
    db = CertificationOutboxDB(_row("dec_forged"))
    kernel = _kernel(gate, calls, db=db)
    monkeypatch.setattr(
        "services.action_kernel.build_default_action_kernel",
        lambda db, allow_in_memory=False: kernel,
    )
    worker = ActionOutboxWorker(db=db, poll_interval=1.0)

    result = asyncio.run(worker.drain_once())

    assert result["claimed"] == 1
    assert result["held"] == 1
    assert result["results"][0]["status"] == "approval_required"
    assert result["results"][0]["output"]["code"] == "decision_authorization_invalid"
    assert calls == []
    assert db.row["status"] == "approval_required"
    assert db.row["approved"] is False
    assert db.finalized == []


def test_stale_lease_decision_denial_is_uncertain_without_handler() -> None:
    calls: list[int] = []
    gate = DecisionGate()
    db = CertificationOutboxDB(
        _row("dec_forged", status="processing", lease_token="live-token")
    )
    kernel = _kernel(gate, calls, db=db)

    result = asyncio.run(
        kernel.process_outbox_row(
            _row(
                "dec_forged",
                status="processing",
                lease_token="stale-token",
            )
        )
    )

    assert result["status"] == "uncertain"
    assert result["reconciliation_required"] is True
    assert calls == []
    assert db.row["status"] == "processing"
    assert db.row["lease_token"] == "live-token"


@pytest.mark.asyncio
async def test_mission_admission_and_action_gate_are_both_required() -> None:
    store = InMemoryMissionAuthorityStore()
    authority = MissionExecutionAuthority(store)
    task = _mission_task()
    capability = _mission_capability()

    with pytest.raises(MissionAuthorityDenied) as denied:
        await authority.require_task(task=task, capability=capability)
    assert denied.value.reason == "mission_admission_required"

    store.register_legacy_admission(
        {
            "workspace_id": "ws-1",
            "mission_id": "mission-1",
            "task_ids": ["task-1"],
        }
    )
    admission = await authority.require_task(task=task, capability=capability)
    assert admission.allowed is True

    calls: list[int] = []
    gate = DecisionGate()
    kernel = _kernel(gate, calls)
    result = await kernel.execute(
        workspace_id="ws-1",
        action_type="danger",
        parameters={},
        risk_level="high",
        decision_id="dec_forged",
        idempotency_key="mission-forged",
        source="wp4-certification",
    )

    assert result["status"] == "approval_required"
    assert calls == []
