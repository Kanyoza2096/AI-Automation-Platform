"""Isolated Director workload-token issuer service.

Deploy this module only as a private service. The general Director API calls
its internal token endpoint; this process alone loads the Ed25519 signing key.
No key-generation, public enrollment or resource-execution endpoint is exposed.
"""
from __future__ import annotations

import base64
import hmac
import json
import os
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from core.director_workload_identity import (
    RedisDPoPReplayStore,
    WorkloadIdentityError,
    WorkloadKeyUnavailable,
    WorkloadKeyPossessionVerifier,
    WorkloadReplayStoreUnavailable,
    WorkloadTokenIssuer,
    public_jwk_thumbprint,
)
from core.director_workload_grant_resolver import PostgresDirectorWorkloadGrantResolver
from services.v71_19_agent_registry_postgres_repository import (
    PostgresAgentRegistryRepository,
    RegistryPersistenceUnavailable,
)


class Ed25519PublicJWK(BaseModel):
    kty: str = Field(..., pattern="^OKP$")
    crv: str = Field(..., pattern="^Ed25519$")
    x: str = Field(..., min_length=43, max_length=43, pattern="^[A-Za-z0-9_-]{43}$")

    class Config:
        extra = "forbid"


class InternalWorkloadTokenBody(BaseModel):
    workspace_id: str = Field(..., min_length=1, max_length=128)
    agent_id: str = Field(..., min_length=1, max_length=128)
    public_jwk: Ed25519PublicJWK
    requested_scopes: list[str] = Field(..., min_length=1, max_length=3)
    possession_proof: str = Field(..., min_length=1, max_length=16384)


class _IsolatedWorkloadSigningKeyProvider:
    """Private key loader used only inside this isolated issuer process."""

    def __init__(self, active_kid: str):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
            Ed25519PublicKey,
        )

        encoded = os.getenv("KDO_DIRECTOR_WORKLOAD_SIGNING_KEY_B64", "").strip()
        if not encoded:
            raise WorkloadKeyUnavailable("isolated issuer signing key is not configured")
        try:
            raw = base64.urlsafe_b64decode(encoded + "=" * ((4 - len(encoded) % 4) % 4))
            if len(raw) != 32:
                raise ValueError("Ed25519 seed must contain 32 bytes")
            self._private = Ed25519PrivateKey.from_private_bytes(raw)
        except Exception as exc:
            raise WorkloadKeyUnavailable("isolated issuer signing key is invalid") from exc
        self.active_kid = active_kid

        raw_keys = os.getenv("KDO_DIRECTOR_WORKLOAD_VERIFY_KEYS_JSON", "").strip()
        if not raw_keys:
            raise WorkloadKeyUnavailable("public verification key map is required")
        try:
            configured = json.loads(raw_keys)
            if not isinstance(configured, dict) or not configured:
                raise ValueError("verification key map must be a non-empty object")
            self._verification: dict[str, Any] = {}
            for kid, value in configured.items():
                if not isinstance(kid, str) or not isinstance(value, str):
                    raise ValueError("invalid verification key entry")
                public_raw = base64.urlsafe_b64decode(value + "=" * ((4 - len(value) % 4) % 4))
                if len(public_raw) != 32:
                    raise ValueError("Ed25519 public key must contain 32 bytes")
                self._verification[kid] = Ed25519PublicKey.from_public_bytes(public_raw)
            active_public = self._verification.get(active_kid)
            derived = self._private.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
            configured_public = (
                active_public.public_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PublicFormat.Raw,
                ) if active_public is not None else None
            )
            if configured_public != derived:
                raise ValueError("active signing key does not match public verification key map")
        except Exception as exc:
            raise WorkloadKeyUnavailable("isolated issuer verification key map is invalid") from exc

    def signing_key(self, kid: str):
        if kid != self.active_kid:
            raise WorkloadKeyUnavailable("requested signing key is not active")
        return self._private

    def verification_key(self, kid: str):
        key = self._verification.get(kid)
        if key is None:
            raise WorkloadKeyUnavailable("workload verification key id is unknown")
        return key


