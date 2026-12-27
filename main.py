"""
Kanyoza Systems AI Platform — FastAPI Entry Point.

v15.5 (single-process verifier, 2026-12-20):
  - The native KDO verifier is composed into THIS application process on
    /internal/verification/* during lifespan startup, after the canonical AI
    gateway/orchestrator is booted. It reuses that single gateway and provider
    stack; no second LLMGateway or orchestrator is constructed. Its DPoP
    workload auth, workspace scoping, signed-record checks and fail-closed
    engine are unchanged. The separately launched verifier process and the
    loopback proxy are no longer used.
  - When verifier configuration is absent or invalid, the routes answer 503
    and readiness reports not_configured. No verification is fabricated.
  - The process-lifetime DPoP replay client is closed exactly once on shutdown.
    The canonical gateway is owned by the application and is not closed here.

v15.4 (boot/shutdown polish, backward compatible):
  - Boot watchdog is cancelled on EVERY boot failure path, including
    settings validation and container build (previously it could outlive a
    failed boot and force-exit the process later).
  - OODA consumers are started after phased boot and stopped before the
    container shuts down; each consumer's stop() has a 5s timeout so one
    hung consumer cannot stall shutdown.
  - Lifespan split into small helpers (_start_boot_watchdog,
    _start_dream_system, _start_ooda_consumers, _stop_*), no behavior change.
  - API call counter and Director mount tasks keep strong references so the
    event loop cannot garbage-collect them mid-flight.
  - /health and /health/live share one payload builder.

v15.3.1 (log buffer API fix, 2026-10-26):
  - LogBuffer's actual API is `add(level, module, message, correlation_id)`,
    NOT `append(dict)`. The v15.3 handler called `.append(dict)` and was
    silently throwing AttributeError inside its bare except — so the buffer
    still never populated. Fixed to call `.add(...)` positionally.
  - Cheap `record.levelno < logging.INFO` pre-gate avoids
    `record.getMessage()` cost on DEBUG spam if root level is lowered.
  - Passthrough of `correlation_id` from `extra={"correlation_id": ...}`
    so `/logs/recent` entries are traceable end-to-end.
  - Dropped the `record.name == "uvicorn.access"` check — uvicorn's
    access logger has propagate=False, so the root handler never sees it.
    Feedback-loop prevention relies on the /logs/recent route not emitting
    INFO logs on every read.

v15.3 (log buffer bridge, 2026-10-26):
  - LogBufferHandler attached to the root logger bridges every
    `logger.info(...)` / `logger.warning(...)` call in the process into
    `core.log_buffer.LogBuffer`, so `/logs/recent` is no longer empty.

v15.2 (Director mount fix, 2026-10-11):
  - _mount_director_routes_directly uses the async accessor get_director()
    from services.director instead of the module-level `director` variable.
    That variable is a snapshot captured at import time (before
    init_director runs), so it was always None at mount time — which made
    all 37 Director endpoints return 404.

v15.1 (AI Control Plane):
  - routes.ai_control_plane_routes mounted — read-only projection over the
    V71 workforce tables (agent_identities, agent_coordination_requests,
    agent_capability_permissions, agent_plans, agent_budgets,
    agent_autonomous_runs, agent_evaluations). No execution authority.

v15.0 (hardening):
  - API call counter is fire-and-forget; no Redis round-trip on request path.
  - StartupGate exempts /health/detailed (debug a stuck boot).
  - Boot watchdog forces exit if boot hangs (BOOT_WATCHDOG_SECONDS, default 120).
  - /health/ready prefers the lifecycle snapshot cache; falls back to check_all().
  - Boot failure runs a best-effort partial shutdown before re-raising.
  - Boot metadata (boot_id, service_mode, python_version) in health responses.
  - Structured boot/shutdown logs.
  - _record_boot_warning sanitizes via core.redaction.

Earlier (unchanged):
  - v14.7.5+: cp_gap_routes mounted; no duplicate Timeline/E2E registration.
  - v14.7.2:  Director routes mounted DIRECTLY for full/core/director mode;
              proxy ONLY used when SERVICE_MODE=api.
  - v14.7.1:  Director proxy disabled when Director runs in-process; Event API
              mounted; JobService health DEGRADED not UNHEALTHY.
  - V71.16.1: workforce bridge install runs inside
              lifecycle._boot_autonomous_loop.
"""

from __future__ import annotations
from platform_version import PLATFORM_VERSION

import asyncio
import hmac
import json
import logging
import os
import sys
import time
import uuid
import warnings
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

from config.settings import settings
from config.logging_config import setup_logging

# Configure logging before any service/container boot so production logs stay
# structured and noisy HTTP client loggers do not flood Render stdout.
setup_logging(settings.log_level)

# Optional outbound telemetry (OTLP traces / Sentry). Both destinations are OFF
# unless an operator sets an explicit flag; import and call sites are wrapped so
# a missing optional package can never block boot. See
# docs/OBSERVABILITY_EXTERNAL_EXPORT.md.
from services.telemetry import install_telemetry, shutdown_telemetry

# ── Bridge Python logging into LogBuffer (v15.3.1) ────────────────────
# The /logs/recent endpoint reads from core.log_buffer.LogBuffer. This
# handler captures every log record from every module in the process and
# pushes it into the buffer via LogBuffer.add(level, module, message,
# correlation_id).
try:
    from core.log_buffer import LogBuffer
except Exception:  # pragma: no cover
    LogBuffer = None  # type: ignore

if LogBuffer is not None:

    class _LogBufferHandler(logging.Handler):
        """Bridge Python logging into the in-memory LogBuffer.

        Records below INFO are skipped with a cheap `levelno` pre-gate so we
        do not pay `getMessage()` formatting cost on DEBUG spam. The handler
        never raises — a broken log handler must not crash the application.
        """

        def emit(self, record: logging.LogRecord) -> None:
            try:
                if record.levelno < logging.INFO:
                    return

                msg = record.getMessage()

                # Skip this handler's own bootstrap noise (feedback loop).
                if record.name == "kanyoza.main" and "LogBuffer" in msg:
                    return

                level_name = record.levelname.upper()
                if level_name in ("CRITICAL", "ERROR"):
                    level_short = "ERROR"
                elif level_name in ("WARNING", "WARN"):
                    level_short = "WARNING"
                elif level_name == "DEBUG":
                    level_short = "DEBUG"
                else:
                    level_short = "INFO"

                # `uvicorn.access` has propagate=False, so it never reaches
                # this handler. The /logs/recent route must not emit INFO
                # logs on every read.
                LogBuffer.get_instance().add(
                    level=level_short,
                    module=record.name,
                    message=msg[:2000],
                    correlation_id=getattr(record, "correlation_id", None),
                )
            except Exception:
                # Never let the log handler crash the app.
                pass

    _log_buffer_handler = _LogBufferHandler()
    _log_buffer_handler.setLevel(logging.INFO)
    logging.getLogger().addHandler(_log_buffer_handler)

from services.verification.integration import (
    VerificationIntegrationStatus,
    close_in_process_verification,
    install_in_process_verification,
    register_unavailable_verification_route,
)
from services.verification.supervisor_health import UnconfiguredVerificationProbe

from service_container import ServiceContainer
from dependency_registry import build_container
from lifecycle import (
    boot_infrastructure,
    graceful_shutdown,
    health_registry,
    shutdown_registry,
    HealthStatus,
)

# v15.0: sanitize helper reused for boot warnings.
try:
    from core.redaction import sanitize_error_message as _sanitize_error_message
except ImportError:  # pragma: no cover

    def _sanitize_error_message(exc, max_len: int = 200) -> str:
        return str(exc)[:max_len]


from core.socket_server import create_socket_app

logger = logging.getLogger("kanyoza.main")

