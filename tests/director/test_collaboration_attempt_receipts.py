import asyncio
from types import SimpleNamespace

import pytest

from services.director.collaboration_attempt_receipts import (
    DirectorAttemptHeld,
    call_with_receipt,
    _json_fingerprint,
)


class _Query:
    def __init__(self, db, name, params):
        self.db = db
        self.name = name
        self.params = params

    def execute(self):
        return SimpleNamespace(data=self.db.invoke(self.name, self.params))


class _ReceiptDB:
    def __init__(self):
        self.receipts = {}

    def rpc(self, name, params):
        return _Query(self, name, params)

    def invoke(self, name, p):
        key = (p.get("p_workspace_id"), p.get("p_run_id"), p.get("p_stage_key"))
        if name == "begin_director_collaboration_attempt":
            current = self.receipts.get(key)
            if current is None:
                if p.get("p_allow_create") is False:
                    raise RuntimeError("director_collaboration_attempt_not_found")
                current = {
                    "attempt_id": p["p_attempt_id"],
                    "request_fingerprint": p["p_request_fingerprint"],
                    "state": "dispatching",
                    "result_payload": None,
                }
                self.receipts[key] = current
                return {"created": True, **current}
            if (current["attempt_id"] != p["p_attempt_id"]
                    or current["request_fingerprint"] != p["p_request_fingerprint"]):
                raise RuntimeError("director_collaboration_attempt_idempotency_conflict")
            return {"created": False, **current}

        current = next(
            (value for value in self.receipts.values()
             if value["attempt_id"] == p.get("p_attempt_id")),
            None,
        )
        if current is None:
            raise RuntimeError("director_collaboration_attempt_not_found")
        if name == "complete_director_collaboration_attempt":
            if current["state"] == "result_persisted":
                if current["result_payload"] != p["p_result_payload"]:
                    raise RuntimeError("director_collaboration_attempt_result_conflict")
                return {"persisted": True, "replayed": True, "state": current["state"]}
            if current["state"] != "dispatching":
                raise RuntimeError("director_collaboration_attempt_not_dispatching")
            current.update({
                "state": "result_persisted",
                "result_payload": p["p_result_payload"],
            })
            return {"persisted": True, "replayed": False, "state": current["state"]}
        if name == "mark_director_collaboration_attempt_unknown":
            if current["state"] == "dispatching":
                current["state"] = "outcome_unknown"
            return {"state": current["state"], "attempt_id": current["attempt_id"]}
        raise AssertionError(name)


def _run(coro):
    return asyncio.run(coro)


def test_first_attempt_dispatches_once_and_persists_result():
    db = _ReceiptDB()
    calls = []

    async def provider():
        calls.append("called")
        return SimpleNamespace(
            ok=True, text="durable answer", data={"items": ["a"]},
            provider="provider-a", model="model-a", request_id="req-1",
            reason=None, finish_reason="stop", attempted=["provider-a"],
        )

    result = _run(call_with_receipt(
        db, "ws-a", "run-a", "consultation:guardian", "prompt",
        {"max_tokens": 700}, provider,
    ))

    assert calls == ["called"]
    assert result.text == "durable answer"
    receipt = db.receipts[("ws-a", "run-a", "consultation:guardian")]
    assert receipt["state"] == "result_persisted"
    assert receipt["result_payload"]["data"] == {"items": ["a"]}


def test_persisted_result_is_returned_without_provider_redispatch():
    db = _ReceiptDB()
    calls = []

    async def provider():
        calls.append("called")
        return SimpleNamespace(ok=True, text="same", data=None, provider="p", model="m")

    first = _run(call_with_receipt(
        db, "ws-a", "run-a", "comparison", "prompt", {}, provider,
    ))
    second = _run(call_with_receipt(
        db, "ws-a", "run-a", "comparison", "prompt", {}, provider,
    ))

    assert calls == ["called"]
    assert first.text == second.text == "same"
    assert second.provider == "p"


def test_dispatching_attempt_is_held_and_never_redispatched():
    db = _ReceiptDB()
    key = ("ws-a", "run-a", "recommendation")
    db.receipts[key] = {
        "attempt_id": "run-a:recommendation",
        "request_fingerprint": _json_fingerprint({
            "workspace_id": "ws-a", "run_id": "run-a", "stage_key": "recommendation",
            "prompt": "prompt", "request_context": {},
        }),
        "state": "dispatching",
        "result_payload": None,
    }
    calls = []

    async def provider():
        calls.append("called")
        return SimpleNamespace(ok=True, text="unsafe")

    with pytest.raises(DirectorAttemptHeld):
        _run(call_with_receipt(
            db, "ws-a", "run-a", "recommendation", "prompt", {}, provider,
        ))
    assert calls == []