def _configured_redis_client():
    try:
        from config.settings import settings
        from core.redis_client import RedisConfig, UpstashRedisClient

        url = str(getattr(settings, "upstash_redis_rest_url", "") or "").strip()
        token = str(getattr(settings, "upstash_redis_rest_token", "") or "").strip()
        if not url:
            return None
        return UpstashRedisClient(RedisConfig(url=url, token=token, enabled=True))
    except Exception:
        return None


def create_workload_issuer_app(redis_client=None) -> FastAPI:
    app = FastAPI(
        title="KDO Isolated Director Workload Issuer",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.kdo_workload_issuer_redis = redis_client

    def runtime() -> dict[str, Any]:
        existing = getattr(app.state, "kdo_workload_issuer_runtime", None)
        if existing is not None:
            return existing
        try:
            redis = app.state.kdo_workload_issuer_redis
            if redis is None:
                redis = _configured_redis_client()
                app.state.kdo_workload_issuer_redis = redis
            if redis is None or not bool(getattr(redis, "is_available", False)):
                raise WorkloadReplayStoreUnavailable("shared atomic Redis replay store is unavailable")
            issuer = os.getenv("KDO_DIRECTOR_WORKLOAD_ISSUER", "").strip()
            audience = os.getenv("KDO_DIRECTOR_WORKLOAD_AUDIENCE", "").strip()
            kid = os.getenv("KDO_DIRECTOR_WORKLOAD_ACTIVE_KID", "").strip()
            token_url = os.getenv("KDO_DIRECTOR_WORKLOAD_TOKEN_ENDPOINT_URL", "").strip()
            environment = os.getenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "").strip()
            if not all((issuer, audience, kid, token_url, environment)):
                raise WorkloadKeyUnavailable("isolated issuer configuration is incomplete")
            repository = PostgresAgentRegistryRepository()
            resolver = PostgresDirectorWorkloadGrantResolver(repository)
            replay_store = RedisDPoPReplayStore(redis)
            key_provider = _IsolatedWorkloadSigningKeyProvider(kid)
            possession = WorkloadKeyPossessionVerifier(replay_store)
            token_issuer = WorkloadTokenIssuer(
                issuer=issuer,
                audience=audience,
                key_id=kid,
                key_provider=key_provider,
                grant_resolver=resolver,
                possession_verifier=possession,
                token_endpoint_uri=token_url,
            )
            value = {
                "repository": repository,
                "resolver": resolver,
                "issuer": token_issuer,
                "environment": environment,
            }
            app.state.kdo_workload_issuer_runtime = value
            return value
        except Exception as exc:
            raise HTTPException(503, "Isolated workload issuer is not configured or available") from exc

    @app.post("/internal/workload/token")
    async def issue_internal_workload_token(body: InternalWorkloadTokenBody, request: Request):
        expected = os.getenv("KDO_DIRECTOR_WORKLOAD_ISSUER_SERVICE_TOKEN", "").strip()
        if not expected:
            raise HTTPException(503, "Internal issuer authentication is not configured")
        scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not supplied or not hmac.compare_digest(supplied, expected):
            raise HTTPException(401, "Internal issuer authentication required")
        state = runtime()
        try:
            jwk = body.public_jwk.model_dump()
            thumbprint = public_jwk_thumbprint(jwk)
            grant = state["resolver"].resolve_active_grant(
                workspace_id=body.workspace_id,
                agent_id=body.agent_id,
                key_thumbprint=thumbprint,
            )
            if grant is None or grant.environment != state["environment"]:
                raise HTTPException(403, "No active workload grant for this issuer environment")
            token = state["issuer"].issue(
                workspace_id=body.workspace_id,
                agent_id=body.agent_id,
                public_jwk=jwk,
                requested_scopes=body.requested_scopes,
                possession_proof=body.possession_proof,
            )
        except HTTPException:
            raise
        except (WorkloadIdentityError, ValueError) as exc:
            raise HTTPException(401, "Workload credential or possession proof was rejected") from exc
        except (WorkloadKeyUnavailable, WorkloadReplayStoreUnavailable, RegistryPersistenceUnavailable) as exc:
            raise HTTPException(503, "Isolated workload issuer dependency is unavailable") from exc
        except Exception as exc:
            raise HTTPException(503, "Isolated workload token issuance failed closed") from exc
        return {"access_token": token, "token_type": "DPoP"}

    return app


app = create_workload_issuer_app()