# Suppress known library noise
logging.getLogger("supabase_auth").setLevel(logging.CRITICAL)
warnings.filterwarnings("ignore", message=".*_refresh_token_timer.*")

# Director service URL (used only when SERVICE_MODE=api)
DIRECTOR_SERVICE_URL = os.getenv(
    "DIRECTOR_SERVICE_URL",
    "https://omnexa-director.onrender.com",
).strip().rstrip("/")

# Per-consumer budget for OODA consumer shutdown.
OODA_CONSUMER_STOP_TIMEOUT_SECONDS = 5.0


def _get_service_mode() -> str:
    """Get SERVICE_MODE from environment or settings."""
    mode = os.getenv("SERVICE_MODE", "").strip().lower()
    if not mode:
        mode = getattr(settings, "service_mode", "full")
    return mode


def _get_python_version() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"


def _cancel_task(task: Optional[asyncio.Task]) -> None:
    """Cancel a task if it exists and is still running."""
    if task is not None and not task.done():
        task.cancel()


# ═══════════════════════════════════════════════════════════════════════════
# STARTUP METADATA
#
# Kept as module globals for backward compatibility with any external reader.
# Mirrored onto app.state so multi-worker/multi-app setups see per-app values.
# ═══════════════════════════════════════════════════════════════════════════

_startup_started_at: Optional[datetime] = None
_startup_completed_at: Optional[datetime] = None
_startup_duration_seconds: float = 0.0
_boot_warnings: list[dict[str, Any]] = []


def _record_boot_warning(service: str, exc: Exception) -> None:
    """Record a startup warning for health reporting.

    Exception text is sanitized before storage.
    """
    warning = {
        "service": service,
        "error": _sanitize_error_message(exc, max_len=500),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    _boot_warnings.append(warning)
    logger.warning("Boot warning [%s]: %s", service, warning["error"])


# ═══════════════════════════════════════════════════════════════════════════
# MIDDLEWARE
# ═══════════════════════════════════════════════════════════════════════════


class ApiCallCounterMiddleware(BaseHTTPMiddleware):
    """Tracks daily API call counts in Redis. Fire-and-forget.

    dispatch never awaits Redis, so a Redis hiccup cannot slow a request
    down. The counter runs in a detached task; a strong reference is held
    until it finishes so the event loop cannot garbage-collect it.
    """

    _pending: set[asyncio.Task] = set()

    async def dispatch(self, request: Request, call_next):
        if request.url.path.startswith("/api/"):
            try:
                task = asyncio.create_task(self._count(request))
                self._pending.add(task)
                task.add_done_callback(self._pending.discard)
            except RuntimeError:
                # No running loop (tests). Skip silently.
                pass
        return await call_next(request)

    @staticmethod
    async def _count(request: Request) -> None:
        try:
            container = getattr(request.app.state, "container", None)
            if not container:
                return
            from core.redis_client import UpstashRedisClient

            redis = container.try_resolve(UpstashRedisClient)
            if not redis or not getattr(redis, "is_available", False):
                return
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            key = f"metrics:api_calls:{today}"
            count = await asyncio.to_thread(redis.incr, key)
            if count == 1:
                await asyncio.to_thread(redis.expire, key, 86400 * 2)
        except Exception:
            logger.debug("API call counter failed", exc_info=True)


class StartupGateMiddleware(BaseHTTPMiddleware):
    """Returns 503 until boot has completed.

    /health/detailed is exempt so operators can debug a stuck boot; the route
    itself is auth-gated in production.
    """

    _EXEMPT_PATHS = (
        "/health",
        "/health/live",
        "/health/ready",
        "/health/detailed",
    )

    async def dispatch(self, request: Request, call_next):
        if not getattr(request.app.state, "boot_completed", False):
            if request.url.path in self._EXEMPT_PATHS:
                return await call_next(request)
            return Response(
                content=json.dumps({
                    "status": "starting",
                    "message": "Application is still initializing. Please retry.",
                }),
                status_code=503,
                media_type="application/json",
                headers={"Retry-After": "5"},
            )
        return await call_next(request)


# ═══════════════════════════════════════════════════════════════════════════
# CONFIGURATION FUNCTIONS
# ═══════════════════════════════════════════════════════════════════════════


def _configure_middleware(app: FastAPI) -> None:
    """Register application middleware.

    NOTE ON ORDER: Starlette executes middleware in REVERSE order of
    add_middleware calls — the LAST added is OUTERMOST.

    The ordering below is intentionally preserved. A future refactor could
    make CorrelationIDMiddleware outermost and place SecurityHeaders above
    any middleware that can short-circuit; that needs verification against
    the concrete middleware implementations first.
    """
    from api.v1 import (
        SecurityHeadersMiddleware,
        RequestSizeLimitMiddleware,
        RequestTracingMiddleware,
        CorrelationIDMiddleware,
    )

    app.add_middleware(CorrelationIDMiddleware)
    app.add_middleware(RequestSizeLimitMiddleware, max_size=10_485_760)
    app.add_middleware(RequestTracingMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)

    from middleware.request_context_middleware import RequestContextMiddleware

    app.add_middleware(RequestContextMiddleware)
    logger.info("Canonical RequestContext/Auth middleware registered.")

    try:
        from middleware.traffic_capture import TrafficCaptureMiddleware

        app.add_middleware(TrafficCaptureMiddleware)
        logger.info("Traffic capture middleware registered.")
    except ImportError:
        logger.debug("Traffic capture middleware not available.")

    # Registered unconditionally and last, so it wraps the middleware above.
    # With no tracer provider installed the span is non-recording and this costs
    # one dict lookup per request; that is why enabling telemetry later is an
    # environment change, not a code change.
    try:
        from services.telemetry.middleware import TelemetrySpanMiddleware

        app.add_middleware(TelemetrySpanMiddleware)
    except Exception:  # pragma: no cover - optional dependency
        logger.debug("Telemetry span middleware not available.", exc_info=True)


def _configure_response_compression(app: FastAPI) -> bool:
    """Compress large responses when the caller accepts gzip (see the module)."""
    from middleware.response_compression import configure_response_compression

    return configure_response_compression(app)


def _configure_cors(app: FastAPI) -> None:
    """Configure CORS according to environment."""
    if settings.is_production:
        origins = settings.cors_allowed_origins
        if not origins:
            raise RuntimeError(
                "No CORS origins configured for production. "
                "Set ALLOWED_ORIGINS environment variable."
            )
        allow_creds = True
    else:
        origins = ["*"]
        allow_creds = False

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=allow_creds,
        allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Correlation-ID"],
        max_age=86400,
    )
    logger.info(
        "CORS origins: %s",
        origins if len(origins) < 5 else f"{origins[:3]}... ({len(origins)} total)",
    )


# ═══════════════════════════════════════════════════════════════════════════
# HEALTH ENDPOINTS

_verification_readiness_probe = UnconfiguredVerificationProbe(
    reason="verification_not_installed"
)
# ═══════════════════════════════════════════════════════════════════════════


def _verification_probe_for(app: FastAPI):
    """Return the readiness probe installed on this app, else the safe default."""
    return getattr(app.state, "verification_readiness_probe", None) or _verification_readiness_probe


def _verification_integration_payload(app: FastAPI) -> dict[str, Any]:
    """Non-secret verifier topology diagnostics for the authenticated health view."""
    status = getattr(app.state, "verification_integration", None)
    return {
        "configured": bool(getattr(status, "configured", False)),
        "reason": getattr(status, "reason", "verification_not_installed"),
        "signing_key_id": getattr(status, "signing_key_id", None),
        "route_prefix": getattr(status, "route_prefix", "/internal/verification"),
        "pid": os.getpid(),
        "mode": "in_process",
    }


def _boot_meta(app: FastAPI) -> dict[str, Any]:
    return {
        "boot_id": getattr(app.state, "boot_id", None),
        "service_mode": getattr(app.state, "service_mode", None),
        "python_version": getattr(app.state, "python_version", None),
    }