def test_unknown_attempt_is_held_even_when_recovery_mode_requests_no_dispatch():
    db = _ReceiptDB()
    key = ("ws-a", "run-a", "synthesis")
    db.receipts[key] = {
        "attempt_id": "run-a:synthesis",
        "request_fingerprint": _json_fingerprint({
            "workspace_id": "ws-a", "run_id": "run-a", "stage_key": "synthesis",
            "prompt": "prompt", "request_context": {},
        }),
        "state": "outcome_unknown",
        "result_payload": None,
    }
    calls = []

    async def provider():
        calls.append("called")
        return SimpleNamespace(ok=True, text="unsafe")

    with pytest.raises(DirectorAttemptHeld):
        _run(call_with_receipt(
            db, "ws-a", "run-a", "synthesis", "prompt", {}, provider,
            allow_dispatch=False,
        ))
    assert calls == []


def test_missing_receipt_in_recovery_mode_does_not_create_or_dispatch():
    db = _ReceiptDB()
    calls = []

    async def provider():
        calls.append("called")
        return SimpleNamespace(ok=True, text="unsafe")

    with pytest.raises(RuntimeError, match="not_found"):
        _run(call_with_receipt(
            db, "ws-a", "run-a", "not-yet-started", "prompt", {}, provider,
            allow_dispatch=False,
        ))
    assert calls == []
    assert db.receipts == {}


def test_provider_exception_marks_attempt_unknown_and_retry_is_held():
    db = _ReceiptDB()
    calls = []

    async def provider():
        calls.append("called")
        raise TimeoutError("provider timeout")

    with pytest.raises(TimeoutError):
        _run(call_with_receipt(
            db, "ws-a", "run-a", "consultation:meta", "prompt", {}, provider,
        ))
    assert db.receipts[("ws-a", "run-a", "consultation:meta")]["state"] == "outcome_unknown"

    with pytest.raises(DirectorAttemptHeld):
        _run(call_with_receipt(
            db, "ws-a", "run-a", "consultation:meta", "prompt", {}, provider,
        ))
    assert calls == ["called"]


def test_gateway_failure_response_is_persisted_as_unknown_not_replayed():
    db = _ReceiptDB()
    calls = []

    async def provider():
        calls.append("called")
        return SimpleNamespace(ok=False, text="", provider="provider-a", model="model-a",
                               request_id="req-failed", reason="provider_unavailable")

    result = _run(call_with_receipt(
        db, "ws-a", "run-a", "consultation:ooda", "prompt", {}, provider,
    ))
    assert result.ok is False
    assert calls == ["called"]
    assert db.receipts[("ws-a", "run-a", "consultation:ooda")]["state"] == "outcome_unknown"
    with pytest.raises(DirectorAttemptHeld):
        _run(call_with_receipt(
            db, "ws-a", "run-a", "consultation:ooda", "prompt", {}, provider,
        ))
    assert calls == ["called"]


def test_recovery_without_receipt_rpc_store_never_calls_provider():
    class NoRpcDB:
        pass

    calls = []

    async def provider():
        calls.append("called")
        return SimpleNamespace(ok=True, text="unsafe")

    with pytest.raises(DirectorAttemptHeld, match="receipt_store_unavailable"):
        _run(call_with_receipt(
            NoRpcDB(), "ws-a", "run-a", "synthesis", "prompt", {}, provider,
            allow_dispatch=False,
        ))
    assert calls == []


def test_normal_dispatch_fails_closed_when_database_receipt_rpc_is_unavailable():
    class NoRpcDB:
        pass

    calls = []

    async def provider():
        calls.append("called")
        return SimpleNamespace(ok=True, text="unsafe")

    with pytest.raises(DirectorAttemptHeld, match="receipt_store_unavailable"):
        _run(call_with_receipt(
            NoRpcDB(), "ws-a", "run-a", "consultation:meta", "prompt", {}, provider,
        ))
    assert calls == []


def test_recovery_without_database_never_calls_provider():
    calls = []

    async def provider():
        calls.append("called")
        return SimpleNamespace(ok=True, text="unsafe")

    with pytest.raises(DirectorAttemptHeld, match="receipt_store_unavailable"):
        _run(call_with_receipt(
            None, "ws-a", "run-a", "synthesis", "prompt", {}, provider,
            allow_dispatch=False,
        ))
    assert calls == []
