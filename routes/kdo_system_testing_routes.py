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
from starlette.concurrency import run_in_threadpool

from api.dependencies import (
    auth_user_email_var,
    auth_workspace_id_var,
    require_workspace_operator,
)
from core.request_context import RequestContext
from core.security.deps import require_auth_context
from core.authorization import at_least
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
from services.kdo_system_testing_director import safe_build_advisory
from services.kdo_system_testing_mcp_adapter import KdoSystemTestingMcpAdapter
from services.kdo_system_testing_registry import discover as discover_components
from services.kdo_system_testing_verifier import EvidenceVerifier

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


async def require_system_testing_operator(request: Request) -> RequestContext:
    """Resolve the verified human actor before enforcing operator authority.

    KCPG authenticates to FastAPI with a machine credential and supplies the
    human workspace actor in a signed HMAC envelope. Middleware may already
    have populated request.state with that machine context, so calling the
    generic require_workspace_operator dependency first can inspect the wrong
    principal. require_auth_context explicitly verifies and binds the envelope.
    Direct human JWT requests remain supported.
    """
    ctx = await require_auth_context(request)
    if getattr(ctx, "principal_type", "") != "human":
        raise HTTPException(status_code=403, detail="human_workspace_operator_required")
    if not at_least(getattr(ctx, "role", "viewer"), "operator"):
        raise HTTPException(status_code=403, detail="workspace_operator_required")
    if not getattr(ctx, "workspace_id", None) or not getattr(ctx, "principal_id", None):
        raise HTTPException(status_code=401, detail={"error": "authenticated_workspace_required"})
    return ctx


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


@router.get("/liveness")
async def liveness(request: Request) -> dict[str, Any]:
    """Process liveness only. Carries no readiness, persistence or secrets."""
    engine = _engine(request)
    return engine.liveness()


@router.get("/registry")
async def registry(
    request: Request, ctx: RequestContext = Depends(require_auth_context)
) -> dict[str, Any]:
    """Whole-KDO component and adapter registry. Static, no probe executed."""
    _principal_from_context(request, ctx)
    return discover_components()


@router.post("/discover")
async def discover(
    request: Request,
    ctx: RequestContext = Depends(require_workspace_operator),
    include_live: bool = Query(False),
) -> dict[str, Any]:
    """Run contract adapters, optionally adding configured live probes.

    Contract adapters are in-process checks. Live probes require explicit
    operator opt-in and configured targets; absent configuration is reported as
    NOT_TESTED, never PASS.
    """
    principal = _principal_from_operator(ctx)
    from services.kdo_system_testing_registry import run_all_adapters

    report = run_all_adapters(include_live=include_live)
    if include_live:
        engine = _engine(request)
        try:
            engine.evidence.append(
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                run_id="live-probe",
                event_type="live_probe_executed",
                payload={
                    "actor_id": principal.actor_id,
                    "summary": report["summary"],
                    "adapters": report["adapters"],
                },
            )
        except Exception as exc:
            raise _http_error(
                SystemTestingUnavailableError("live_probe_audit_unavailable")
            ) from exc
    return report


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
    ctx: RequestContext = Depends(require_system_testing_operator),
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
            suite=payload.get("suite", "local_contract"),
            mission_id=payload.get("mission_id"),
            task_id=payload.get("task_id"),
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


@router.get("/runs/{run_id}/verify")
async def verify_run(
    run_id: str,
    request: Request,
    max_age_seconds: int | None = Query(default=None),
    ctx: RequestContext = Depends(require_auth_context),
) -> dict[str, Any]:
    """Independently verify persisted evidence for one run."""
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        return EvidenceVerifier(engine).verify_run(
            principal, run_id, max_age_seconds=max_age_seconds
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
            whole_kdo=bool(payload.get("whole_kdo", False)),
        )
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/certify/verify")
async def verify_certification(
    request: Request,
    payload: dict[str, Any] = Body(default_factory=dict),
    ctx: RequestContext = Depends(require_workspace_operator),
) -> dict[str, Any]:
    """Fail-closed independent verification of a certification manifest."""
    engine = _engine(request)
    principal = _principal_from_operator(ctx)
    manifest = payload.get("manifest")
    if not isinstance(manifest, dict):
        raise HTTPException(status_code=400, detail={"error": "manifest_required"})
    try:
        return EvidenceVerifier(engine).certification_gate(principal, manifest)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/director/advisory")