def _telemetry_payload() -> dict[str, Any]:
    """External telemetry state for the authenticated health view.

    Sanitized by construction: ``telemetry_status`` never returns the OTLP
    endpoint, exporter headers or the Sentry DSN.
    """
    try:
        from services.telemetry import telemetry_status

        return telemetry_status()
    except Exception:
        return {"status": "unavailable", "reason": "telemetry_status_failed"}


def _liveness_payload(app: FastAPI) -> dict[str, Any]:
    uptime = (
        round((datetime.now(timezone.utc) - _startup_started_at).total_seconds(), 1)
        if _startup_started_at
        else 0
    )
    return {
        "status": "alive",
        "version": PLATFORM_VERSION,
        "uptime_seconds": uptime,
        **_boot_meta(app),
    }


async def _read_health_snapshot(caller: str) -> dict[str, Any]:
    """Prefer the cached snapshot from the health monitor.

    Falls back to a live check_all() only if no snapshot exists yet.
    """
    try:
        snapshot = health_registry.read_snapshot()
    except AttributeError:
        snapshot = {}

    if not snapshot:
        try:
            snapshot = await health_registry.check_all()
        except Exception as exc:
            logger.warning(
                "%s: registry probe failed: %s", caller, _sanitize_error_message(exc)
            )
            snapshot = {}
    return snapshot


def _health_monitor_instance(app: FastAPI):
    """Return the already-created HealthMonitor, never construct it lazily."""
    container = getattr(app.state, "container", None)
    if container is None:
        return None
    try:
        from services.health_monitor_service import HealthMonitorService

        getter = getattr(container, "try_get_instance", None)
        if callable(getter):
            return getter(HealthMonitorService)
        return container.try_resolve(HealthMonitorService)
    except Exception:
        return None


