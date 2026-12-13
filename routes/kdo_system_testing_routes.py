"""Authenticated HTTP and MCP surface for the KDO System Testing Engine.

Every human route resolves identity through the canonical authentication
dependencies. The MCP route is authenticated by the adapter's service bearer
token and signed identity envelope instead, because MCP clients do not carry a
Supabase user session. The engine performs the authoritative scope, tenancy and
environment checks in both paths.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from api.dependencies import (
    auth_user_email_var,
    auth_workspace_id_var,
    require_workspace_operator,
)
from core.request_context import RequestContext
from core.security.deps import require_auth_context
from services.kdo_system_testing_engine import (
    MODE_READ_ONLY,
    SystemTestingAuthorizationError,
    SystemTestingConflict,
    SystemTestingEnvironmentError,
    SystemTestingError,
    SystemTestingNotFound,
    SystemTestingSandboxError,
    SystemTestingUnavailableError,
    SystemTestingValidationError,
    TestingPrincipal,
)
from services.kdo_system_testing_mcp_adapter import KdoSystemTestingMcpAdapter

router = APIRouter(prefix="/api/v1/kdo/system-testing", tags=["KDO System Testing"])


def _engine(request: Request) -> Any:
    engine = getattr(request.app.state, "kdo_system_testing_engine", None)
    if engine is None:
        raise HTTPException(
            status_code=503,
            detail={"error": "kdo_system_testing_engine_not_configured"},
        )
    return engine


def _tenant_for(ctx: RequestContext | None, workspace_id: str) -> str:
    metadata = getattr(ctx, "metadata", None) or {}
    tenant = metadata.get("tenant_id") if isinstance(metadata, dict) else None
    return str(tenant or workspace_id)


def _principal_from_context(
    request: Request,
    authenticated_context: RequestContext | None = None,
) -> TestingPrincipal:
    # require_auth_context verifies the KCPG HMAC envelope when the backend
    # request is authenticated by the gateway's machine credential. Prefer
    # that returned immutable context over middleware's initial machine context.
    ctx = authenticated_context or getattr(request.state, "request_context", None)
    workspace_id = getattr(ctx, "workspace_id", None) or auth_workspace_id_var.get()
    actor_id = getattr(ctx, "principal_id", None) or auth_user_email_var.get()
    if not workspace_id or not actor_id:
        raise HTTPException(status_code=401, detail={"error": "authenticated_workspace_required"})
    role = getattr(ctx, "role", "viewer") or "viewer"
    return TestingPrincipal(
        tenant_id=_tenant_for(ctx, workspace_id),
        workspace_id=workspace_id,
        actor_id=actor_id,
        role=role,
    )


def _principal_from_operator(ctx: RequestContext) -> TestingPrincipal:
    workspace_id = getattr(ctx, "workspace_id", "")
    actor_id = getattr(ctx, "principal_id", "")
    if not workspace_id or not actor_id:
        raise HTTPException(status_code=401, detail={"error": "authenticated_workspace_required"})
    return TestingPrincipal(
        tenant_id=_tenant_for(ctx, workspace_id),
        workspace_id=workspace_id,
        actor_id=actor_id,
        role=getattr(ctx, "role", "operator") or "operator",
    )


def _http_error(exc: SystemTestingError) -> HTTPException:
    if isinstance(exc, SystemTestingAuthorizationError):
        return HTTPException(status_code=403, detail={"error": str(exc)})
    if isinstance(exc, SystemTestingUnavailableError):
        return HTTPException(status_code=503, detail={"error": str(exc)})
    if isinstance(exc, SystemTestingNotFound):
        return HTTPException(status_code=404, detail={"error": str(exc)})
    if isinstance(exc, (SystemTestingEnvironmentError, SystemTestingConflict)):
        return HTTPException(status_code=409, detail={"error": str(exc)})
    if isinstance(exc, (SystemTestingValidationError, SystemTestingSandboxError)):
        return HTTPException(status_code=400, detail={"error": str(exc)})
    return HTTPException(status_code=500, detail={"error": "system_testing_internal_error"})


@router.get("/catalog")
async def catalog(request: Request, ctx: RequestContext = Depends(require_auth_context)) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        return engine.catalog(principal)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/diagnostics")
async def diagnostics(request: Request, ctx: RequestContext = Depends(require_auth_context)) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        return engine.run_diagnostics(principal)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.get("/health")
async def health(request: Request, ctx: RequestContext = Depends(require_auth_context)) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        return engine.health(principal)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.get("/readiness")
async def readiness(request: Request, ctx: RequestContext = Depends(require_auth_context)) -> dict[str, Any]:
    """Fail-closed deployment readiness for queued execution and certification."""
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        return engine.readiness(principal)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/integrations/probe")
async def probe_integrations(request: Request, ctx: RequestContext = Depends(require_auth_context)) -> dict[str, Any]:
    """Run bounded read-only probes against operator-configured subsystems.

    Targets come only from deployment configuration. No request argument can
    supply a URL, host, path or header.
    """
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        return engine.run_integration_probes(principal)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.get("/integrations")
async def integration_targets(request: Request, ctx: RequestContext = Depends(require_auth_context)) -> dict[str, Any]:
    """Describe configured subsystem targets without contacting them."""
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        return engine.integration_targets(principal)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/runs")
async def enqueue_run(
    request: Request,
    payload: dict[str, Any] = Body(default_factory=dict),
    ctx: RequestContext = Depends(require_workspace_operator),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_operator(ctx)
    try:
        return engine.enqueue_run(
            principal,
            test_ids=payload.get("test_ids"),
            mode=payload.get("mode", MODE_READ_ONLY),
            idempotency_key=payload.get("idempotency_key"),
            max_attempts=payload.get("max_attempts", 3),
        )
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.get("/runs")
async def list_runs(
    request: Request,
    status: str | None = Query(default=None),
    limit: int = Query(default=100),
    ctx: RequestContext = Depends(require_auth_context),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        runs = engine.list_runs(
            principal,
            status=status,
            limit=limit,
        )
        return {"runs": runs, "count": len(runs)}
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.get("/runs/{run_id}")
async def get_run(
    run_id: str,
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        return engine.get_run(principal, run_id)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/runs/{run_id}/execute")
async def execute_run(
    run_id: str,
    request: Request,
    payload: dict[str, Any] = Body(default_factory=dict),
    ctx: RequestContext = Depends(require_workspace_operator),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_operator(ctx)
    try:
        return engine.execute_run(
            principal,
            run_id,
            worker_id=payload.get("worker_id", "http-operator"),
            lease_seconds=payload.get("lease_seconds", 60),
        )
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/runs/{run_id}/cancel")
async def cancel_run(
    run_id: str,
    request: Request,
    ctx: RequestContext = Depends(require_workspace_operator),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_operator(ctx)
    try:
        return engine.cancel_run(principal, run_id)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/recover")
async def recover(
    request: Request,
    ctx: RequestContext = Depends(require_workspace_operator),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_operator(ctx)
    try:
        return engine.recover(principal)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.get("/evidence")
async def list_evidence(
    request: Request,
    run_id: str | None = Query(default=None),
    limit: int = Query(default=100),
    ctx: RequestContext = Depends(require_auth_context),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        records = engine.list_evidence(
            principal,
            run_id=run_id,
            limit=limit,
        )
        chain = engine.evidence.verify_chain(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
        )
        return {"evidence": records, "count": len(records), "chain": chain}
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.get("/evidence/{evidence_id}")
async def get_evidence(
    evidence_id: str,
    request: Request,
    ctx: RequestContext = Depends(require_auth_context),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        return engine.get_evidence(principal, evidence_id)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/certify")
async def certify(
    request: Request,
    payload: dict[str, Any] = Body(default_factory=dict),
    ctx: RequestContext = Depends(require_workspace_operator),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_operator(ctx)
    try:
        return engine.certify(
            principal,
            include_staging_mutation=bool(payload.get("include_staging_mutation", False)),
        )
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/mcp")
async def mcp(request: Request) -> Response:
    engine = _engine(request)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "parse_error"},
            },
        )
    adapter = getattr(request.app.state, "kdo_system_testing_mcp_adapter", None)
    if adapter is None or adapter.engine is not engine:
        adapter = KdoSystemTestingMcpAdapter(engine=engine)
        request.app.state.kdo_system_testing_mcp_adapter = adapter
    response = adapter.handle(payload, headers=dict(request.headers))
    if response is None:
        return Response(status_code=202)
    return JSONResponse(status_code=200, content=response)
