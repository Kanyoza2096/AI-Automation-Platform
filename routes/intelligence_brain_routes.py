"""Evidence-backed AI Brain read API.

Read-only projection over canonical intelligence records. These endpoints
never construct a decision, evaluate governance policy, dispatch a Director
mission, invoke the Action Kernel, or mutate a store. They exist so the
Command Center AI Brain surface can render real workspace cognition,
decision, evidence, and provider/model execution activity with explicit
provenance, freshness, and unknowns.

Routes:
  GET /api/v1/intelligence/brain/overview
  GET /api/v1/intelligence/brain/activity
  GET /api/v1/intelligence/brain/activity/{node_id}
  GET /api/v1/intelligence/brain/decisions
  GET /api/v1/intelligence/brain/decisions/{decision_id}
  GET /api/v1/intelligence/brain/receipts
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

from core.request_context import RequestContext
from core.security.deps import require_auth_context
from services.intelligence_brain_read_model import (
    CONTRACT,
    DEFAULT_LIMIT,
    EVIDENCE_KINDS,
    MAX_LIMIT,
    STATE_UNAVAILABLE,
    IntelligenceBrainReadModel,
    SourceUnavailable,
    build_default_brain_model,
)

logger = logging.getLogger("kanyoza.routes.intelligence_brain")

router = APIRouter(prefix="/api/v1/intelligence/brain", tags=["intelligence-brain"])

_HEADERS = {"Cache-Control": "no-store", "Vary": "Authorization"}


def _workspace(ctx: RequestContext, requested: Optional[str]) -> str:
    try:
        resolved = ctx.effective_workspace(requested)
        ctx.assert_workspace(resolved)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="workspace_scope_denied") from exc
    if not resolved or not str(resolved).strip():
        raise HTTPException(status_code=403, detail="authenticated_workspace_required")
    return str(resolved)


def _model(request: Request, workspace_id: str) -> IntelligenceBrainReadModel:
    factory = getattr(request.app.state, "intelligence_brain_model_factory", None)
    if factory is not None:
        return factory(workspace_id)
    return build_default_brain_model(workspace_id)


def _respond(payload: dict[str, Any]) -> Response:
    return JSONResponse(content=payload, headers=_HEADERS)


def _failure(exc: Exception, operation: str, workspace_id: str) -> HTTPException:
    if isinstance(exc, SourceUnavailable):
        return HTTPException(status_code=503, detail=f"intelligence_brain_unavailable:{exc}")
    logger.exception("intelligence_brain %s failed for workspace=%s", operation, workspace_id)
    return HTTPException(
        status_code=503,
        detail=f"intelligence_brain_unavailable:{type(exc).__name__}",
    )


@router.get("/overview")
async def intelligence_brain_overview(
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
    workspace_id: Optional[str] = Query(default=None),
):
    """Workspace-scoped source availability, counts, routing and freshness."""
    ws = _workspace(ctx, workspace_id)
    try:
        return _respond(_model(request, ws).overview())
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - safe failure, no fabricated data
        raise _failure(exc, "overview", ws) from exc


@router.get("/activity")
async def intelligence_brain_activity(
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
    workspace_id: Optional[str] = Query(default=None),
    kind: Optional[str] = Query(default=None),
    since: Optional[str] = Query(default=None),
    until: Optional[str] = Query(default=None),
    order: str = Query(default="desc", pattern="^(asc|desc)$"),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0),
):
    """Bounded evidence-graph cognition activity for one workspace."""
    ws = _workspace(ctx, workspace_id)
    if kind is not None and kind not in EVIDENCE_KINDS:
        raise HTTPException(status_code=400, detail=f"unsupported_kind:{kind}")
    try:
        return _respond(
            _model(request, ws).activity(
                kind=kind, since=since, until=until, limit=limit, offset=offset, order=order
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _failure(exc, "activity", ws) from exc


@router.get("/activity/{node_id}")
async def intelligence_brain_activity_node(
    node_id: str,
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
    workspace_id: Optional[str] = Query(default=None),
):
    """One evidence node plus its workspace-scoped lineage edges."""
    ws = _workspace(ctx, workspace_id)
    try:
        payload = _model(request, ws).node(node_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _failure(exc, "activity_node", ws) from exc
    if payload is None:
        raise HTTPException(status_code=404, detail="evidence_node_not_found")
    return _respond(payload)


@router.get("/decisions")
async def intelligence_brain_decisions(
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
    workspace_id: Optional[str] = Query(default=None),
    source: str = Query(default="governance_decisions", pattern="^(council_decisions|governance_decisions|director_decisions)$"),
    since: Optional[str] = Query(default=None),
    until: Optional[str] = Query(default=None),
    action_name: Optional[str] = Query(default=None),
    approved: Optional[bool] = Query(default=None),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0),
):
    """Bounded workspace decision records from a canonical decision store."""
    ws = _workspace(ctx, workspace_id)
    try:
        return _respond(
            _model(request, ws).decisions(
                source=source,
                since=since,
                until=until,
                action_name=action_name,
                approved=approved,
                limit=limit,
                offset=offset,
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _failure(exc, "decisions", ws) from exc


@router.get("/decisions/{decision_id}")
async def intelligence_brain_decision(
    decision_id: str,
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
    workspace_id: Optional[str] = Query(default=None),
    source: str = Query(default="governance_decisions", pattern="^(council_decisions|governance_decisions|director_decisions)$"),
):
    """One workspace-scoped decision record, or 404 when absent."""
    ws = _workspace(ctx, workspace_id)
    try:
        payload = _model(request, ws).decision(decision_id, source=source)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _failure(exc, "decision", ws) from exc
    if payload is None:
        raise HTTPException(status_code=404, detail="decision_not_found")
    return _respond(payload)


@router.get("/cognition")
async def intelligence_brain_cognition(
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
    workspace_id: Optional[str] = Query(default=None),
    source: str = Query(
        default="agent_workforce_events",
        pattern="^(agent_workforce_events|director_observations)$",
    ),
    event_type: Optional[str] = Query(default=None),
    since: Optional[str] = Query(default=None),
    until: Optional[str] = Query(default=None),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0),
):
    """Bounded cognition events from the existing AI Brain evidence tables."""
    ws = _workspace(ctx, workspace_id)
    try:
        return _respond(
            _model(request, ws).cognition(
                source=source,
                event_type=event_type,
                since=since,
                until=until,
                limit=limit,
                offset=offset,
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _failure(exc, "cognition", ws) from exc


@router.get("/receipts")
async def intelligence_brain_receipts(
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
    workspace_id: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    provider: Optional[str] = Query(default=None),
    model: Optional[str] = Query(default=None),
    source: Optional[str] = Query(default=None),
    since: Optional[str] = Query(default=None),
    until: Optional[str] = Query(default=None),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0),
):
    """AI routing/model execution receipts with truthful missing-field states."""
    ws = _workspace(ctx, workspace_id)
    try:
        return _respond(
            _model(request, ws).receipts(
                status=status,
                provider=provider,
                model=model,
                source=source,
                since=since,
                until=until,
                limit=limit,
                offset=offset,
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _failure(exc, "receipts", ws) from exc


@router.get("/contract")
async def intelligence_brain_contract(
    ctx: RequestContext = Depends(require_auth_context),
):
    """Static advisory contract metadata. Not runtime telemetry."""
    return {
        "contract": CONTRACT,
        "advisory_only": True,
        "execution_authority": "none",
        "read_only": True,
        "endpoints": [
            "GET /api/v1/intelligence/brain/overview",
            "GET /api/v1/intelligence/brain/activity",
            "GET /api/v1/intelligence/brain/activity/{node_id}",
            "GET /api/v1/intelligence/brain/decisions",
            "GET /api/v1/intelligence/brain/decisions/{decision_id}",
            "GET /api/v1/intelligence/brain/cognition",
            "GET /api/v1/intelligence/brain/receipts",
        ],
        "states": {
            "OBSERVED": "records were returned by the canonical source",
            "EMPTY": "the canonical source was reachable with no matching records",
            "UNAVAILABLE": "the canonical source is not configured or could not be read",
            "UNKNOWN": "the source did not persist the field",
        },
        "sources": [
            "director_collaboration_attempt_receipts",
            "governance_decisions",
            "director_decisions",
            "agent_workforce_events",
            "director_observations",
            "intelligence_evidence_nodes",
            "ai_receipts",
            "intelligence_decision_replays",
            "intelligence_ai_chain_manifests",
        ],
        "unavailable_states": [STATE_UNAVAILABLE],
    }