def _build_readiness(app: FastAPI, snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build the truthful readiness projection from cached evidence only."""
    from services.operational_readiness import (
        build_operational_readiness,
        default_worker_specs,
    )
    from services.kdo_engineering_worker_heartbeat import engineering_readiness_kwargs

    reports = snapshot if snapshot is not None else health_registry.read_snapshot()
    monitor = _health_monitor_instance(app)
    dependency_statuses = monitor.dependency_statuses() if monitor is not None else None
    dependency_observed_at = (
        monitor.dependency_observed_at() if monitor is not None else None
    )
    return build_operational_readiness(
        health_reports=reports,
        worker_specs=default_worker_specs(),
        dependency_statuses=dependency_statuses,
        dependency_observed_at=dependency_observed_at,
        liveness={
            "api_process": "alive" if getattr(app.state, "boot_completed", False) else "starting",
            "boot_completed": bool(getattr(app.state, "boot_completed", False)),
        },
        **engineering_readiness_kwargs(),
    )


def _public_worker_summary(workers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip local paths/PIDs from worker evidence on public endpoints."""
    keys = (
        "worker_id",
        "display_name",
        "state",
        "configured",
        "enabled",
        "running",
        "healthy",
        "reason",
        "required",
    )
    return [{key: worker.get(key) for key in keys} for worker in workers]


def _register_health_endpoints(app: FastAPI) -> None:
    """Register liveness, readiness and detailed health endpoints."""

    @app.get("/health")
    @app.head("/health")
    async def liveness_check():
        return _liveness_payload(app)

    @app.get("/health/live")
    @app.head("/health/live")
    async def live_check():
        return _liveness_payload(app)

    @app.get("/health/ready")
    @app.head("/health/ready")
    async def readiness_check():
        if not getattr(app.state, "boot_completed", False):
            return Response(
                content=json.dumps({"status": "not_ready", "reason": "Boot in progress"}),
                status_code=503,
                media_type="application/json",
            )

        snapshot = await _read_health_snapshot("readiness_check")
        readiness = _build_readiness(app, snapshot)
        boot_warnings = list(getattr(app.state, "boot_warnings", None) or _boot_warnings)
        verification_engine = await _verification_probe_for(app).check()

        if not readiness["api_ready"] or boot_warnings:
            reasons = list(readiness["reasons"])
            reasons.extend(f"boot_warning:{warning}" for warning in boot_warnings)
            return Response(
                content=json.dumps({
                    "status": "not_ready",
                    "reason": "Required services do not have fresh healthy evidence",
                    "api_state": readiness["api_state"],
                    "platform_state": readiness["platform_state"],
                    "platform_ready": readiness["platform_ready"],
                    "reasons": reasons[:25],
                    "workers": _public_worker_summary(readiness["workers"]),
                    "liveness": readiness["liveness"],
                    "boot_warnings": boot_warnings,
                    "verification_engine": verification_engine,
                    **_boot_meta(app),
                }, default=str),
                status_code=503,
                media_type="application/json",
                headers={"Retry-After": "10"},
            )
        return {
            "status": "ready",
            "api_state": readiness["api_state"],
            "platform_state": readiness["platform_state"],
            "platform_ready": readiness["platform_ready"],
            "workers": _public_worker_summary(readiness["workers"]),
            "liveness": readiness["liveness"],
            "evidence": readiness["evidence"],
            "verification_engine": verification_engine,
            **_boot_meta(app),
        }

    @app.get("/health/detailed")
    async def detailed_health(request: Request):
        if settings.is_production:
            token = request.headers.get("X-API-Key", "")
            auth_header = request.headers.get("Authorization", "")
            if not token and auth_header.startswith("Bearer "):
                token = auth_header[7:]
            master_token = getattr(settings, "master_api_token", "") or ""
            if not master_token or not token or not hmac.compare_digest(token, master_token):
                raise HTTPException(status_code=401, detail="Authentication required")
        return await _build_health_response(app)


async def _build_health_response(app: FastAPI) -> dict[str, Any]:
    """Build the detailed platform health response."""
    if not getattr(app.state, "boot_completed", False):
        return {
            "status": "starting",
            "version": PLATFORM_VERSION,
            "uptime_seconds": 0,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            **_boot_meta(app),
        }

    service_health = await _read_health_snapshot("detailed_health")
    readiness = _build_readiness(app, service_health)
    verification_engine = await _verification_probe_for(app).check()

    if readiness["platform_state"] == "not_ready":
        overall = "unhealthy"
    elif readiness["platform_state"] == "unknown":
        overall = "unknown"
    elif readiness["platform_state"] == "degraded" or _boot_warnings:
        overall = "degraded"
    else:
        overall = "healthy"

    uptime = (
        (datetime.now(timezone.utc) - _startup_started_at).total_seconds()
        if _startup_started_at
        else 0
    )

    snapshot_age = None
    try:
        reader = getattr(health_registry, "read_snapshot_age_seconds", None)
        if callable(reader):
            snapshot_age = reader()
    except Exception:
        pass

    return {
        "status": overall,
        "version": PLATFORM_VERSION,
        "uptime_seconds": round(uptime, 1),
        "boot_duration_seconds": round(_startup_duration_seconds, 3),
        "boot_warnings": len(_boot_warnings),
        "health_snapshot_age_seconds": (
            round(snapshot_age, 2) if snapshot_age is not None else None
        ),
        "services": {name: report.to_dict() for name, report in service_health.items()},
        "verification_engine": verification_engine,
        "verification_integration": _verification_integration_payload(app),
        # Reports whether external telemetry is exporting, and why not. It
        # deliberately does not influence `status`: an unavailable collector is
        # not a platform-health failure.
        "telemetry": _telemetry_payload(),

        "readiness": {
            **{
                key: readiness[key]
                for key in (
                    "schema_version",
                    "generated_at",
                    "authority",
                    "liveness",
                    "api_state",
                    "api_ready",
                    "platform_state",
                    "platform_ready",
                    "reasons",
                    "services",
                    "evidence",
                )
            },
            "workers": _public_worker_summary(readiness["workers"]),
        },
        "checked_at": datetime.now(timezone.utc).isoformat(),
        **_boot_meta(app),
    }


# ═══════════════════════════════════════════════════════════════════════════
# EVENT API MOUNTING
# ═══════════════════════════════════════════════════════════════════════════


def _mount_event_api(app: FastAPI) -> None:
    """Mount Event API routes for real-time event observability."""
    try:
        from routes.event_api import register_event_api_routes

        register_event_api_routes(app)
        logger.info("Event API routes mounted (/api/v1/events/*).")
    except ImportError:
        logger.debug("Event API routes not available — skipping.")
    except Exception as exc:
        logger.warning("Event API mount failed: %s", str(exc)[:300])


# ═══════════════════════════════════════════════════════════════════════════
# DIRECTOR ROUTES
# ═══════════════════════════════════════════════════════════════════════════


def _mount_director_routes_directly(app: FastAPI) -> None:
    """Mount Director routes DIRECTLY from the services.director package.

    Uses the async accessor get_director() rather than the module-level
    `director` variable. That variable is a snapshot captured at import time,
    when the Director singleton is still None; init_director() later
    reassigns services.director.api.director, but the name re-exported by
    services/director/__init__.py is a separate binding that is never
    updated. Using it made every /director/* request return 404.

    get_director() always returns the current live instance. This function
    schedules the mount on the running event loop; when called from
    create_app() at import time (no loop), the mount defers to the lifespan
    call after boot_infrastructure.
    """
    try:
        from services.director import create_app as create_director_app
        from services.director import get_director
    except ImportError as exc:
        logger.warning("Director module not available: %s", exc)
        return

    if getattr(app.state, "director_routes_mounted", False):
        return

    async def _resolve_and_mount() -> None:
        try:
            director = await get_director()
            if director is None:
                logger.warning("Director instance is None — routes not mounted")
                return
            if getattr(app.state, "director_routes_mounted", False):
                return
            app.mount("/director", create_director_app(director, redis_client=getattr(app.state, "redis_client", None)))
            app.state.director_routes_mounted = True
            logger.info("✅ Director routes mounted directly at /director/*")
        except Exception as exc:
            logger.warning("Director route mounting failed (async): %s", exc)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # Called from create_app() at import time: no running loop and no
        # initialized Director. The lifespan mounts it after
        # boot_infrastructure initializes the Director.
        logger.debug("No running loop for Director mount — deferring to lifespan")
        return

    # Keep a reference so the task cannot be garbage-collected mid-flight.
    app.state.director_mount_task = loop.create_task(
        _resolve_and_mount(), name="director-mount"
    )


def _mount_director_proxy(app: FastAPI) -> None:
    """Mount /director/* proxy ONLY when Director is on a SEPARATE instance."""

    service_mode = _get_service_mode()

    if service_mode in ("full", "core", "director"):
        logger.info(
            "Director proxy DISABLED — Director runs in-process (SERVICE_MODE=%s)",
            service_mode,
        )
        _mount_director_routes_directly(app)
        return

    logger.info(
        "Director proxy ENABLED: /director/* -> %s (SERVICE_MODE=%s)",
        DIRECTOR_SERVICE_URL,
        service_mode,
    )

    request_hop_by_hop_headers = {
        "host", "content-length", "connection", "transfer-encoding", "accept-encoding",
    }
    response_hop_by_hop_headers = {
        "content-length", "connection", "transfer-encoding", "content-encoding",
    }

    @app.api_route("/director/{path:path}", methods=["GET"], operation_id="director_proxy_get")
    @app.api_route("/director/{path:path}", methods=["POST"], operation_id="director_proxy_post")
    @app.api_route("/director/{path:path}", methods=["PUT"], operation_id="director_proxy_put")
    @app.api_route("/director/{path:path}", methods=["DELETE"], operation_id="director_proxy_delete")
    @app.api_route("/director/{path:path}", methods=["PATCH"], operation_id="director_proxy_patch")
    @app.api_route("/director/{path:path}", methods=["OPTIONS"], operation_id="director_proxy_options")
    @app.api_route("/director/{path:path}", methods=["HEAD"], operation_id="director_proxy_head")
    async def proxy_director(request: Request, path: str):
        target_url = f"{DIRECTOR_SERVICE_URL}/{path}"
        headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower() not in request_hop_by_hop_headers
        }
        headers["accept-encoding"] = "identity"
        params = list(request.query_params.multi_items())
        body = await request.body()

        try:
            client = getattr(request.app.state, "director_http_client", None)
            if client is None:
                client = httpx.AsyncClient(
                    timeout=httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0),
                    follow_redirects=False,
                )
                request.app.state.director_http_client = client

            upstream = await client.request(
                method=request.method,
                url=target_url,
                headers=headers,
                params=params,
                content=body if body else None,
            )

            response_headers: dict[str, str] = {}
            for key, value in upstream.headers.items():
                if key.lower() in response_hop_by_hop_headers:
                    continue
                response_headers[key] = value

            cors_origin = "*"
            try:
                from config.settings import settings as _cors_settings

                if _cors_settings.is_production:
                    allowed = _cors_settings.cors_allowed_origins
                    request_origin = request.headers.get("origin", "")
                    if request_origin and request_origin in allowed:
                        cors_origin = request_origin
                    elif allowed:
                        cors_origin = allowed[0]
            except Exception:
                pass

            response_headers.setdefault("Access-Control-Allow-Origin", cors_origin)
            response_headers.setdefault(
                "Access-Control-Allow-Methods",
                "GET, POST, PUT, DELETE, PATCH, OPTIONS, HEAD",
            )
            response_headers.setdefault(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, X-API-Key, X-Correlation-ID",
            )

            return Response(
                content=upstream.content,
                status_code=upstream.status_code,
                headers=response_headers,
            )

        except httpx.TimeoutException:
            logger.warning("Director proxy timeout: %s %s", request.method, request.url.path)
            return Response(
                content=json.dumps({"status": "error", "error": "Director service timeout"}),
                status_code=504,
                media_type="application/json",
            )
        except httpx.ConnectError:
            logger.warning("Director proxy unavailable: %s", DIRECTOR_SERVICE_URL)
            return Response(
                content=json.dumps({"status": "error", "error": "Director service unavailable"}),
                status_code=503,
                media_type="application/json",
            )
        except httpx.RequestError as exc:
            logger.warning("Director proxy request failed: %s", str(exc)[:200])
            return Response(
                content=json.dumps({"status": "error", "error": "Director service request failed"}),
                status_code=502,
                media_type="application/json",
            )
        except Exception:
            logger.exception("Unexpected Director proxy failure: %s", request.url.path)
            return Response(
                content=json.dumps({"status": "error", "error": "Director proxy failure"}),
                status_code=502,
                media_type="application/json",
            )


# ═══════════════════════════════════════════════════════════════════════════
# ROUTE MOUNTING
# ═══════════════════════════════════════════════════════════════════════════


