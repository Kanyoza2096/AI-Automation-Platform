"""Durable, workspace-scoped receipts for legacy Director provider attempts.

A persisted dispatching receipt is a one-way safety boundary: after a process
restart it is held as outcome_unknown and is never dispatched again
automatically. Only a previously persisted result may be returned during
recovery.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace
from typing import Any, Awaitable, Callable


class DirectorAttemptHeld(RuntimeError):
    """An attempt exists but has no durable result; do not redispatch it."""


def _json_fingerprint(value: Any) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _rpc_data(response: Any) -> dict[str, Any]:
    data = getattr(response, "data", None)
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        raise RuntimeError("director_attempt_rpc_receipt_missing")
    return data


async def _rpc(db: Any, name: str, params: dict[str, Any]) -> dict[str, Any]:
    response = await asyncio.to_thread(lambda: db.rpc(name, params).execute())
    return _rpc_data(response)


def _serialize_result(result: Any) -> dict[str, Any]:
    receipt = getattr(result, "ai_receipt", None)
    usage = getattr(receipt, "usage", None)
    payload = {
        "ok": bool(getattr(result, "ok", False)),
        "text": str(getattr(result, "text", "") or "")[:16000],
        "data": getattr(result, "data", None),
        "provider": getattr(result, "provider", None),
        "model": getattr(result, "model", None),
        "request_id": getattr(result, "request_id", None),
        "reason": getattr(result, "reason", None),
        "finish_reason": getattr(result, "finish_reason", None),
        "attempted": list(getattr(result, "attempted", None) or [])[:8],
        # Provider-reported measurements only. Absent values stay None rather
        # than being estimated; historical receipts keep their original shape.
        "latency_ms": getattr(result, "latency_ms", None),
        "usage": usage.__dict__ if usage is not None else None,
    }
    # Validate JSON serializability before making the database write.
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(encoded.encode("utf-8")) > 150_000:
        raise ValueError("director_attempt_result_exceeds_persistence_limit")
    return json.loads(encoded)


def _restore_result(payload: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        **payload,
        ai_receipt=None,
    )


async def call_with_receipt(
    db: Any,
    workspace_id: str,
    run_id: str,
    stage_key: str,
    prompt: str,
    request_context: dict[str, Any],
    call: Callable[[], Awaitable[Any]],
    *,
    allow_dispatch: bool = True,
) -> Any:
    """Return a persisted result or perform exactly one newly claimed dispatch."""
    # Direct helper tests may omit a database entirely. A DB test double must
    # opt into the narrow fallback explicitly; a production client without RPC
    # support fails closed rather than dispatching without a durable receipt.
    if db is None:
        if not allow_dispatch:
            raise DirectorAttemptHeld("durable_receipt_store_unavailable")
        return await call()
    if not callable(getattr(db, "rpc", None)):
        if allow_dispatch and getattr(db, "_director_attempt_test_fallback", False):
            return await call()
        raise DirectorAttemptHeld("durable_receipt_store_unavailable")

    attempt_id = f"{run_id}:{stage_key}"
    request_fingerprint = _json_fingerprint({
        "workspace_id": workspace_id,
        "run_id": run_id,
        "stage_key": stage_key,
        "prompt": prompt,
        "request_context": request_context,
    })
    receipt = await _rpc(db, "begin_director_collaboration_attempt", {
        "p_workspace_id": workspace_id,
        "p_run_id": run_id,
        "p_attempt_id": attempt_id,
        "p_stage_key": stage_key,
        "p_request_fingerprint": request_fingerprint,
        "p_allow_create": allow_dispatch,
    })

    state = receipt.get("state")
    if state == "result_persisted":
        payload = receipt.get("result_payload")
        if not isinstance(payload, dict):
            raise DirectorAttemptHeld("persisted_attempt_result_missing")
        return _restore_result(payload)
    if state != "dispatching" or receipt.get("created") is not True or not allow_dispatch:
        raise DirectorAttemptHeld(
            f"director_attempt_held:{stage_key}:{state or 'missing'}"
        )

    try:
        result = await call()
    except Exception:
        try:
            await _rpc(db, "mark_director_collaboration_attempt_unknown", {
                "p_workspace_id": workspace_id,
                "p_run_id": run_id,
                "p_attempt_id": attempt_id,
                "p_error_code": "provider_dispatch_exception",
            })
        except Exception:
            # A remaining dispatching receipt is also held by recovery.
            pass
        raise

    payload = _serialize_result(result)
    if not payload.get("ok"):
        try:
            await _rpc(db, "mark_director_collaboration_attempt_unknown", {
                "p_workspace_id": workspace_id,
                "p_run_id": run_id,
                "p_attempt_id": attempt_id,
                "p_error_code": "provider_returned_no_usable_result",
            })
        except Exception:
            pass
        return result
    result_fingerprint = _json_fingerprint(payload)
    try:
        await _rpc(db, "complete_director_collaboration_attempt", {
            "p_workspace_id": workspace_id,
            "p_run_id": run_id,
            "p_attempt_id": attempt_id,
            "p_result_payload": payload,
            "p_result_fingerprint": result_fingerprint,
            "p_provider": payload.get("provider"),
            "p_model": payload.get("model"),
            "p_provider_request_id": payload.get("request_id"),
        })
    except Exception:
        try:
            await _rpc(db, "mark_director_collaboration_attempt_unknown", {
                "p_workspace_id": workspace_id,
                "p_run_id": run_id,
                "p_attempt_id": attempt_id,
                "p_error_code": "result_persistence_failed",
            })
        except Exception:
            pass
        raise
    return result
