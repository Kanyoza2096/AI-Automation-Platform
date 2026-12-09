"""End-to-end receipt lineage: real executor/ledger evidence vs. the verifier.

These tests exercise the real ``ExternalActionExecutor`` and
``ExecutionLedger`` against a fake database at the RPC/table boundary, then run
the real ``services.outcome_verification`` verifier over the rows that boundary
actually produced. Evidence is never hand-authored into a "perfect" shape.
"""
from __future__ import annotations

import pytest

from core.decision_gate import DecisionGate, DecisionSource
from services.action_kernel import ActionContract, ActionKernel
from services.execution_ledger import ExecutionLedger
from services.external_action_executor import ExternalActionExecutor
from services.receipt_protocol import receipt_from_result
import services.outcome_verification as verification


WORKSPACE = "11111111-1111-1111-1111-111111111111"


class _Result:
    def __init__(self, data):
        self.data = data

    def execute(self):
        return self


class _Query:
    def __init__(self, rows):
        self._rows = rows
        self._filters = {}
        self._limit = None

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self._filters[key] = value
        return self

    def limit(self, value):
        self._limit = value
        return self

    def execute(self):
        rows = [
            dict(row)
            for row in self._rows
            if all(row.get(key) == value for key, value in self._filters.items())
        ]
        if self._limit is not None:
            rows = rows[: self._limit]
        return _Result(rows)


class FakeDurableDB:
    """Fake DB implementing only the ledger RPCs and read tables we use."""

    def __init__(self):
        self.ledger_rows: dict[str, dict] = {}
        self.outbox_rows: dict[str, dict] = {}
        self._counter = 0

    def rpc(self, name, payload):
        if name == "begin_external_execution":
            key = payload["p_idempotency_key"]
            row = self.ledger_rows.get(key)
            if row is None:
                self._counter += 1
                row = {
                    "execution_id": f"exe-{self._counter}",
                    "workspace_id": payload["p_workspace_id"],
                    "action": payload["p_action"],
                    "idempotency_key": key,
                    "status": "started",
                    "attempt": 0,
                    "provider": payload.get("p_provider"),
                    "provider_request_id": None,
                    "provider_object_id": None,
                    "error": None,
                    "evidence": payload.get("p_metadata") or {},
                    "locked_by": None,
                    "locked_until": None,
                }
                self.ledger_rows[key] = row
            return _Result([dict(row)])

        if name == "claim_external_execution":
            row = self._by_execution_id(payload["p_execution_id"])
            if row is None:
                return _Result([])
            row["locked_by"] = payload["p_worker_id"]
            return _Result([dict(row)])

        if name == "renew_external_execution":
            row = self._by_execution_id(payload["p_execution_id"])
            if row is None or row["locked_by"] != payload["p_worker_id"]:
                return _Result([])
            return _Result([dict(row)])

        if name == "complete_external_execution":
            row = self._by_execution_id(payload["p_execution_id"])
            if row is None:
                return _Result([])
            row["status"] = payload["p_status"]
            row["attempt"] += 1
            row["provider_request_id"] = (
                payload.get("p_provider_request_id") or row["provider_request_id"]
            )
            row["provider_object_id"] = (
                payload.get("p_provider_object_id") or row["provider_object_id"]
            )
            row["error"] = payload.get("p_error")
            row["evidence"] = payload.get("p_evidence") or {}
            return _Result([dict(row)])

        raise AssertionError(f"unexpected rpc: {name}")

    def table(self, name):
        if name == "action_outbox":
            return _Query(list(self.outbox_rows.values()))
        if name == "external_execution_ledger":
            return _Query(list(self.ledger_rows.values()))
        raise AssertionError(f"unexpected table: {name}")

    def _by_execution_id(self, execution_id):
        for row in self.ledger_rows.values():
            if row["execution_id"] == execution_id:
                return row
        return None


@pytest.fixture
def recorded(monkeypatch):
    calls = []

    async def fake_record(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "verified": True}

    monkeypatch.setattr(verification, "record_action_outcome", fake_record)
    return calls


async def _execute(
    db,
    *,
    action="action.send_email",
    key="idem-1",
    metadata=None,
    result=None,
):
    executor = ExternalActionExecutor(ExecutionLedger(db=db))
    return await executor.execute(
        workspace_id=WORKSPACE,
        action=action,
        idempotency_key=key,
        provider="action:send",
        operation=lambda: result if result is not None else {"ok": True, "object_id": "provider-obj-1"},
        metadata=metadata,
    )