def _mount_routes(app: FastAPI) -> None:
    """Mount core application routers."""
    route_modules = [
        ("API v1", "api.v1", "router"),
        ("KDO Engineering Console", "routes.kdo_engineering_console", "router"),
        ("KDO System Testing", "routes.kdo_system_testing_routes", "router"),
        ("GrowthBridge Article Preview", "routes.growthbridge_article_console", "router"),
        ("Rule Engine", "routes.rule_routes", "router"),
        ("Meta Engine", "routes.meta_routes", "router"),
        ("Email Service", "routes.email_routes", "router"),
        ("Personal Email Triage", "routes.email_triage_routes", "router"),
        ("Webhook", "routes.webhook", "router"),
        ("Sensor Status", "routes.sensor_routes", "router"),
    ]

    for name, module_path, attr in route_modules:
        try:
            module = __import__(module_path, fromlist=[attr])
            router = getattr(module, attr, None)
            if router:
                app.include_router(router)
                logger.info("%s routes mounted.", name)
        except ImportError:
            logger.debug("%s routes not available — skipping.", name)
        except Exception as exc:
            logger.warning("%s routes failed to mount: %s", name, str(exc)[:300])

    # Canonical /api/v1 contract routes — mount ONCE only (no duplicate loop)
    canonical_v1_routes = [
        ("Timeline", "api.timeline_routes", "router"),
        ("E2E", "api.e2e_routes", "router"),
        ("KCPG Action Intent Bridge", "api.action_intent_routes", "router"),
    ]
    for name, module_path, attr in canonical_v1_routes:
        try:
            module = __import__(module_path, fromlist=[attr])
            router = getattr(module, attr, None)
            if router is not None:
                app.include_router(router)
                logger.info("%s routes mounted.", name)
            else:
                logger.error("%s module has no router; refusing silent omission.", name)
        except Exception as exc:
            logger.error("%s routes failed to mount: %s", name, str(exc)[:300])

    control_plane_routes = [
        ("Metabolism", "api.metabolism_routes", "router"),
        ("Organism Body", "api.organism_body_routes", "router"),
        ("Outbox", "api.outbox_routes", "router"),
        ("Reports", "api.report_routes", "router"),
        ("SLO", "api.slo_routes", "router"),
        ("Observability", "api.observability_routes", "router"),
        ("Web Intelligence", "api.web_intelligence", "router"),
        ("Content Intelligence & Business Automation",
         "api.content_intelligence_automation", "router"),
        ("Unified Health", "api.health_unified", "router"),
        ("Council", "routes.council_routes", "router"),
        ("Circulation", "routes.circulation_routes", "router"),
        ("Pulse", "routes.pulse_routes", "router"),
        ("Production Runtime Convergence", "routes.production_runtime_routes", "router"),
        ("Autonomous Workforce Bridge", "routes.autonomous_workforce_bridge_routes", "router"),
        ("Durable Workforce Execution", "routes.workforce_execution_routes", "router"),
        ("Production Route/Event Wiring", "routes.runtime_wiring_routes", "router"),
        ("Legacy Runtime Authority Fence", "routes.legacy_runtime_fencing_routes", "router"),
        ("Command Center Read Model", "routes.command_center_routes", "router"),
        ("Workspace Inspection (read-only)", "routes.inspection_routes", "router"),
        ("Operational Attention", "routes.operational_attention_routes", "router"),
        ("Failure Recovery", "routes.failure_recovery_routes", "router"),
        ("Connector Fabric", "routes.connector_fabric_routes", "router"),
        ("Tenant Health Observation", "routes.tenant_health_observation_routes", "router"),
        ("Sector Pack Portfolio", "routes.sector_pack_routes", "router"),
        ("Business Onboarding", "routes.business_onboarding_routes", "router"),
        ("Website Integrations", "api.website_integrations", "router"),
        ("AI Control Plane", "routes.ai_control_plane_routes", "router"),
        ("Intelligence Brain", "routes.intelligence_brain_routes", "router"),
        ("Species Control Plane", "routes.species_routes", "router"),
    ]
    for name, module_path, attr in control_plane_routes:
        try:
            module = __import__(module_path, fromlist=[attr])
            router = getattr(module, attr, None)
            if router is not None:
                app.include_router(router)
                if module_path == "api.content_intelligence_automation":
                    public_router = getattr(module, "public_router", None)
                    if public_router is not None:
                        app.include_router(public_router)
                        logger.info("Business Automation public ingress routes mounted.")
                logger.info("%s control-plane routes mounted.", name)
            else:
                logger.error("%s module has no router; refusing silent omission.", name)
        except Exception as exc:
            logger.error("%s control-plane routes failed to mount: %s", name, str(exc)[:300])

    # Complete backend contract routes — authoritative runtime/DB surfaces.
    try:
        from routes.backend_contract_routes import register_backend_contract_routes

        register_backend_contract_routes(app)
        logger.info("Backend contract routes mounted.")
    except Exception as exc:
        logger.error("Backend contract routes failed to mount: %s", str(exc)[:300])

    try:
        from routes.autonomy_routes import register_autonomy_routes

        register_autonomy_routes(app)
        logger.info("Autonomy governance routes mounted.")
    except Exception as exc:
        logger.error("Autonomy routes failed to mount: %s", str(exc)[:300])

    try:
        from routes.cp_surface_routes import register_cp_surface_routes

        register_cp_surface_routes(app)
        logger.info("CP surface routes (former stubs) mounted.")
    except Exception as exc:
        logger.error("CP surface routes failed to mount: %s", str(exc)[:300])

    try:
        from routes.cp_gap_routes import register_cp_gap_routes

        register_cp_gap_routes(app)
        logger.info("CP gap / compatibility routes mounted.")
    except ImportError:
        logger.debug("CP gap routes not available — skipping.")
    except Exception as exc:
        logger.warning("CP gap routes mount failed: %s", str(exc)[:300])

    _mount_plugin(app, "github_connector", "GitHub Connector")

    try:
        from routes.code_intel_routes import router as code_intel_router

        app.include_router(code_intel_router)
        logger.info("Code Intelligence routes mounted.")
    except ImportError:
        logger.debug("Code Intelligence routes not available.")
    except Exception as exc:
        logger.warning("Code Intelligence routes failed to mount: %s", str(exc)[:300])


def _mount_plugin(app: FastAPI, plugin_name: str, display_name: str) -> None:
    """Mount public and admin routes for an optional plugin."""
    try:
        public_module = __import__(
            f"plugins.{plugin_name}.routes.public", fromlist=["router"]
        )
        admin_module = __import__(
            f"plugins.{plugin_name}.routes.admin", fromlist=["router"]
        )
        public_router = getattr(public_module, "router", None)
        admin_router = getattr(admin_module, "router", None)

        if public_router:
            app.include_router(public_router)
        if admin_router:
            app.include_router(admin_router)
        logger.info("%s plugin routes mounted.", display_name)
    except ImportError:
        logger.debug("%s plugin not available — skipping.", display_name)
    except Exception as exc:
        logger.warning("%s mount failed: %s", display_name, str(exc)[:300])


# ═══════════════════════════════════════════════════════════════════════════
# POST-BOOT HELPERS
# ═══════════════════════════════════════════════════════════════════════════


def _resolve_redis(container: ServiceContainer):
    try:
        from core.redis_client import UpstashRedisClient

        redis = container.try_resolve(UpstashRedisClient)
        if redis:
            logger.info("Redis client resolved for wiring.")
        return redis
    except Exception as exc:
        logger.debug("Redis not available: %s", exc)
        return None


def _init_api_stores(app: FastAPI, redis_client) -> None:
    from api.v1_stores import DraftStore, AsyncAuditLog, AsyncWorkflowHistory, AsyncKeyStore

    app.state.draft_store = DraftStore(redis_client=redis_client)
    app.state.audit_log = AsyncAuditLog(maxlen=200)

    _sb = None
    try:
        from services.supabase import supabase_service

        _sb = supabase_service.service_client or supabase_service.client
    except Exception:
        pass
    app.state.workflow_history = AsyncWorkflowHistory(maxlen=200, supabase_client=_sb)

    app.state.key_store = AsyncKeyStore()

    # Wrap the seed task so exceptions are logged, not swallowed by the event
    # loop's "Task exception was never retrieved" warning.
    async def _seed_and_log() -> None:
        try:
            await app.state.audit_log.seed_from_supabase()
        except Exception:
            logger.exception("audit-log seed failed")

    try:
        app.state.audit_log_seed_task = asyncio.create_task(
            _seed_and_log(), name="audit-log-seed"
        )
    except Exception as exc:
        logger.debug("Audit log seeding skipped: %s", exc)

    logger.info("API stores initialized (DraftStore, AuditLog, WorkflowHistory, KeyStore).")