async def director_advisory(
    request: Request,
    payload: dict[str, Any] = Body(default_factory=dict),
    ctx: RequestContext = Depends(require_workspace_operator),
) -> dict[str, Any]:
    """Verified findings for the Director. Read-only and never execution authority."""
    engine = _engine(request)
    principal = _principal_from_operator(ctx)
    manifest = payload.get("manifest")
    if manifest is not None and not isinstance(manifest, dict):
        raise HTTPException(status_code=400, detail={"error": "manifest_must_be_object"})
    run_id = payload.get("run_id")
    if run_id is not None and not isinstance(run_id, str):
        raise HTTPException(status_code=400, detail={"error": "run_id_must_be_string"})
    try:
        return safe_build_advisory(engine, principal, run_id=run_id, manifest=manifest)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.get("/schedules")
async def list_schedules(
    request: Request, ctx: RequestContext = Depends(require_auth_context)
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        schedules = engine.list_schedules(principal)
        return {"schedules": schedules, "count": len(schedules)}
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/schedules")
async def upsert_schedule(
    request: Request,
    payload: dict[str, Any] = Body(default_factory=dict),
    ctx: RequestContext = Depends(require_workspace_operator),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_operator(ctx)
    try:
        return engine.upsert_schedule(
            principal,
            schedule_id=payload.get("schedule_id"),
            suite=payload.get("suite", "local_contract"),
            mode=payload.get("mode", MODE_READ_ONLY),
            test_ids=payload.get("test_ids"),
            interval_seconds=payload.get("interval_seconds", 3600),
            enabled=bool(payload.get("enabled", True)),
        )
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.patch("/schedules/{schedule_id}")
async def update_schedule(
    schedule_id: str,
    request: Request,
    payload: dict[str, Any] = Body(default_factory=dict),
    ctx: RequestContext = Depends(require_workspace_operator),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_operator(ctx)
    try:
        if "enabled" in payload:
            return engine.set_schedule_enabled(
                principal, schedule_id, enabled=bool(payload["enabled"])
            )
        return engine.upsert_schedule(
            principal,
            schedule_id=schedule_id,
            suite=payload.get("suite", "local_contract"),
            mode=payload.get("mode", MODE_READ_ONLY),
            test_ids=payload.get("test_ids"),
            interval_seconds=payload.get("interval_seconds", 3600),
            enabled=bool(payload.get("enabled", True)),
        )
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.delete("/schedules/{schedule_id}")
async def delete_schedule(
    schedule_id: str,
    request: Request,
    ctx: RequestContext = Depends(require_workspace_operator),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_operator(ctx)
    try:
        return engine.delete_schedule(principal, schedule_id)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.get("/worker")
async def worker_state(
    request: Request, ctx: RequestContext = Depends(require_auth_context)
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        return engine.worker_state(principal)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/worker/pause")
async def pause_worker(
    request: Request,
    payload: dict[str, Any] = Body(default_factory=dict),
    ctx: RequestContext = Depends(require_workspace_operator),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_operator(ctx)
    try:
        return engine.pause_worker(principal, reason=payload.get("reason"))
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.post("/worker/resume")
async def resume_worker(
    request: Request,
    ctx: RequestContext = Depends(require_workspace_operator),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_operator(ctx)
    try:
        return engine.resume_worker(principal)
    except SystemTestingError as exc:
        raise _http_error(exc) from exc


@router.get("/notifications")
async def list_notifications(
    request: Request,
    limit: int = Query(default=100),
    ctx: RequestContext = Depends(require_auth_context),
) -> dict[str, Any]:
    engine = _engine(request)
    principal = _principal_from_context(request, ctx)
    try:
        notifications = engine.list_notifications(principal, limit=limit)
        return {"notifications": notifications, "count": len(notifications)}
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
    # adapter.handle runs the synchronous engine inline (a health call performs a
    # Postgres probe plus a full evidence-chain verification and an audit
    # append). Running it directly on the event loop blocks the single Gunicorn
    # worker, stalling unrelated routes and timing MCP health out at the
    # gateway. Execute it in Starlette's context-preserving worker pool; the
    # adapter nonce/rate state is RLock-guarded and the store opens one
    # connection per call, so concurrent execution is safe.
    response = await run_in_threadpool(adapter.handle, payload, dict(request.headers))
    if response is None:
        return Response(status_code=202)
    return JSONResponse(status_code=200, content=response)
