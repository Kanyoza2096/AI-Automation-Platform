"""Standalone FastAPI application factory for the isolated verifier workload.

Run this app in a separately identified KDO workload. It is deliberately not
imported or mounted by the Director's main application. All evidence, reviewer,
canonical task, identity and persistence adapters must be supplied explicitly;
there is no permissive in-memory or environment-based fallback.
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
    verified_outcome_writer: Any = None,
    attribution_resolver: Any = None,
) -> FastAPI:
    """Compose the verifier API from isolated, explicitly supplied dependencies.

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

    authority = VerificationAuthority(
        trusted_verifiers={key.verifier_id: key.private_key.public_key()}
    )
    engine = NativeKdoVerificationEngine(
        verifier_id=key.verifier_id,
        private_signing_key=key.private_key,
        evidence_source=evidence_source,
        reviewer=reviewer,
        record_store=record_store,
        verified_outcome_writer=verified_outcome_writer,
        attribution_resolver=attribution_resolver,
    )
    app = FastAPI(title="KDO Native Verification Engine", docs_url=None, redoc_url=None)
    app.state.kdo_verification_signing_key_id = key.key_id
    app.state.kdo_verification_authenticator = workload_authenticator
    app.state.kdo_verification_task_source = canonical_task_source
    app.state.kdo_verification_engine = engine
    app.state.kdo_verification_record_store = record_store
    app.state.kdo_verification_authority = authority
    app.state.kdo_verification_director_service_id = expected_caller
    app.include_router(create_verification_router())

    @app.get("/health/live", include_in_schema=False)
    async def liveness() -> dict[str, str]:
        return {"status": "alive", "service": "kdo-verification-engine"}

    if readiness_probes:
        probes = dict(readiness_probes)

        @app.get("/health/ready", include_in_schema=False)
        async def readiness() -> JSONResponse:
            checks: dict[str, str] = {}
            for name, probe in probes.items():
                try:
                    result = probe()
                    if inspect.isawaitable(result):
                        await result
                    checks[name] = "ok"
                except Exception:
                    checks[name] = "unavailable"
            ready = all(value == "ok" for value in checks.values())
            return JSONResponse(
                {"status": "ready" if ready else "not_ready", "checks": checks},
                status_code=200 if ready else 503,
            )

    return app


__all__ = ["create_verification_app"]