async def _draft_cleanup_loop(app: FastAPI) -> None:
    while True:
        try:
            await asyncio.sleep(3600)
            await app.state.draft_store.cleanup_expired()
            logger.debug("Draft cleanup completed.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Draft cleanup error: %s", exc)


# ═══════════════════════════════════════════════════════════════════════════
# LIFESPAN HELPERS
# ═══════════════════════════════════════════════════════════════════════════


def _start_boot_watchdog(app: FastAPI) -> asyncio.Task:
    """Force-exit the process if boot does not complete in time."""
    seconds = float(os.getenv("BOOT_WATCHDOG_SECONDS", "120"))

    async def _watchdog() -> None:
        await asyncio.sleep(seconds)
        if not getattr(app.state, "boot_completed", False):
            logger.critical(
                "Boot watchdog exceeded %.0fs; forcing process exit", seconds
            )
            os._exit(1)

    return asyncio.create_task(_watchdog(), name="boot-watchdog")


async def _start_dream_system(app: FastAPI, container: ServiceContainer) -> None:
    """Start the canonical DreamSystem singleton."""
    try:
        from core.dreams import dream_system as canonical_dream_system

        try:
            from council.personas import get_council

            council_for_dreams = get_council()
        except Exception:
            council_for_dreams = None

        canonical_dream_system._container = container
        canonical_dream_system._council = council_for_dreams
        # The global DreamSystem is platform-scoped. A process-wide default
        # must never impersonate a tenant workspace in a multi-tenant runtime.
        canonical_dream_system.workspace_id = None
        await canonical_dream_system.start()
        app.state.dream_system = canonical_dream_system
        logger.info(
            "DreamSystem started (council=%s, workspace=%s)",
            "yes" if council_for_dreams else "no",
            canonical_dream_system.workspace_id or "platform",
        )
    except ImportError as exc:
        logger.warning("DreamSystem module not available: %s", exc)
    except Exception as exc:
        logger.exception("DreamSystem start failed")
        _record_boot_warning("dream_system", exc)


async def _start_ooda_consumers(app: FastAPI, container: ServiceContainer) -> None:
    """Start OODA consumers.

    They translate autonomous-loop events into real governed actions. Without
    them, heal_command / escalation_request / prediction_alert are no-ops.
    """
    try:
        from services.workforce.consumers import start_all_consumers

        app.state.ooda_consumers = await start_all_consumers(app, container)
        logger.info("OODA consumers started (%d)", len(app.state.ooda_consumers))
    except ImportError as exc:
        logger.warning("OODA consumers module not available: %s", exc)
    except Exception as exc:
        logger.exception("OODA consumers start failed")
        _record_boot_warning("ooda_consumers", exc)


async def _stop_ooda_consumers(app: FastAPI) -> None:
    """Stop OODA consumers before container shutdown.

    Each stop() gets its own timeout so one hung consumer cannot stall the
    rest of shutdown.
    """
    for consumer in getattr(app.state, "ooda_consumers", None) or []:
        try:
            if hasattr(consumer, "stop"):
                await asyncio.wait_for(
                    consumer.stop(), timeout=OODA_CONSUMER_STOP_TIMEOUT_SECONDS
                )
        except asyncio.TimeoutError:
            logger.warning(
                "OODA consumer stop timed out after %.0fs: %r",
                OODA_CONSUMER_STOP_TIMEOUT_SECONDS,
                consumer,
            )
        except Exception:
            logger.debug("OODA consumer stop failed", exc_info=True)


async def _stop_dream_system(app: FastAPI) -> None:
    """Stop the dream system before graceful_shutdown so its task does not
    try to write to a torn-down container."""
    dream_system = getattr(app.state, "dream_system", None)
    if dream_system is None:
        return
    try:
        await dream_system.stop()
        logger.info("DreamSystem stopped")
    except Exception:
        logger.exception("DreamSystem shutdown failed")


# ═══════════════════════════════════════════════════════════════════════════
# LIFESPAN
# ═══════════════════════════════════════════════════════════════════════════


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _startup_started_at, _startup_completed_at, _startup_duration_seconds

    _startup_started_at = datetime.now(timezone.utc)
    startup_start = time.monotonic()
    service_mode = _get_service_mode()
    _boot_warnings.clear()

    app.state.boot_id = uuid.uuid4().hex
    app.state.service_mode = service_mode
    app.state.python_version = _get_python_version()
    app.state.boot_completed = False
    app.state.boot_warnings = []

    logger.info(
        "app.boot.start",
        extra={
            "event": "app.boot.start",
            "boot_id": app.state.boot_id,
            "version": PLATFORM_VERSION,
            "environment": settings.environment,
            "service_mode": service_mode,
            "python": app.state.python_version,
            "log_level": settings.log_level,
        },
    )

    watchdog_task = _start_boot_watchdog(app)

    # Optional external telemetry, installed before any boot work so boot spans
    # are sampled too. Flag-gated off by default and total: a bad endpoint, a
    # missing optional package or an unreachable collector degrades to
    # "disabled"/"unavailable" and boot continues.
    install_telemetry(
        app,
        default_service_name=f"kdo-{service_mode or 'full'}",
        default_version=PLATFORM_VERSION,
        default_environment=settings.environment,
    )

    # Anything that raises before the phased boot must also stop the
    # watchdog; otherwise it would later force-exit a process that is already
    # failing for a different, properly reported reason.
    try:
        settings.validate_required()
        logger.info("Building service container...")

        container: ServiceContainer = build_container()
        app.state.container = container

