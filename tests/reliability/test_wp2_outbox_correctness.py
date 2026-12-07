"""WP2 correctness regressions: governance hold status and stale-owner fencing."""
from __future__ import annotations

import asyncio

from services.action_kernel import ActionContract, ActionKernel


class _Result:
    def __init__(self, data):
        self.data = data

    def execute(self):
        return self


class _Not:
    def __init__(self, table: "_Table") -> None:
        self.table = table

    def is_(self, column: str, value):
        self.table.filters[f"not_is:{column}"] = value
        return self.table


class _Table:
    def __init__(self, db: "RecordingDB") -> None:
        self.db = db
        self.fields = None
        self.filters: dict[str, object] = {}

    def update(self, fields):
        self.fields = dict(fields)
        return self

    def insert(self, row):
        self.db.inserts.append(dict(row))
        return self

    def select(self, *args, **kwargs):
        return self

    def eq(self, column, value):
        self.filters[column] = value
        return self

    @property
    def not_(self):
        return _Not(self)

    def is_(self, column, value):
        self.filters[column] = value
        return self

    def maybe_single(self):
        return self

    def execute(self):
        if self.fields is not None:
            self.db.updates.append(
                {"fields": dict(self.fields), "filters": dict(self.filters)}
            )
        return _Result([{"ok": True}])


class RecordingDB:
    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.inserts: list[dict] = []
        self.rpc_calls: list[tuple[str, dict]] = []

    def table(self, name):
        return _Table(self)

    def rpc(self, name, payload):
        self.rpc_calls.append((name, dict(payload)))
        return _Result(True)


class _FakeExecutor:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def execute(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "status": "succeeded",
            "execution_id": "exe-1",
            "provider_object_id": "obj-1",
            "replayed": False,
        }


def _kernel(db: RecordingDB) -> ActionKernel:
    # Pass a dummy decision gate so the shared singleton is not mutated by tests.
    return ActionKernel(db=db, allow_in_memory=False, decision_gate=object())


def _row(**overrides):
    row = {
        "intent_id": "act-1",
        "workspace_id": "ws-1",
        "action_type": "safe",
        "parameters": {},
        "risk_level": "low",
        "decision_id": None,
        "idempotency_key": "idem-1",
        "source": "test",
        "status": "processing",
        "lease_token": "tok-1",
    }
    row.update(overrides)
    return row


def test_governance_hold_persists_allowed_status_and_keeps_logical_status():
    db = RecordingDB()
    kernel = _kernel(db)
    kernel.register(
        ActionContract(
            "danger",
            risk_level="high",
            requires_approval=True,
            handler=lambda p, i: {"ok": True},
        )
    )

    result = asyncio.run(
        kernel.process_outbox_row(_row(action_type="danger", risk_level="high"))
    )

    assert result["status"] == "governance_required"
    statuses = [update["fields"].get("status") for update in db.updates]
    assert statuses == ["approval_required"]
    assert "governance_required" not in statuses


def test_worker_path_does_not_rewrite_processing_status():
    db = RecordingDB()
    kernel = _kernel(db)
    kernel.register(
        ActionContract("safe", risk_level="low", handler=lambda p, i: {"ok": True})
    )
    executor = _FakeExecutor()
    kernel.executor = executor

    result = asyncio.run(kernel.process_outbox_row(_row()))

    assert result["status"] == "succeeded"
    assert executor.calls, "executor must be invoked"
    assert [u for u in db.updates if u["fields"].get("status") == "processing"] == []
    assert any(name == "finalize_action_outbox" for name, _ in db.rpc_calls)


def test_approve_db_query_excludes_decisionless_governance_holds():
    db = RecordingDB()
    kernel = _kernel(db)

    asyncio.run(
        kernel.approve(
            workspace_id="ws-1",
            intent_id="act-1",
            approver_id="operator-1",
            approver_role="operator",
        )
    )

    filters = db.updates[-1]["filters"]
    assert filters.get("status") == "approval_required"
    assert filters.get("not_is:decision_id") == "null"


def test_approve_memory_rejects_decisionless_hold():
    kernel = ActionKernel(allow_in_memory=True)
    kernel._memory_intents["act-1"] = {
        "intent_id": "act-1",
        "workspace_id": "ws-1",
        "status": "approval_required",
        "decision_id": None,
    }

    try:
        asyncio.run(
            kernel.approve(
                workspace_id="ws-1",
                intent_id="act-1",
                approver_id="operator-1",
                approver_role="operator",
            )
        )
        assert False, "decision-less governance hold must not be approvable"
    except ValueError as exc:
        assert "decision" in str(exc).lower()
