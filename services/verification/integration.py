"""Compose the KDO verification engine into the main application process.

The verifier used to run as a second Python/Uvicorn process inside the main
KDO Render service, fronted by a loopback proxy. This module mounts the same
narrow verifier router on the main FastAPI application instead. Requests keep
their original ``/internal/verification/...`` paths and still pass through the
verifier's own DPoP workload authentication, workspace scoping, signature
checks and fail-closed engine. No second server, thread, subprocess or
interpreter is created.

Configuration is still explicit and fail-closed:

* if ``KDO_VERIFICATION_*`` configuration is absent, the routes exist but
  answer ``503`` and readiness reports ``not_configured``;
* if configuration is present but invalid, the same fail-closed response is
  used and only variable *names* are recorded, never values;
* when valid, the verifier adapters are built once and registered on the
  caller's application. Installing twice is rejected.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Mapping

import httpx
from fastapi import FastAPI
from starlette.responses import JSONResponse

if TYPE_CHECKING:
    from .runtime import (
        VerificationRuntimeComponents,
        VerificationRuntimeConfig,
        VerificationRuntimeConfigurationError,
    )

logger = logging.getLogger(__name__)

VERIFICATION_ROUTE_PREFIX = "/internal/verification"
_ENV_PREFIX = "KDO_VERIFICATION_"

READY = "ready"
NOT_CONFIGURED = "in_process_verification_not_configured"
CONFIGURATION_INVALID = "in_process_verification_configuration_invalid"


@dataclass(frozen=True)
class VerificationIntegrationStatus:
    """Diagnostic record of how the verifier was (or was not) installed."""

    configured: bool
    reason: str
    signing_key_id: str | None = None
    route_prefix: str = VERIFICATION_ROUTE_PREFIX


def _sanitized_config_reason(exc: VerificationRuntimeConfigurationError) -> str:
    parts = []
    if exc.missing:
        parts.append("missing=" + ",".join(sorted(exc.missing)))
    if exc.invalid:
        parts.append("invalid=" + ",".join(sorted(exc.invalid)))
    return CONFIGURATION_INVALID + (":" + ";".join(parts) if parts else "")


def load_verification_config(
    environ: Mapping[str, str] | None = None,
) -> tuple[VerificationRuntimeConfig | None, str]:
    """Resolve verifier configuration from the environment.

    Returns ``(config, READY)`` only when every required variable is present and
    valid. Otherwise it returns ``(None, reason)`` so callers fail closed. The
    reason lists variable names, never their values.
    """
    from .runtime import (
        REQUIRED_ENVIRONMENT,
        VerificationRuntimeConfig,
        VerificationRuntimeConfigurationError,
    )

    source = os.environ if environ is None else environ
    present = [name for name in REQUIRED_ENVIRONMENT if str(source.get(name) or "").strip()]
    if not present:
        return None, NOT_CONFIGURED
    try:
        return VerificationRuntimeConfig.from_environment(source), READY
    except VerificationRuntimeConfigurationError as exc:
        reason = _sanitized_config_reason(exc)
        logger.error("In-process verification configuration rejected: %s", reason)
        return None, reason


def register_unavailable_verification_route(app: FastAPI, *, reason: str) -> None:
    """Serve the verifier paths with an explicit fail-closed 503.

    This is registered only when the verifier is not configured or composition
    failed. It never forwards to a loopback process and never fabricates a
    verification record.
    """
    if getattr(app.state, "kdo_verification_unavailable_route", False):
        return
    app.state.kdo_verification_unavailable_route = True

    @app.api_route(
        VERIFICATION_ROUTE_PREFIX + "/{path:path}",
        methods=["GET", "POST"],
        include_in_schema=False,
    )
    async def _verification_unavailable(path: str) -> JSONResponse:
        return JSONResponse(
            {"detail": "Independent verification is unavailable"},
            status_code=503,
            headers={"Retry-After": "5"},
        )


def install_verification_components(
    app: FastAPI,
    components: VerificationRuntimeComponents,
    *,
    readiness_cache_seconds: float = 10.0,
) -> VerificationIntegrationStatus:
    """Register pre-built verifier adapters on ``app``.

    The caller owns the application lifecycle: no lifespan handlers, background
    tasks or servers are added. The verifier's per-request connections remain
    owned by the adapters.
    """
    from .service import configure_verification_app
    from .supervisor_health import InProcessVerificationReadinessProbe

    configure_verification_app(
        app,
        include_health_routes=False,
        **components.register_kwargs(),
    )
    app.state.verification_readiness_probe = InProcessVerificationReadinessProbe(
        components.readiness_probes, cache_seconds=readiness_cache_seconds
    )
    app.state.verification_components = components
    status = VerificationIntegrationStatus(
        configured=True,
        reason=READY,
        signing_key_id=components.signing_key.key_id,
    )
    app.state.verification_integration = status
    return status


def install_in_process_verification(
    app: FastAPI,
    *,
    config: VerificationRuntimeConfig | None = None,
    environ: Mapping[str, str] | None = None,
    gateway: Any = None,
    readiness_cache_seconds: float = 10.0,
) -> VerificationIntegrationStatus:
    """Install the verifier on the main app from environment or explicit config.

    Safe to call once during application startup. A second call is rejected so
    a process cannot double-register routes or double-initialize adapters.
    """
    from .runtime import build_verification_components
    from .supervisor_health import UnconfiguredVerificationProbe

    if getattr(app.state, "kdo_verification_engine", None) is not None:
        raise ValueError("verification_engine_already_configured")

    if config is not None:
        settings, reason = config, READY
    else:
        settings, reason = load_verification_config(environ)

    if settings is None:
        register_unavailable_verification_route(app, reason=reason)
        app.state.verification_readiness_probe = UnconfiguredVerificationProbe(reason=reason)
        status = VerificationIntegrationStatus(configured=False, reason=reason)
        app.state.verification_integration = status
        logger.warning("In-process verification disabled: %s", reason)
        return status

    try:
        components = build_verification_components(settings, gateway=gateway)
    except Exception as exc:
        # Building adapters is fail-closed. Surface only the exception type; it
        # may carry configuration context, never the secret values themselves.
        reason = "in_process_verification_composition_failed:" + type(exc).__name__
        logger.error("In-process verification composition failed: %s", type(exc).__name__)
        register_unavailable_verification_route(app, reason=reason)
        app.state.verification_readiness_probe = UnconfiguredVerificationProbe(reason=reason)
        status = VerificationIntegrationStatus(configured=False, reason=reason)
        app.state.verification_integration = status
        return status

    try:
        return install_verification_components(
            app, components, readiness_cache_seconds=readiness_cache_seconds
        )
    except Exception:
        components.close()
        raise


def close_in_process_verification(app: FastAPI) -> bool:
    """Close verifier resources attached to ``app`` exactly once.

    Returns ``True`` only for the call that actually released components, so
    repeated shutdown paths cannot double-close the DPoP replay client.
    """
    components = getattr(app.state, "verification_components", None)
    if components is None:
        return False
    try:
        components.close()
    finally:
        app.state.verification_components = None
    return True


def in_process_verification_client(
    app: FastAPI,
    *,
    base_url: str,
    timeout: float = 30.0,
) -> httpx.AsyncClient:
    """HTTP client bound to the in-process verifier routes.

    Internal KDO components may use this to avoid a network round-trip, but the
    request still traverses the full FastAPI stack: path, method, workload
    token, DPoP proof, live grant, workspace scope and signature checks. It is a
    transport optimisation, not an authority shortcut.
    """
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=base_url.rstrip("/"),
        timeout=timeout,
    )


__all__ = [
    "CONFIGURATION_INVALID",
    "NOT_CONFIGURED",
    "READY",
    "VERIFICATION_ROUTE_PREFIX",
    "VerificationIntegrationStatus",
    "close_in_process_verification",
    "in_process_verification_client",
    "install_in_process_verification",
    "install_verification_components",
    "load_verification_config",
    "register_unavailable_verification_route",
]
