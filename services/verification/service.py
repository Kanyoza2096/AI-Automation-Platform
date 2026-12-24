"""FastAPI composition for the KDO verification engine.

Two deployments are supported from the same composition path:

* the standalone verifier workload (``python -m services.verification``), and
* the in-process verifier mounted on the main KDO application by
  :mod:`services.verification.integration`.

Either way, all evidence, reviewer, canonical task, identity and persistence
adapters must be supplied explicitly; there is no permissive in-memory or
environment-based fallback.
"""
from __future__ import annotations

import inspect
from typing import Any, Mapping

from fastapi import FastAPI
from starlette.responses import JSONResponse

from services.director.evidence_verification import VerificationAuthority
from .api import create_verification_router
from .engine import NativeKdoVerificationEngine
from .key_provider import (
    EnvironmentVerificationSigningKeyProvider,
    VerificationSigningKey,
)
from .readiness_diagnostics import classify_probe_failure, log_probe_failure


def configure_verification_app(
    app: FastAPI,
    *,
    signing_key: VerificationSigningKey | None = None,
    evidence_source: Any,
    reviewer: Any,
    record_store: Any,
    workload_authenticator: Any,
    canonical_task_source: Any,
    expected_director_service_id: str,
    readiness_probes: Mapping[str, Any] | None = None,
    include_health_routes: bool = True,
) -> FastAPI:
    """Register the verifier API onto an existing FastAPI application.

    This is the single composition path shared by the standalone verifier
    process and the main KDO application. The caller owns the application
    object, so no second ASGI server, subprocess or lifespan is started.

    ``include_health_routes`` defaults to True for the standalone workload. The
    main KDO application passes False because it already serves ``/health/*``;
    its readiness projection reads the same probes through an in-process
    probe object instead of a loopback HTTP call.

    ``readiness_probes`` is opt-in. Each value is a zero-argument callable (sync
    or async) that must complete without raising. Probes must be non-mutating;
    the runtime supplies connectivity checks only. When omitted, no readiness
    route exists, so a process without real adapter connectivity never reports
    itself ready.
    """
    key = signing_key or EnvironmentVerificationSigningKeyProvider.from_environment()
    expected_caller = str(expected_director_service_id or "").strip()
    if not expected_caller:
        raise ValueError("verification_expected_director_service_id_required")
    for dependency, name in (
        (evidence_source, "evidence_source"),
        (reviewer, "reviewer"),
        (record_store, "record_store"),
        (workload_authenticator, "workload_authenticator"),
        (canonical_task_source, "canonical_task_source"),
    ):
        if dependency is None:
            raise ValueError(f"verification_{name}_required")
    if getattr(app.state, "kdo_verification_engine", None) is not None:
        raise ValueError("verification_engine_already_configured")

    authority = VerificationAuthority(
        trusted_verifiers={key.verifier_id: key.private_key.public_key()}
    )
    engine = NativeKdoVerificationEngine(
        verifier_id=key.verifier_id,
        private_signing_key=key.private_key,
        evidence_source=evidence_source,
        reviewer=reviewer,
        record_store=record_store,
    )

    app.state.kdo_verification_signing_key_id = key.key_id
    app.state.kdo_verification_authenticator = workload_authenticator
    app.state.kdo_verification_task_source = canonical_task_source
    app.state.kdo_verification_engine = engine
    app.state.kdo_verification_record_store = record_store
    app.state.kdo_verification_authority = authority
    app.state.kdo_verification_director_service_id = expected_caller
    app.include_router(create_verification_router())

    if include_health_routes:

        @app.get("/health/live", include_in_schema=False)
        async def liveness() -> dict[str, str]:
            return {"status": "alive", "service": "kdo-verification-engine"}

        if readiness_probes:
            probes = dict(readiness_probes)

            @app.get("/health/ready", include_in_schema=False)
            async def readiness() -> JSONResponse:
                checks: dict[str, str] = {}
                check_reasons: dict[str, dict[str, str]] = {}
                for name, probe in probes.items():
                    try:
                        result = probe()
                        if inspect.isawaitable(result):
                            await result
                        checks[name] = "ok"
                    except Exception as exc:
                        failure = classify_probe_failure(exc)
                        log_probe_failure(name, failure)
                        checks[name] = "unavailable"
                        check_reasons[name] = failure.public_dict()
                ready = all(value == "ok" for value in checks.values())
                payload: dict[str, Any] = {
                    "status": "ready" if ready else "not_ready",
                    "checks": checks,
                }
                if check_reasons:
                    payload["check_reasons"] = check_reasons
                return JSONResponse(
                    payload,
                    status_code=200 if ready else 503,
                )

    return app


def create_verification_app(
    *,
    signing_key: VerificationSigningKey | None = None,
    evidence_source: Any,
    reviewer: Any,
    record_store: Any,
    workload_authenticator: Any,
    canonical_task_source: Any,
    expected_director_service_id: str,
    readiness_probes: Mapping[str, Any] | None = None,
) -> FastAPI:
    """Compose the verifier API into its own standalone application."""
    app = FastAPI(
        title="KDO Native Verification Engine", docs_url=None, redoc_url=None
    )
    return configure_verification_app(
        app,
        signing_key=signing_key,
        evidence_source=evidence_source,
        reviewer=reviewer,
        record_store=record_store,
        workload_authenticator=workload_authenticator,
        canonical_task_source=canonical_task_source,
        expected_director_service_id=expected_director_service_id,
        readiness_probes=readiness_probes,
    )


__all__ = ["configure_verification_app", "create_verification_app"]