# U2 producer provenance is installed on the existing canonical bus
        # only when producer keys are configured and migration 158's column
        # passes a read-only schema probe. No second bus is constructed here.
        app.state.tenant_facebook_provenance_enabled = False
        app.state.tenant_facebook_provenance_key_id = None
        app.state.tenant_facebook_health_service = None
        try:
            from core.unified_bus import UnifiedEventBus
            from core.event_provenance_runtime import install_tenant_facebook_provenance
            from services.supabase import get_service_client_from_settings

            provenance_bus = container.try_resolve(UnifiedEventBus)
            service_role_client = get_service_client_from_settings()
            provenance_result = install_tenant_facebook_provenance(
                provenance_bus,
                supabase_client=service_role_client,
            )
            if provenance_result.enabled:
                # Keep the capability-bearing runtime attached to the canonical
                # bus; expose only non-sensitive status to request handlers.
                app.state.tenant_facebook_provenance_enabled = True
                app.state.tenant_facebook_provenance_key_id = provenance_result.runtime.active_key_id
                logger.info(
                    "U2 tenant Facebook event provenance installed (key_id=%s)",
                    provenance_result.runtime.active_key_id,
                )
                logger.info(
                    "U2 tenant Facebook health producer readiness: %s",
                    "ready" if provenance_result.runtime.health_evidence_ready
                    else "disabled pending health evidence migration attestation",
                )
                if provenance_result.runtime.health_evidence_ready:
                    try:
                        from services.v69_tenant_facebook_health_service import (
                            build_tenant_facebook_health_observation_service,
                        )
                        app.state.tenant_facebook_health_service = (
                            build_tenant_facebook_health_observation_service(
                                runtime=provenance_result.runtime,
                                service_role_client=service_role_client,
                            )
                        )
                        logger.info(
                            "U2 tenant Facebook health observation service composed (observe-only)."
                        )
                    except Exception:
                        app.state.tenant_facebook_health_service = None
                        logger.warning(
                            "U2 tenant Facebook health observation service remains disabled"
                        )
            else:
                logger.info(
                    "U2 tenant Facebook event provenance remains disabled (%s)",
                    provenance_result.reason,
                )
        except Exception:
            # Provenance is opt-in and must never prevent ordinary boot. The
            # producer itself remains unavailable unless the complete gate
            # succeeds; do not log configuration values or exception payloads.
            logger.warning(
                "U2 tenant Facebook event provenance composition failed closed"
            )

        redis_client = _resolve_redis(container)
        app.state.redis_client = redis_client
    except Exception as exc:
        _record_boot_warning("container_build", exc)
        app.state.boot_warnings = list(_boot_warnings)
        _cancel_task(watchdog_task)
        raise

    # V71 runtime composition.
    try:
        from services.v71_13_production_runtime_convergence import install_production_runtime

        install_production_runtime(app, container)
        logger.info("V71.13 production runtime convergence installed.")

        from services.v71_14_production_route_event_wiring import install_route_event_wiring

        install_route_event_wiring(app, container)
        logger.info("V71.14 production route/event wiring installed.")

        from services.v71_15_legacy_runtime_authority_fencing import install_legacy_runtime_fencing

        install_legacy_runtime_fencing(app, container)
        logger.info("V71.15 legacy runtime authority fencing installed.")

        from services.v71_17_durable_workforce_execution import install_workforce_execution_coordinator

        install_workforce_execution_coordinator(app, container)
        logger.info("V71.17 durable workforce execution coordinator installed.")

        from services.v71_17_durable_workforce_execution_convergence import (
            install_durable_workforce_execution_convergence,
        )

        install_durable_workforce_execution_convergence(app, container)
        logger.info("V71.17 durable workforce execution convergence installed.")

        from services.v71_18_workforce_control_plane_persistence import (
            install_workforce_control_plane_persistence,
        )

        install_workforce_control_plane_persistence(app, container)
        logger.info("V71.18 workforce control-plane persistence installed.")
    except Exception as exc:
        _record_boot_warning("v71_runtime_convergence", exc)
        app.state.boot_warnings = list(_boot_warnings)
        _cancel_task(watchdog_task)
        raise

    # ── PHASED BOOT ──
    try:
        await boot_infrastructure(app, container)
        logger.info("Phased boot sequence complete.")
        if service_mode in ("full", "core", "director"):
            _mount_director_routes_directly(app)
            app.openapi_schema = None

        # ── IN-PROCESS VERIFIER ──
        # Compose after the canonical AI gateway/orchestrator is booted so the
        # verifier reuses that single provider stack. Routes are registered here,
        # before the application starts serving traffic. Missing or invalid
        # configuration still registers the fail-closed 503 route.
        try:
            app.state.verification_integration = install_in_process_verification(app)
        except Exception:
            reason = "in_process_verification_install_failed"
            logger.exception("In-process verification install failed")
            register_unavailable_verification_route(app, reason=reason)
            app.state.verification_readiness_probe = UnconfiguredVerificationProbe(reason=reason)
            app.state.verification_integration = VerificationIntegrationStatus(
                configured=False, reason=reason
            )

        await _start_dream_system(app, container)
        await _start_ooda_consumers(app, container)

    except SystemExit:
        _cancel_task(watchdog_task)
        raise
    except Exception as exc:
        _record_boot_warning("boot_sequence", exc)
        app.state.boot_completed = False
        app.state.boot_warnings = list(_boot_warnings)
        try:
            await asyncio.wait_for(graceful_shutdown(container), timeout=15.0)
        except Exception:
            logger.exception("Partial shutdown during boot failure also failed")
        _cancel_task(watchdog_task)
        raise

    # Event API init.
    if service_mode in ("full", "api", ""):
        try:
            from routes.event_api import init_event_api

            await init_event_api()
            logger.info("Event API initialized — capturing live events.")
        except ImportError:
            logger.debug("Event API not available — event capture skipped.")
        except Exception as exc:
            logger.warning("Event API initialization failed: %s", str(exc)[:200])

        _init_api_stores(app, redis_client)

    cleanup_task: Optional[asyncio.Task] = None

    if service_mode in ("api", ""):
        app.state.director_http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0),
            follow_redirects=False,
        )
        await shutdown_registry.register(
            "DirectorHTTPClient",
            lambda: app.state.director_http_client.aclose()
            if app.state.director_http_client is not None
            else None,
            timeout_seconds=10.0,
        )

        cleanup_task = asyncio.create_task(
            _draft_cleanup_loop(app), name="draft-cleanup-loop"
        )
        await shutdown_registry.register(
            "DraftCleanup",
            lambda: _cancel_task(cleanup_task),
            timeout_seconds=5.0,
        )

    # Boot succeeded — stop the watchdog.
    if not watchdog_task.done():
        watchdog_task.cancel()
        try:
            await watchdog_task
        except asyncio.CancelledError:
            pass

    app.state.boot_completed = True
    app.state.boot_warnings = list(_boot_warnings)
    _startup_completed_at = datetime.now(timezone.utc)
    _startup_duration_seconds = time.monotonic() - startup_start

    logger.info(
        "app.boot.complete",
        extra={
            "event": "app.boot.complete",
            "boot_id": app.state.boot_id,
            "duration_s": round(_startup_duration_seconds, 3),
            "warnings": len(_boot_warnings),
        },
    )
    for warning in _boot_warnings:
        logger.warning("  ⚠ %s: %s", warning["service"], warning["error"])

    # Start the knowledge evidence backlog sweep only after the complete
    # application boot. It runs on this existing single web process; no paid
    # worker/cron resource is required.
    try:
        from api.routers.knowledge import start_knowledge_review_sweep_scheduler
        await start_knowledge_review_sweep_scheduler()
    except Exception:
        logger.exception("knowledge review sweep scheduler failed to start")

    # Failed-job recovery is independent of the Director's degradation threshold.
    # The transactional RPC archives non-resumable FAILED rows, preserves rows whose
    # external outcome is ambiguous, and only hands a row back to a worker when a
    # durable workflow checkpoint proves an exact-step resume.
    try:
        from services.failed_job_sweep_scheduler import start_failed_job_sweep_scheduler
        await start_failed_job_sweep_scheduler()
    except Exception:
        logger.exception("autonomous failed-job sweep scheduler failed to start")

    # Personal Gmail cleanup runs on the existing app process. Per-account
    # database leases prevent duplicate cycles; only owner-enabled accounts
    # with the granted Gmail modify scope can be mutated.
    try:
        from services.email_cleanup_scheduler import start_email_cleanup_scheduler
        await start_email_cleanup_scheduler()
    except Exception:
        logger.exception("personal Gmail cleanup scheduler failed to start")

    # The System Testing Engine's durable worker is managed inside this KDO
    # process. PostgreSQL leases/idempotency coordinate instances; no separate
    # Render worker or paid cron service is needed.
    try:
        from services.kdo_system_testing_scheduler import start_system_testing_scheduler
        await start_system_testing_scheduler()
    except Exception:
        logger.exception("KDO System Testing Engine scheduler failed to start")

    # The Director workload session supervisor runs inside this existing
    # backend process so proactive renewal never depends on a mission
    # dispatch. It fails closed on incomplete configuration and never blocks
    # API boot.
    try:
        from services.director_workload_identity_client import (
            start_director_workload_session_supervisor,
        )
        start_director_workload_session_supervisor(
            service_mode=service_mode,
            default_workspace_id=(
                os.getenv("DEFAULT_WORKSPACE_ID", "").strip()
                or getattr(settings, "default_workspace_id", "")
            ),
        )
    except Exception:
        logger.exception("Director workload session supervisor failed to start")

    # ── YIELD: hand control to the application ──
    try:
        yield
    finally:
        try:
            from services.kdo_system_testing_scheduler import stop_system_testing_scheduler
            await stop_system_testing_scheduler()
        except Exception:
            logger.exception("KDO System Testing Engine scheduler failed to stop")

        try:
            from services.failed_job_sweep_scheduler import stop_failed_job_sweep_scheduler
            await stop_failed_job_sweep_scheduler()
        except Exception:
            logger.exception("autonomous failed-job sweep scheduler failed to stop")

        try:
            from services.email_cleanup_scheduler import stop_email_cleanup_scheduler
            await stop_email_cleanup_scheduler()
        except Exception:
            logger.exception("personal Gmail cleanup scheduler failed to stop")

        try:
            from api.routers.knowledge import stop_knowledge_review_sweep_scheduler
            await stop_knowledge_review_sweep_scheduler()
        except Exception:
            logger.exception("knowledge review sweep scheduler failed to stop")

        logger.info(
            "app.shutdown.start",
            extra={"event": "app.shutdown.start", "boot_id": app.state.boot_id},
        )
        shutdown_start = time.monotonic()

        await _stop_dream_system(app)
        await _stop_ooda_consumers(app)

        try:
            from services.director_workload_identity_client import (
                stop_director_workload_session_managers,
            )
            await asyncio.to_thread(
                stop_director_workload_session_managers, timeout=5.0
            )
        except Exception:
            logger.exception("Director workload session managers failed to stop")

        if cleanup_task and not cleanup_task.done():
            cleanup_task.cancel()
            try:
                await cleanup_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("Draft cleanup shutdown error: %s", str(exc)[:200])

        # Release the optional OpenHands Cloud provider client. Disabled
        # composition holds no client, so this is a no-op in the default
        # deployment; it runs off-loop and never blocks shutdown.
        try:
            console_provider = getattr(
                app.state, "kdo_engineering_console_provider", None
            )
            close_console = getattr(console_provider, "close", None)
            if callable(close_console):
                await asyncio.to_thread(close_console)
        except Exception:
            logger.exception("KDO engineering console provider failed to close")

        try:
            summary = await graceful_shutdown(container)
        except Exception:
            summary = {}
            logger.exception("graceful_shutdown raised")

        # Close the single process-lifetime verifier resource (the DPoP replay
        # client) exactly once. Per-request verifier connections are already
        # closed by their adapters. The canonical LLMGateway is owned by the
        # application and is not closed here.
        try:
            close_in_process_verification(app)
        except Exception:
            logger.exception("In-process verification shutdown failed")

        app.state.boot_completed = False

        summary_dict = summary if isinstance(summary, dict) else {}
        logger.info(
            "app.shutdown.complete",
            extra={
                "event": "app.shutdown.complete",
                "boot_id": app.state.boot_id,
                "duration_s": round(time.monotonic() - shutdown_start, 3),
                "hooks_total": summary_dict.get("total", 0),
                "hooks_executed": summary_dict.get("executed", 0),
                "hooks_failed": summary_dict.get("failed", 0),
                "hooks_timed_out": summary_dict.get("timed_out", 0),
                "budget_exhausted": summary_dict.get("budget_exhausted", False),
            },
        )

        # Last step: bounded flush of buffered spans/events. Run off-loop so a
        # slow collector cannot delay the event loop during shutdown, and give
        # it a hard ceiling so a hung exporter cannot block process exit.
        try:
            await asyncio.wait_for(
                asyncio.to_thread(shutdown_telemetry), timeout=10.0
            )
        except Exception:
            logger.debug("Telemetry shutdown did not complete", exc_info=True)


