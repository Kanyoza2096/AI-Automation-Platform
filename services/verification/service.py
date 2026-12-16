"""Standalone FastAPI application factory for the isolated verifier workload.

Run this app in a separately identified KDO workload. It is deliberately not
imported or mounted by the Director's main application. All evidence, reviewer,
canonical task, identity and persistence adapters must be supplied explicitly;
there is no permissive in-memory or environment-based fallback.
"""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI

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
) -> FastAPI:
    """Compose the verifier API from isolated, explicitly supplied dependencies."""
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

    @app.get("/health/ready", include_in_schema=False)
    async def readiness() -> dict[str, str]:
        # This confirms composition only; adapters own their own live readiness.
        return {
            "status": "ready",
            "service": "kdo-verification-engine",
            "verifier_id": key.verifier_id,
            "signing_key_id": key.key_id,
        }

    return app


__all__ = ["create_verification_app"]
