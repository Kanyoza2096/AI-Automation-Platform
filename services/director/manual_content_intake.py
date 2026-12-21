"""Shared manual content intake for the Scheduler -> Director -> Swarm route.

Manual content entry points (``POST /workflow/trigger`` and ``POST /bot/post``)
must not create a legacy publish job. They submit one durable, workspace-scoped
Director mission request through the same builder, RPC, and event name used by
scheduled slots.

This module records a request only. It does not admit a mission, spawn agents,
or authorize publishing.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from uuid import uuid4

log = logging.getLogger("kanyoza.director.manual_content_intake")

MANUAL_INTAKE_EVENT = "director.scheduled_content_mission.requested"
DEFAULT_MANUAL_OBJECTIVE = (
    "Create a fresh, evidence-grounded content post for this brand. "
    "Use the approved brand voice and audience context."
)
DEFAULT_MANUAL_EXPECTED_OUTCOME = (
    "A complete brand-appropriate post grounded only in the brand Knowledge Base. "
    "If and only if the Director mission completes all evidence, brand-policy, "
    "publication, and Action Kernel checks, hand it to the existing governed "
    "publishing pipeline. The trigger itself grants no execution or publishing "
    "authority."
)


class ManualContentIntakeError(RuntimeError):
    """A manual Director request could not be durably accepted."""

    def __init__(self, reason_code: str, message: str, *, status_code: int = 503):
        super().__init__(message)
        self.reason_code = reason_code
        self.status_code = status_code


def _receipt_value(response: Any) -> dict[str, Any] | None:
    value = getattr(response, "data", None)
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None
    return dict(value) if isinstance(value, dict) else None


async def _resolve_event_bus(container: Any) -> Any | None:
    if container is None:
        return None
    try:
        from core.unified_bus import UnifiedEventBus
        return container.try_resolve(UnifiedEventBus)
    except Exception:
        return None


async def _publish_intake_event(event_bus: Any, request: dict[str, Any]) -> Any | None:
    if event_bus is None or not hasattr(event_bus, "publish_event"):
        return None
    try:
        result = event_bus.publish_event(
            MANUAL_INTAKE_EVENT, request, source="api.manual_director_intake",
        )
        if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
            result = await result
        return result
    except Exception as exc:
        log.warning(
            "content.routing.manual_event_dispatch_failed error_type=%s",
            type(exc).__name__,
        )
        return None


async def submit_manual_content_mission(
    *,
    container: Any,
    workspace_id: str,
    brand_id: str,
    platform: str = "facebook",
    objective: str | None = None,
    expected_outcome: str | None = None,
    publication_intent: bool = True,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Durably record one manual Director intake request.

    When the caller supplies an idempotency key, the request nonce is derived
    deterministically from it so a retry maps to the same ``request_id`` and the
    durable inbox dedupes it to a single mission. Without a key each call mints
    a fresh request.

    Returns a response body. ``ok`` is False when the request was durable but
    the Director event could not be dispatched. Raises
    :class:`ManualContentIntakeError` when no durable receipt could be obtained.
    """
    from services.director import get_director
    from services.director.scheduled_mission_requests import (
        build_manual_mission_request,
        derive_manual_request_nonce,
    )

    director = await get_director()
    store = getattr(director, "store", None) if director is not None else None
    supabase = getattr(store, "supabase", None) if store is not None else None
    if supabase is None:
        raise ManualContentIntakeError(
            "director_intake_unavailable",
            "Director intake is unavailable; no publishing job was created",
            status_code=503,
        )

    request_nonce = derive_manual_request_nonce(workspace_id, idempotency_key) or str(uuid4())
    request = build_manual_mission_request(
        workspace_id=workspace_id,
        brand_id=brand_id,
        platform=platform,
        objective=objective or DEFAULT_MANUAL_OBJECTIVE,
        expected_outcome=expected_outcome or DEFAULT_MANUAL_EXPECTED_OUTCOME,
        request_nonce=request_nonce,
        publication_intent=publication_intent,
    )
    receipt_response = await asyncio.to_thread(
        lambda: supabase.rpc(
            "record_director_manual_mission_request",
            {"p_request": request},
        ).execute()
    )
    receipt = _receipt_value(receipt_response)
    if not isinstance(receipt, dict) or receipt.get("received") is not True:
        raise ManualContentIntakeError(
            "director_intake_rejected",
            "Director could not durably accept this request; no publishing job was created",
            status_code=503,
        )

    event_bus = await _resolve_event_bus(container)
    event_id = await _publish_intake_event(event_bus, request)
    if not event_id:
        return {
            "ok": False,
            "status": "received_dispatch_unavailable",
            "brand_id": brand_id,
            "workspace_id": workspace_id,
            "request_id": request["request_id"],
            "correlation_id": request["correlation_id"],
            "director_intake": True,
            "publishing_job_created": False,
            "mission_admitted": False,
            "agents_spawned": False,
            "external_actions_authorized": False,
            "reason_code": "director_event_dispatch_unavailable",
            "error": "Request is durable, but Director event dispatch was not accepted.",
        }

    return {
        "ok": True,
        "status": "queued_for_processing",
        "brand_id": brand_id,
        "workspace_id": workspace_id,
        "request_id": request["request_id"],
        "correlation_id": request["correlation_id"],
        "event_id": str(event_id),
        "replayed": bool(receipt.get("replayed")),
        "director_intake": True,
        "publishing_job_created": False,
        "mission_admitted": False,
        "agents_spawned": False,
        "external_actions_authorized": False,
    }


__all__ = [
    "DEFAULT_MANUAL_EXPECTED_OUTCOME",
    "DEFAULT_MANUAL_OBJECTIVE",
    "MANUAL_INTAKE_EVENT",
    "ManualContentIntakeError",
    "submit_manual_content_mission",
]