# ═══════════════════════════════════════════════════════════════════════════
# APPLICATION FACTORY
# ═══════════════════════════════════════════════════════════════════════════


def create_app() -> FastAPI:
    app = FastAPI(
        title="Kanyoza Systems AI Platform",
        description="Multi-tenant social media AI platform with industry plugins",
        version=PLATFORM_VERSION,
        lifespan=lifespan,
        docs_url="/docs" if settings.is_development else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.is_development else None,
    )

    # Compression sits directly above the router: installed first, so every
    # middleware added below is outside it and its response body still carries
    # the length Starlette needs to skip small payloads.
    _configure_response_compression(app)

    app.state.boot_completed = False
    app.state.container = None
    app.state.boot_warnings = []
    app.state.director_routes_mounted = False
    app.state.director_http_client = None
    app.state.boot_id = None
    app.state.service_mode = None
    app.state.python_version = None
    # The in-process verifier installs its own readiness probe before the app
    # starts serving. Until then the safe default reports "not_configured".
    app.state.verification_readiness_probe = None
    app.state.verification_components = None
    app.state.verification_integration = None

    # Phase 16.9: configure the engineering console only when its dedicated
    # PostgreSQL DSN is explicitly supplied. No SQLite/demo fallback is allowed.
    app.state.kdo_engineering_console_provider = None
    try:
        from services.kdo_engineering_console_provider import (
            create_console_provider_from_environment,
        )

        app.state.kdo_engineering_console_provider = create_console_provider_from_environment()
        if app.state.kdo_engineering_console_provider is not None:
            logger.info(
                "KDO engineering console PostgreSQL provider configured "
                "(connectivity is checked per request)."
            )
        else:
            logger.info(
                "KDO engineering console provider not configured; "
                "console APIs will fail closed with 503."
            )
    except Exception as exc:
        # Do not prevent the entire platform from booting because an optional
        # vertical's provider configuration is invalid; never silently fall back.
        logger.error("KDO engineering console provider configuration failed: %s", str(exc)[:240])

    # KDO System Testing Engine: independent local runtime. Read-only
    # diagnostics are available immediately; staging mutation remains
    # fail-closed unless the deployment is non-production and the explicit
    # mutation flag is set. No worker process is started here.
    app.state.kdo_system_testing_engine = None
    try:
        from services.kdo_system_testing_engine import create_engine_from_environment

        app.state.kdo_system_testing_engine = create_engine_from_environment()
        if app.state.kdo_system_testing_engine is not None:
            logger.info(
                "KDO System Testing Engine configured (read-only diagnostics available)."
            )
        else:
            logger.info(
                "KDO System Testing Engine disabled; testing routes fail closed with 503."
            )
    except Exception as exc:
        logger.error("KDO System Testing Engine configuration failed: %s", str(exc)[:240])

    _configure_middleware(app)
    _configure_cors(app)

    # Startup gate must sit outside the middleware above so it sees requests
    # first. The counter is added last, making it outermost of all (Starlette
    # semantics: last added = outermost).
    app.add_middleware(StartupGateMiddleware)
    app.add_middleware(ApiCallCounterMiddleware)

    _register_health_endpoints(app)
    _mount_routes(app)
    _mount_event_api(app)
    _mount_director_proxy(app)
    # The verifier is composed during lifespan startup, after the canonical AI
    # gateway/orchestrator is booted, so it reuses that single provider stack.
    # app.state.verification_integration stays "not installed" until then.

    # Vendor-backed Daytona acceptance is opt-in and one-shot. It is only
    # exposed when a short-lived operator token is deliberately configured.
    if os.getenv("KDO_ENGINEERING_DAYTONA_ACCEPTANCE_TOKEN", "").strip():
        try:
            from services.kdo_engineering_daytona_acceptance import (
                register_daytona_acceptance_route,
            )
            register_daytona_acceptance_route(app)
            logger.info("One-shot Daytona acceptance diagnostic route mounted.")
        except Exception as exc:
            logger.error(
                "Daytona acceptance diagnostic route failed to mount: %s",
                type(exc).__name__,
            )

    @app.get("/")
    @app.head("/")
    async def root():
        return {
            "status": "ok",
            "version": PLATFORM_VERSION,
            "platform": "Kanyoza AI",
            "docs": "/docs" if settings.is_development else None,
            "events_api": "/api/v1/events",
            "director": "/director",
        }

    return app


# ═══════════════════════════════════════════════════════════════════════════
# APPLICATION ASSEMBLY
# ═══════════════════════════════════════════════════════════════════════════

fastapi_app = create_app()
app = create_socket_app(fastapi_app)


# ═══════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=settings.port,
        reload=settings.is_development,
        log_level=settings.log_level.lower(),
    )