def _outbox(execution_id, *, intent_id="intent-1", key="idem-1", status="succeeded"):
    return {
        "intent_id": intent_id,
        "workspace_id": WORKSPACE,
        "decision_id": "dec-1",
        "correlation_id": "corr-1",
        "action_type": "send_email",
        "status": status,
        "execution_id": execution_id,
        "idempotency_key": key,
    }


@pytest.mark.asyncio
async def test_real_executor_evidence_is_accepted_by_verifier(recorded):
    db = FakeDurableDB()
    result = await _execute(
        db,
        metadata={
            "intent_id": "intent-1",
            "decision_id": "dec-1",
            "correlation_id": "corr-1",
        },
    )
    assert result["status"] == "succeeded"

    row = db.ledger_rows["idem-1"]
    evidence = row["evidence"]
    # Canonical, unprefixed action type plus full server-side lineage.
    assert evidence["action_type"] == "send_email"
    assert evidence["execution_id"] == result["execution_id"]
    assert evidence["idempotency_key"] == "idem-1"
    assert evidence["intent_id"] == "intent-1"
    assert evidence["decision_id"] == "dec-1"
    assert evidence["correlation_id"] == "corr-1"
    assert evidence["provider_object_id"] == "provider-obj-1"
    assert evidence["status"] == "succeeded"
    assert evidence["receipt_verified"] is True

    db.outbox_rows["intent-1"] = _outbox(result["execution_id"])
    verified = await verification.verify_and_record_outcome(
        db=db, workspace_id=WORKSPACE, intent_id="intent-1"
    )

    assert verified["verified"] is True
    assert recorded[0]["outcome"] == "success"
    assert recorded[0]["score"] is None
    assert recorded[0]["outcome_kind"] == "execution_receipt"
    assert recorded[0]["metadata"]["business_outcome_verified"] is False
    assert recorded[0]["provenance"]["provider_object_id"] == "provider-obj-1"
    assert verified["trusted_record"].execution_id == result["execution_id"]
    assert verified["trusted_record"].outcome_kind == "execution_receipt"
    assert verified["trusted_record"].business_outcome_verified is False


@pytest.mark.asyncio
async def test_metadata_cannot_inject_receipt_proof_fields(recorded):
    db = FakeDurableDB()
    await _execute(
        db,
        metadata={
            "intent_id": "intent-1",
            "decision_id": "dec-1",
            "correlation_id": "corr-1",
            # Caller-supplied attempts to forge proof fields must be ignored.
            "status": "succeeded",
            "receipt_verified": True,
            "provider_object_id": "forged-obj",
            "action_type": "forged_action",
            "execution_id": "exe-forged",
        },
        result={"ok": False, "error": "provider rejected"},
    )

    evidence = db.ledger_rows["idem-1"]["evidence"]
    assert evidence["action_type"] == "send_email"
    assert evidence["execution_id"] == "exe-1"
    assert evidence["provider_object_id"] is None
    assert evidence["status"] == "failed"
    assert evidence["receipt_verified"] is False


@pytest.mark.asyncio
async def test_real_kernel_durable_path_produces_verifiable_receipt(recorded):
    db = FakeDurableDB()
    gate = DecisionGate()
    parameters = {"to": "a@example.com"}
    decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id=WORKSPACE,
        action_name="send_email",
        approved=True,
        parameter_digest=gate.canonical_parameter_digest(parameters),
    )
    kernel = ActionKernel(db=None, allow_in_memory=True, decision_gate=gate)
    kernel.register(
        ActionContract(
            "send_email",
            risk_level="high",
            requires_approval=True,
            handler=lambda _p, _i: {"ok": True, "object_id": "provider-obj-9"},
        )
    )
    kernel.executor = ExternalActionExecutor(ExecutionLedger(db=db))

    queued = await kernel.enqueue(
        workspace_id=WORKSPACE,
        action_type="send_email",
        parameters=parameters,
        risk_level="high",
        decision_id=decision.decision_id,
        idempotency_key="idem-kernel",
    )
    await kernel.approve(
        workspace_id=WORKSPACE,
        intent_id=queued["intent_id"],
        approver_id="operator-1",
        approver_role="operator",
    )
    result = await kernel.process_outbox_row(kernel._memory_intents[queued["intent_id"]])
    assert result["status"] == "succeeded"

    row = kernel._memory_intents[queued["intent_id"]]
    db.outbox_rows[queued["intent_id"]] = {
        "intent_id": queued["intent_id"],
        "workspace_id": WORKSPACE,
        "decision_id": decision.decision_id,
        "correlation_id": row["correlation_id"],
        "action_type": "send_email",
        "status": "succeeded",
        "execution_id": result["execution_id"],
        "idempotency_key": row["idempotency_key"],
    }

    ledger_row = db.ledger_rows[row["idempotency_key"]]
    # The kernel's action.<type> and the outbox's bare type bind canonically.
    assert ledger_row["action"] == "action.send_email"
    assert ledger_row["evidence"]["action_type"] == "send_email"

    verified = await verification.verify_and_record_outcome(
        db=db,
        workspace_id=WORKSPACE,
        intent_id=queued["intent_id"],
        outcome="success",
        decision_id=decision.decision_id,
        correlation_id=row["correlation_id"],
    )
    assert verified["verified"] is True
    assert recorded[0]["provenance"]["intent_id"] == queued["intent_id"]


