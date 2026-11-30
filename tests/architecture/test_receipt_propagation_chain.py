"""Receipt Propagation Invariant across the canonical execution chain.

Provider result -> ProviderReceipt -> ExternalActionExecutor -> ExecutionLedger
-> operational projection -> scheduler/workflow receipt extraction.

See docs/architecture/RECEIPT_PROPAGATION_INVARIANT.md.
"""
import asyncio
import itertools
from types import SimpleNamespace

import pytest

from services.execution_ledger import ExecutionLedger
from services.external_action_executor import ExternalActionExecutor
from services.receipt_protocol import assert_receipt_propagation, receipt_from_result

SUCCESS_WORDS = {"succeeded", "success", "ok", "completed", "done"}

_STATUSES = [None, "ok", "success", "succeeded", "completed", "error", "failed", "pending", "queued", "weird"]
_OKS = [True, False]
_IDS = [None, "", "provider-1"]
_OUTCOMES = [None, "succeeded", "failed", "uncertain", "ambiguous"]
_DELIVERY = [None, "partial", "complete"]


def _result(status, ok, object_id, outcome, delivery):
    result = {"ok": ok, "platform": "fake"}
    if status is not None:
        result["status"] = status
    if object_id is not None:
        result["post_id"] = object_id
    if outcome is not None:
        result["outcome"] = outcome
    if delivery is not None:
        result["delivery_status"] = delivery
    return result


ALL_SHAPES = [
    _result(*combo) for combo in itertools.product(_STATUSES, _OKS, _IDS, _OUTCOMES, _DELIVERY)
]


@pytest.mark.parametrize("result", ALL_SHAPES)
def test_receipt_classification_never_fabricates_success(result):
    receipt = receipt_from_result(result, provider="fake")
    object_id = result.get("post_id") or None

    if receipt.status == "succeeded":
        assert receipt.provider_object_id == object_id and object_id
        assert receipt.observed_object_id is None
    else:
        assert receipt.provider_object_id is None
        assert receipt.observed_object_id == object_id
    if result.get("outcome") in {"uncertain", "ambiguous"}:
        assert receipt.status != "succeeded"
    if result.get("delivery_status") == "partial" and result.get("outcome") != "succeeded":
        assert receipt.status != "succeeded"
    if not object_id:
        assert receipt.status != "succeeded"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Open contract question: _classify_status documents both 'explicit outcome wins' and "
        "'partial delivery is always uncertain'; receipt_from_result lets explicit 'succeeded' "
        "override partial delivery. Owner decision required (Phase 0 status semantics)."
    ),
)
def test_partial_delivery_is_uncertain_even_with_explicit_success():
    receipt = receipt_from_result(
        {"ok": True, "platform": "fake", "post_id": "fb-1", "outcome": "succeeded", "delivery_status": "partial"},
        provider="fake",
    )
    assert receipt.status == "uncertain"


def _execute(ledger, key, operation, **kwargs):
    return asyncio.run(ExternalActionExecutor(ledger).execute(
        workspace_id="ws-rpi", action="publish", idempotency_key=key,
        provider="fake", operation=operation, **kwargs,
    ))


def _ledger_record(ledger, key):
    return ledger._memory[key]


def test_authoritative_receipt_survives_executor_ledger_and_projection():
    ledger = ExecutionLedger(allow_in_memory=True)
    provider_result = {"ok": True, "platform": "fake", "post_id": "fb-123"}
    receipt = receipt_from_result(provider_result, provider="fake")

    result = _execute(ledger, "rpi-success", lambda: provider_result)
    record = _ledger_record(ledger, "rpi-success")
    projection = ExecutionLedger.operational_state(record)

    assert_receipt_propagation(receipt, result)
    assert_receipt_propagation(receipt, {"status": record.status, "provider_object_id": record.provider_object_id})
    assert_receipt_propagation(receipt, {"status": projection.status, "provider_object_id": projection.provider_object_id})
    assert result["receipt"]["provider_object_id"] == "fb-123"
    assert projection.reconciliation_required is False


