"""Stage 1 KDO read-only workspace inspection endpoints.

Namespace: ``/api/v1/inspection/workspace/{workspace_id}/...``

Security properties:
  * Canonical authentication and RequestContext binding still run first.
  * The path workspace must equal the authenticated RequestContext workspace.
  * Platform-wide scope (``platform``) is refused in Stage 1.
  * Reads use only verified durable, workspace-scoped tables.
  * Every route is GET-only; there is no execution or mutation dependency.
  * Responses are bounded, no-store, redacted and provenance-bearing.
  * Rate limiting is fail-closed: a missing canonical limiter returns 503.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from core.request_context import RequestContext
from core.rate_limiter import SharedRateLimitUnavailable
from core.security.deps import require_auth_context
from services.workspace_inspection_read_model import (
    COLLECTIONS,
    DEFAULT_LIMIT,
    DurableStoreUnavailable,
    MAX_LIMIT,
    MAX_OFFSET,
    get_collection,
    read_page,
)

logger = logging.getLogger("kanyoza.routes.inspection")

router = APIRouter(prefix="/api/v1/inspection", tags=["inspection"])

INSPECTION_READS_PER_MINUTE = 60
_PLATFORM_SCOPE = "platform"


def _db():
    """Resolve the canonical service-role Supabase client, or None."""
    try:
        from services.supabase import supabase_service

        return supabase_service.service_client or supabase_service.client
    except Exception:  # noqa: BLE001 - absence is reported, not fabricated
        return None


def _rate_limiter(request: Request):
    container = getattr(request.app.state, "container", None)
    if container is None:
        return None
    try:
        from core.rate_limiter import RateLimiter

        limiter = container.try_resolve(RateLimiter)
    except Exception:  # noqa: BLE001
        return None
    return limiter if isinstance(limiter, RateLimiter) else None


async def _enforce_rate_limit(request: Request, ctx: RequestContext, workspace_id: str) -> None:
    """Fail-closed per-principal/per-workspace read-tier limit.

    Uses only the canonical ``core.rate_limiter.RateLimiter`` and requires its
    shared Redis backend to be active. The limiter's process-local fallback is
    intentionally not accepted for this namespace: a multi-instance gateway
    must not treat a per-process window as a shared quota.
    """
    limiter = _rate_limiter(request)
    if limiter is None:
        raise HTTPException(
            status_code=503,
            detail="inspection_unavailable:rate_limiter_unavailable",
        )
    if not limiter.shared_backend_ready():
        raise HTTPException(
            status_code=503,
            detail="inspection_unavailable:shared_rate_limiter_unavailable",
        )
    key = f"inspection:read:{ctx.principal_id}:{workspace_id}"
    try:
        allowed = await asyncio.to_thread(
            limiter.is_allowed_shared, key, INSPECTION_READS_PER_MINUTE
        )
    except SharedRateLimitUnavailable as exc:
        logger.warning("Inspection shared rate limiter unavailable: %s", exc)
        raise HTTPException(
            status_code=503,
            detail="inspection_unavailable:shared_rate_limiter_unavailable",
        )
    except Exception:  # noqa: BLE001 - fail closed
        logger.warning("Inspection rate limiter failed", exc_info=True)
        raise HTTPException(
            status_code=503,
            detail="inspection_unavailable:rate_limiter_error",
        )
    if allowed is not True:
        raise HTTPException(
            status_code=429,
            detail="inspection_rate_limited",
            headers={"Retry-After": "60"},
        )


async def _guard(
    workspace_id: str,
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
) -> RequestContext:
    """Enforce authenticated tenant scope for one inspection request."""
    bound = str(getattr(ctx, "workspace_id", "") or "").strip()
    target = str(workspace_id or "").strip()
    if not bound:
        raise HTTPException(status_code=403, detail="inspection_workspace_required")
    if bound == _PLATFORM_SCOPE:
        raise HTTPException(
            status_code=403,
            detail="inspection_platform_scope_not_exposed",
        )
    if target != bound:
        raise HTTPException(status_code=403, detail="inspection_workspace_mismatch")
    await _enforce_rate_limit(request, ctx, bound)
    return ctx


def _correlation_id(request: Request, ctx: RequestContext) -> str:
    return (
        str(getattr(request.state, "correlation_id", "") or "")
        or str(getattr(ctx, "correlation_id", "") or "")
    )


def _json(payload: dict, correlation_id: str) -> JSONResponse:
    headers = {
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
        "Vary": "Authorization, Cookie",
        "X-Inspection-Stage": "stage1_read_only",
    }
    if correlation_id:
        headers["X-Correlation-ID"] = correlation_id
    return JSONResponse(content=payload, headers=headers)


def _serve(
    request: Request,
    ctx: RequestContext,
    collection_name: str,
    limit: int,
    offset: int,
) -> JSONResponse:
    collection = get_collection(collection_name)
    db = _db()
    if db is None:
        raise HTTPException(
            status_code=503,
            detail="inspection_unavailable:durable_store_unavailable",
        )
    correlation_id = _correlation_id(request, ctx)
    try:
        payload = read_page(
            collection,
            ctx.workspace_id,
            db=db,
            limit=limit,
            offset=offset,
        )
    except DurableStoreUnavailable as exc:
        logger.warning(
            "Inspection read unavailable collection=%s workspace=%s error=%s",
            collection_name,
            ctx.workspace_id,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail=f"inspection_unavailable:{exc}",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    payload["correlation_id"] = correlation_id or None
    payload["request_id"] = correlation_id or None
    return _json(payload, correlation_id)


@router.get("/workspace/{workspace_id}/sources")
async def inspection_sources(
    workspace_id: str,
    request: Request,
    ctx: RequestContext = Depends(_guard),
):
    """Describe the bounded Stage 1 sources. No data rows are returned."""
    correlation_id = _correlation_id(request, ctx)
    payload = {
        "schema": "KDO.WorkspaceInspectionSources/v1",
        "stage": "stage1_read_only",
        "workspace_id": ctx.workspace_id,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "correlation_id": correlation_id or None,
        "collections": [
            {
                "name": collection.name,
                "table": collection.table,
                "description": collection.description,
                "migration": collection.migration,
                "path": f"/api/v1/inspection/workspace/{{workspace_id}}/{collection.name}",
                "durable": True,
                "tenant_scoped": True,
                "read_only": True,
            }
            for collection in COLLECTIONS.values()
        ],
        "coverage": {
            "complete": False,
            "note": (
                "Stage 1 exposes a bounded allowlist of durable workspace-scoped "
                "tables. Process-local event/outbox state and unscoped sources "
                "are intentionally excluded."
            ),
        },
        "authority": {
            "read_only": True,
            "action_authority_granted": False,
            "mutation_allowed": False,
            "execution_allowed": False,
        },
    }
    return _json(payload, correlation_id)


@router.get("/workspace/{workspace_id}/decisions")
async def inspection_decisions(
    workspace_id: str,
    request: Request,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0, le=MAX_OFFSET),
    ctx: RequestContext = Depends(_guard),
):
    return _serve(request, ctx, "decisions", limit, offset)


@router.get("/workspace/{workspace_id}/executions")
async def inspection_executions(
    workspace_id: str,
    request: Request,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0, le=MAX_OFFSET),
    ctx: RequestContext = Depends(_guard),
):
    return _serve(request, ctx, "executions", limit, offset)


@router.get("/workspace/{workspace_id}/action-intents")
async def inspection_action_intents(
    workspace_id: str,
    request: Request,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0, le=MAX_OFFSET),
    ctx: RequestContext = Depends(_guard),
):
    return _serve(request, ctx, "action-intents", limit, offset)


@router.get("/workspace/{workspace_id}/agents")
async def inspection_agents(
    workspace_id: str,
    request: Request,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0, le=MAX_OFFSET),
    ctx: RequestContext = Depends(_guard),
):
    return _serve(request, ctx, "agents", limit, offset)


@router.get("/workspace/{workspace_id}/runs")
async def inspection_runs(
    workspace_id: str,
    request: Request,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0, le=MAX_OFFSET),
    ctx: RequestContext = Depends(_guard),
):
    return _serve(request, ctx, "runs", limit, offset)