@pytest.mark.asyncio
async def test_tampered_lineage_in_real_evidence_fails_closed(recorded):
    db = FakeDurableDB()
    result = await _execute(
        db,
        metadata={
            "intent_id": "intent-1",
            "decision_id": "dec-1",
            "correlation_id": "corr-1",
        },
    )
    db.outbox_rows["intent-1"] = _outbox(result["execution_id"])

    db.ledger_rows["idem-1"]["evidence"]["decision_id"] = "dec-attacker"
    with pytest.raises(
        verification.OutcomeVerificationError, match="ledger_decision_lineage_mismatch"
    ):
        await verification.verify_and_record_outcome(
            db=db, workspace_id=WORKSPACE, intent_id="intent-1", outcome="success"
        )
    assert recorded == []


@pytest.mark.asyncio
async def test_legacy_caller_without_lineage_is_unverified(recorded):
    db = FakeDurableDB()
    result = await _execute(db, metadata={"platform": "legacy"})
    assert result["status"] == "succeeded"
    assert "intent_id" not in db.ledger_rows["idem-1"]["evidence"]

    db.outbox_rows["intent-1"] = _outbox(result["execution_id"])
    with pytest.raises(
        verification.OutcomeVerificationError, match="ledger_intent_lineage_mismatch"
    ):
        await verification.verify_and_record_outcome(
            db=db, workspace_id=WORKSPACE, intent_id="intent-1", outcome="success"
        )
    assert recorded == []


@pytest.mark.asyncio
async def test_missing_ledger_idempotency_key_is_not_inferred(recorded):
    db = FakeDurableDB()
    result = await _execute(
        db,
        metadata={
            "intent_id": "intent-1",
            "decision_id": "dec-1",
            "correlation_id": "corr-1",
        },
    )
    db.outbox_rows["intent-1"] = _outbox(result["execution_id"])
    db.ledger_rows["idem-1"]["idempotency_key"] = ""

    with pytest.raises(
        verification.OutcomeVerificationError, match="ledger_idempotency_missing"
    ):
        await verification.verify_and_record_outcome(
            db=db, workspace_id=WORKSPACE, intent_id="intent-1", outcome="success"
        )
    assert recorded == []


@pytest.mark.asyncio
async def test_success_without_provider_object_id_is_uncertain_and_unverified(recorded):
    db = FakeDurableDB()
    result = await _execute(
        db,
        metadata={
            "intent_id": "intent-1",
            "decision_id": "dec-1",
            "correlation_id": "corr-1",
        },
        result={"ok": True},
    )
    assert result["status"] == "uncertain"
    evidence = db.ledger_rows["idem-1"]["evidence"]
    assert evidence["receipt_verified"] is False
    assert evidence["provider_object_id"] is None

    db.outbox_rows["intent-1"] = _outbox(
        result["execution_id"], status="reconciliation_required"
    )
    with pytest.raises(
        verification.OutcomeVerificationError, match="outbox_not_terminal_success"
    ):
        await verification.verify_and_record_outcome(
            db=db, workspace_id=WORKSPACE, intent_id="intent-1", outcome="success"
        )
    assert recorded == []