def test_success_without_object_id_stays_uncertain_through_every_layer():
    ledger = ExecutionLedger(allow_in_memory=True)
    provider_result = {"ok": True, "platform": "fake"}
    receipt = receipt_from_result(provider_result, provider="fake")

    result = _execute(ledger, "rpi-no-id", lambda: provider_result)
    record = _ledger_record(ledger, "rpi-no-id")
    projection = ExecutionLedger.operational_state(record)

    for layer in (result, {"status": record.status}, {"status": projection.status}):
        assert_receipt_propagation(receipt, layer)
        assert layer["status"] == "uncertain"
    assert result["reconciliation_required"] is True
    assert projection.reconciliation_required is True
    assert record.provider_object_id is None


def test_observed_id_on_uncertain_outcome_is_not_persisted_as_terminal_truth():
    ledger = ExecutionLedger(allow_in_memory=True)
    result = _execute(
        ledger, "rpi-observed",
        lambda: {"ok": True, "platform": "fake", "post_id": "seen-1", "outcome": "uncertain"},
    )
    record = _ledger_record(ledger, "rpi-observed")

    assert result["status"] == "uncertain"
    assert record.provider_object_id is None
    assert result["receipt"]["observed_object_id"] == "seen-1"


def test_transport_exception_is_uncertain_not_failed():
    ledger = ExecutionLedger(allow_in_memory=True)

    def boom():
        raise TimeoutError("socket closed after send")

    result = _execute(ledger, "rpi-timeout", boom)

    assert result["status"] == "uncertain"
    assert result["reconciliation_required"] is True
    assert _ledger_record(ledger, "rpi-timeout").status == "uncertain"


def test_ledger_failure_after_provider_success_is_uncertain_and_keeps_receipt():
    ledger = ExecutionLedger(allow_in_memory=True)

    def fail_complete(*args, **kwargs):
        raise RuntimeError("database unavailable")

    ledger.complete = fail_complete
    result = _execute(ledger, "rpi-ledger-down", lambda: {"ok": True, "platform": "fake", "post_id": "fb-9"})

    assert result["status"] == "uncertain"
    assert result["reconciliation_required"] is True
    assert result["receipt"]["provider_object_id"] == "fb-9"


@pytest.mark.parametrize("first_result", [
    {"ok": True, "platform": "fake", "post_id": "fb-77"},
    {"ok": True, "platform": "fake"},
])
def test_terminal_or_uncertain_execution_is_never_re_executed(first_result):
    ledger = ExecutionLedger(allow_in_memory=True)
    calls = []

    def operation():
        calls.append(1)
        return first_result

    first = _execute(ledger, "rpi-replay", operation)
    second = _execute(ledger, "rpi-replay", operation)

    assert len(calls) == 1
    assert second["replayed"] is True
    assert second["status"] == first["status"]
    assert second["provider_object_id"] == first["provider_object_id"]


def _workflow_result(output):
    return SimpleNamespace(steps=[SimpleNamespace(step_name="publish", ok=True, output=output)])


def test_scheduler_receipt_extraction_preserves_provider_identity():
    from scheduler.brand_scheduler import BrandScheduler

    receipt = BrandScheduler._extract_publish_receipt(
        _workflow_result({"ok": True, "status": "succeeded", "platform_post_id": "fb-555", "page_id": "page-1"})
    )

    assert receipt["platform_post_id"] == "fb-555"
    assert receipt["page_id"] == "page-1"


@pytest.mark.parametrize("output", [
    {"ok": True, "status": "succeeded"},
    {"ok": True, "status": "uncertain"},
    {"ok": True, "queued": True, "post_id": "fb-1"},
    {"ok": False, "status": "failed", "post_id": "fb-2"},
])
def test_scheduler_never_derives_a_receipt_without_confirmed_provider_identity(output):
    from scheduler.brand_scheduler import BrandScheduler

    assert BrandScheduler._extract_publish_receipt(_workflow_result(output)) is None
