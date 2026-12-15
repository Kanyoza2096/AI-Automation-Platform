"""Canonical operational-attention read API.

Endpoints are read-only. They aggregate existing authoritative records for the
Mission Control Operational Attention surface and never approve, admit,
dispatch or execute anything. Every action continues to use the existing
governed endpoints.

Routes:
  GET /api/v1/operational-attention
  GET /api/v1/operational-attention/decision-queue
  GET /api/v1/operational-attention/recommendations
  GET /api/v1/operational-attention/events
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Iterable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from core.authorization import at_least
from core.evidence_provenance import attach_evidence_provenance
from core.request_context import RequestContext
from core.security.deps import require_auth_context
from services.operational_attention import OperationalAttentionReadModel
from services.operational_attention_contracts import CursorError, canonical_json, clamp_limit
from services.operational_attention_events import AttentionEventFeed
from services.operational_attention_sources import (
    ResolvedSources,
    SupabaseAttentionSourceResolver,
)

logger = logging.getLogger("kanyoza.routes.operational_attention")

router = APIRouter(prefix="/api/v1/operational-attention", tags=["operational-attention"])

_SOURCE = "kdo.operational_attention"
_AUTHORITY = "kdo.backend.operational_attention"


# ── shared helpers ────────────────────────────────────────────────────────


def _db() -> Any:
    try:
        from services.supabase import supabase_service

        return supabase_service.service_client or supabase_service.client
    except Exception as exc:  # noqa: BLE001 - degrade safely
        logger.warning("operational_attention: Supabase client unavailable: %s", exc)
        return None


def _workspace(ctx: RequestContext) -> str:
    workspace_id = str(getattr(ctx, "workspace_id", "") or "").strip()
    if not workspace_id:
        raise HTTPException(status_code=403, detail="Authenticated request has no workspace scope")
    return workspace_id


def _role(ctx: RequestContext) -> str:
    return "species" if getattr(ctx, "species_privileges", False) else str(getattr(ctx, "role", "viewer"))


def _require_operator(ctx: RequestContext) -> None:
    if getattr(ctx, "species_privileges", False):
        return
    if not at_least(str(getattr(ctx, "role", "viewer")), "operator"):
        raise HTTPException(status_code=403, detail="Operator workspace role or above required")


def _meta_engine() -> Any:
    try:
        from services.meta_engine import meta_engine

        return meta_engine
    except Exception:
        return None


async def _director() -> Any:
    try:
        from services.director import get_director

        return await get_director()
    except Exception:
        return None


async def _resolve_sources(request: Request, workspace_id: str, *, limit: int) -> ResolvedSources:
    injected = getattr(request.app.state, "operational_attention_source_resolver", None)
    if injected is not None:
        return injected.resolve(workspace_id, limit=limit)
    db = _db()
    if db is None:
        raise HTTPException(status_code=503, detail="operational_attention_unavailable:supabase_client_missing")
    resolver = SupabaseAttentionSourceResolver(
        db,
        runtime=getattr(request.app.state, "production_runtime", None),
        meta_engine=_meta_engine(),
        director=await _director(),
    )
    return resolver.resolve(workspace_id, limit=limit)


def _etag(payload: dict[str, Any]) -> str:
    def _strip(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: _strip(item)
                for key, item in value.items()
                if key not in {"generatedAt", "ageSeconds", "evidenceProvenance", "observedAt", "fingerprint"}
            }
        if isinstance(value, list):
            return [_strip(item) for item in value]
        return value

    digest = hashlib.sha256(canonical_json(_strip(payload)).encode("utf-8")).hexdigest()
    return f'W/"{digest[:32]}"'


def _respond(request: Request, payload: dict[str, Any], *, data_class: str = "DERIVED") -> Response:
    etag = _etag(payload)
    if request.headers.get("if-none-match", "").strip() == etag:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "no-store", "Vary": "Authorization"},
        )
    body = attach_evidence_provenance(
        payload,
        source=_SOURCE,
        authority=_AUTHORITY,
        data_class=data_class,
    )
    return Response(
        content=json.dumps(body, default=str),
        media_type="application/json",
        headers={
            "ETag": etag,
            "Cache-Control": "no-store",
            "Vary": "Authorization",
        },
    )


def _cursor_error(exc: CursorError) -> HTTPException:
    return HTTPException(status_code=400, detail=f"invalid_cursor:{exc}")


def _dedupe(values: Optional[Iterable[str]]) -> list[str]:
    if not values:
        return []
    return sorted({str(value) for value in values if str(value).strip()})


# ── endpoints ─────────────────────────────────────────────────────────────


@router.get("")
async def operational_attention(
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
    kind: Optional[list[str]] = Query(default=None),
    severity: Optional[list[str]] = Query(default=None),
    status: Optional[list[str]] = Query(default=None),
    limit: int = Query(50, ge=1, le=200),
    cursor: Optional[str] = Query(default=None),
):
    """Bounded, workspace-scoped operational attention page."""
    workspace_id = _workspace(ctx)
    try:
        sources = await _resolve_sources(request, workspace_id, limit=max(limit * 4, 200))
        model = OperationalAttentionReadModel(workspace_id, caller_role=_role(ctx))
        payload = model.build_page(
            sources,
            limit=clamp_limit(limit),
            cursor=cursor,
            kinds=_dedupe(kind),
            severities=_dedupe(severity),
            statuses=_dedupe(status),
        )
        return _respond(request, payload)
    except CursorError as exc:
        raise _cursor_error(exc) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - safe failure, no fabricated data
        logger.exception("operational_attention failed for workspace=%s", workspace_id)
        raise HTTPException(
            status_code=503,
            detail=f"operational_attention_unavailable:{type(exc).__name__}",
        ) from exc


@router.get("/decision-queue")
async def operational_decision_queue(
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
    source_type: Optional[list[str]] = Query(default=None),
    risk: Optional[list[str]] = Query(default=None),
    limit: int = Query(50, ge=1, le=200),
    cursor: Optional[str] = Query(default=None),
):
    """Unified decision queue referencing authoritative transaction/task ids.

    This is a read model only. It never creates a second approval authority.
    """
    workspace_id = _workspace(ctx)
    _require_operator(ctx)
    try:
        sources = await _resolve_sources(request, workspace_id, limit=max(limit * 4, 200))
        model = OperationalAttentionReadModel(workspace_id, caller_role=_role(ctx))
        payload = model.build_decision_queue_page(
            sources,
            limit=clamp_limit(limit),
            cursor=cursor,
            source_types=_dedupe(source_type),
            risks=_dedupe(risk),
        )
        return _respond(request, payload)
    except CursorError as exc:
        raise _cursor_error(exc) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("operational_decision_queue failed for workspace=%s", workspace_id)
        raise HTTPException(
            status_code=503,
            detail=f"operational_decision_queue_unavailable:{type(exc).__name__}",
        ) from exc


@router.get("/recommendations")
async def operational_recommendations(
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
    limit: int = Query(50, ge=1, le=200),
):
    """Versioned Director recommendations. Advisory-only; never execution authority."""
    workspace_id = _workspace(ctx)
    try:
        sources = await _resolve_sources(request, workspace_id, limit=max(limit * 4, 200))
        model = OperationalAttentionReadModel(workspace_id, caller_role=_role(ctx))
        payload = model.build_recommendations(sources)
        payload["recommendations"] = payload["recommendations"][: clamp_limit(limit)]
        payload["summary"]["returned"] = len(payload["recommendations"])
        return _respond(request, payload)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("operational_recommendations failed for workspace=%s", workspace_id)
        raise HTTPException(
            status_code=503,
            detail=f"operational_recommendations_unavailable:{type(exc).__name__}",
        ) from exc


async def _bus(request: Request) -> Any:
    bus = getattr(request.app.state, "event_bus", None)
    if bus is not None:
        return bus
    try:
        from core.unified_bus import get_unified_bus

        return await get_unified_bus()
    except Exception:
        return None


@router.get("/events")
async def operational_attention_events(
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
    cursor: Optional[str] = Query(default=None),
    limit: int = Query(100, ge=1, le=500),
):
    """Realtime attention events with monotonic sequence and safe replay."""
    workspace_id = _workspace(ctx)
    try:
        feed = AttentionEventFeed(await _bus(request), workspace_id)
        payload = feed.replay(cursor=cursor, limit=limit)
        return _respond(request, payload)
    except CursorError as exc:
        raise _cursor_error(exc) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("operational_attention_events failed for workspace=%s", workspace_id)
        raise HTTPException(
            status_code=503,
            detail=f"operational_attention_events_unavailable:{type(exc).__name__}",
        ) from exc


__all__ = ["router"]