@pytest.mark.asyncio
async def test_replayed_uncertain_receipt_is_not_a_new_success(recorded):
    db = FakeDurableDB()
    metadata = {
        "intent_id": "intent-1",
        "decision_id": "dec-1",
        "correlation_id": "corr-1",
    }

    def _timeout():
        raise TimeoutError("provider timeout after commit")

    executor = ExternalActionExecutor(ExecutionLedger(db=db))
    first = await executor.execute(
        workspace_id=WORKSPACE,
        action="action.send_email",
        idempotency_key="idem-1",
        provider="action:send",
        operation=_timeout,
        metadata=metadata,
    )
    assert first["status"] == "uncertain"
    replay = await executor.execute(
        workspace_id=WORKSPACE,
        action="action.send_email",
        idempotency_key="idem-1",
        provider="action:send",
        operation=lambda: {"ok": True, "object_id": "late-obj"},
        metadata=metadata,
    )
    assert replay["replayed"] is True
    assert replay["status"] == "uncertain"
    assert db.ledger_rows["idem-1"]["evidence"]["receipt_verified"] is False

    db.outbox_rows["intent-1"] = _outbox(
        first["execution_id"], status="reconciliation_required"
    )
    with pytest.raises(
        verification.OutcomeVerificationError, match="outbox_not_terminal_success"
    ):
        await verification.verify_and_record_outcome(
            db=db, workspace_id=WORKSPACE, intent_id="intent-1", outcome="success"
        )
    assert recorded == []


@pytest.mark.asyncio
async def test_action_kernel_metadata_cannot_override_authoritative_receipt_lineage(recorded):
    db = FakeDurableDB()
    gate = DecisionGate()
    parameters = {"to": "a@example.com"}
    decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id=WORKSPACE,
        action_name="send_email",
        approved=True,
        parameter_digest=gate.canonical_parameter_digest(parameters),
    )
    kernel = ActionKernel(db=None, allow_in_memory=True, decision_gate=gate)
    kernel.register(
        ActionContract(
            "send_email",
            risk_level="high",
            requires_approval=True,
            inline_with_decision=True,
            decision_action="send_email",
            handler=lambda _parameters, _intent: {
                "ok": True,
                "object_id": "provider-obj-kernel",
            },
        )
    )
    kernel.executor = ExternalActionExecutor(ExecutionLedger(db=db))

    result = await kernel.execute(
        workspace_id=WORKSPACE,
        action_type="send_email",
        parameters=parameters,
        risk_level="high",
        decision_id=decision.decision_id,
        correlation_id="corr-kernel-authoritative",
        idempotency_key="idem-kernel-authoritative",
        metadata={
            "intent_id": "forged-intent",
            "decision_id": "forged-decision",
            "correlation_id": "forged-correlation",
            "source": "forged-source",
        },
    )

    assert result["status"] == "succeeded"
    evidence = db.ledger_rows["idem-kernel-authoritative"]["evidence"]
    intent = kernel._memory_intents[result["intent_id"]]
    assert evidence["intent_id"] == result["intent_id"]
    assert evidence["decision_id"] == decision.decision_id
    assert evidence["correlation_id"] == intent["correlation_id"]
    assert evidence["correlation_id"] == "corr-kernel-authoritative"


def test_explicit_partial_provider_outcome_is_not_promoted_to_success():
    receipt = receipt_from_result(
        {
            "ok": True,
            "outcome": "partial",
            "post_id": "provider-object-partial",
        },
        provider="test-provider",
    )

    assert receipt.status == "uncertain"
    assert receipt.provider_object_id is None
    assert receipt.observed_object_id == "provider-object-partial"
    assert receipt.authoritative is False
    assert receipt.metadata["partial_delivery"] is True


@pytest.mark.asyncio
async def test_caller_cannot_relabel_execution_receipt_or_supply_business_score(recorded):
    db = FakeDurableDB()
    result = await _execute(
        db,
        metadata={
            "intent_id": "intent-1",
            "decision_id": "dec-1",
            "correlation_id": "corr-1",
        },
    )
    db.outbox_rows["intent-1"] = _outbox(result["execution_id"])

    with pytest.raises(
        verification.OutcomeVerificationError, match="caller_outcome_mismatch"
    ):
        await verification.verify_and_record_outcome(
            db=db, workspace_id=WORKSPACE, intent_id="intent-1", outcome="failure"
        )
    with pytest.raises(
        verification.OutcomeVerificationError,
        match="execution_receipt_cannot_set_business_score",
    ):
        await verification.verify_and_record_outcome(
            db=db, workspace_id=WORKSPACE, intent_id="intent-1", score=0.99
        )

    assert recorded == []
