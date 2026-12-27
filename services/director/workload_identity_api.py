"""Director workload-token HTTP boundary.

The workload API is opt-in: every required secret/provider must be explicitly
configured. Signing is performed in-process through a restricted Vault-backed
key provider; there is no environment-key or remote-issuer fallback. Only a
tiny route allowlist accepts workload principals; all other Director routes
remain unavailable to autonomous workloads.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Mapping
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from cryptography.hazmat.primitives import serialization
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse

from core.security.deps import require_auth_context

from core.director_workload_identity import (
    DPoPVerifier,
    RedisDPoPReplayStore,
    WorkloadKeyPossessionVerifier,
    WorkloadTokenIssuer,
    WorkloadTokenVerifier,
    WorkloadIdentityError,
    WorkloadKeyUnavailable,
    WorkloadReplayStoreUnavailable,
    issue_dpop_nonce,
    public_jwk_thumbprint,
)
from core.director_workload_grant_resolver import PostgresDirectorWorkloadGrantResolver
from services.director_workload_runtime import (
    DIRECTOR_SIGNING_KEY_ID,
    VaultDirectorWorkloadKeyProvider,
)
from services.v71_19_agent_registry_postgres_repository import (
    PostgresAgentRegistryRepository,
    RegistryPersistenceUnavailable,
    RegistryRecordConflict,
)


logger = logging.getLogger("kanyoza.director.workload_identity_api")

# Upper bound for one operator probe request. The probe client applies its own
# per-socket timeout; this only bounds how long the HTTP request may wait.
DIRECTOR_WORKLOAD_PROBE_REQUEST_TIMEOUT_SECONDS = 25.0

# Runtime-key enrollment proves the backend-held key and its workspace binding.
# It must not mint a token carrying unrelated publishing or verifier grants.
DIRECTOR_RUNTIME_ENROLLMENT_SCOPES = frozenset({
    "director:read",
    "director:dispatch",
    "director:swarm",
})


def _runtime_enrollment_scopes(granted_scopes: Any) -> frozenset[str]:
    """Return only the bounded Director runtime scopes required for enrollment."""
    granted = frozenset(str(scope) for scope in granted_scopes)
    requested = granted.intersection(DIRECTOR_RUNTIME_ENROLLMENT_SCOPES)
    required = {"director:read", "director:dispatch"}
    if not required.issubset(requested):
        raise HTTPException(
            403,
            "Runtime Director key lacks the required read/dispatch workload scopes",
        )
    return frozenset(requested)


def _safe_workload_rejection_code(exc: WorkloadIdentityError) -> str:
    """Return only a bounded machine-readable rejection code for server logs."""
    candidate = str(exc).strip()
    return candidate if re.fullmatch(r"[a-z0-9_]{1,96}", candidate) else "unclassified_workload_identity_error"


def _as_utc_datetime(value: Any) -> datetime | None:
    """Normalize psycopg/PostgREST timestamp values to an aware UTC datetime."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _json_object(value: Any) -> dict[str, Any] | None:
    """Return a JSON object whether the driver returned a dict or a string."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    return dict(value) if isinstance(value, Mapping) else None


class Ed25519PublicJWK(BaseModel):
    kty: str = Field(..., pattern="^OKP$")
    crv: str = Field(..., pattern="^Ed25519$")
    x: str = Field(..., min_length=43, max_length=43, pattern="^[A-Za-z0-9_-]{43}$")

    class Config:
        extra = "forbid"


class WorkloadNonceBody(BaseModel):
    workspace_id: str = Field(..., min_length=1, max_length=128)
    agent_id: str = Field(..., min_length=1, max_length=128)
    public_jwk: Ed25519PublicJWK


class WorkloadTokenBody(WorkloadNonceBody):
    requested_scopes: list[str] = Field(..., min_length=1, max_length=4)
    possession_proof: str = Field(..., min_length=1, max_length=16384)


class DirectorIdentityProvisionBody(BaseModel):
    reason: str = Field(..., min_length=8, max_length=500)

    class Config:
        extra = "forbid"


class DirectorSwarmAuthorityUpgradeBody(BaseModel):
    reason: str = Field(..., min_length=8, max_length=500)

    class Config:
        extra = "forbid"


class EngineeringWorkerIdentityProvisionBody(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=96, pattern="^kdo-engineering-worker-[a-z0-9-]{1,64}$")
    reason: str = Field(..., min_length=8, max_length=500)

    class Config:
        extra = "forbid"


class EngineeringWorkerActivationBody(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=96, pattern="^kdo-engineering-worker-[a-z0-9-]{1,64}$")
    public_jwk: Ed25519PublicJWK
    environment: str | None = Field(default=None, min_length=1, max_length=32)
    key_ttl_seconds: int = Field(default=2592000, ge=300, le=7776000)
    session_ttl_seconds: int = Field(default=28800, ge=60, le=43200)
    reason: str = Field(..., min_length=8, max_length=500)

    class Config:
        extra = "forbid"


class EngineeringWorkloadAuthorizationBody(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=96, pattern="^kdo-engineering-worker-[a-z0-9-]{1,64}$")
    action: str = Field(..., pattern="^execute_build$")
    tenant_id: str = Field(..., min_length=1, max_length=128)
    workspace_id: str = Field(..., min_length=1, max_length=128)

    class Config:
        extra = "forbid"


class RuntimeDirectorKeyEnrollmentBody(BaseModel):
    reason: str = Field(..., min_length=8, max_length=500)

    class Config:
        extra = "forbid"


class WorkloadKeyEnrollmentBody(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=128)
    public_jwk: Ed25519PublicJWK
    environment: str | None = Field(default=None, min_length=1, max_length=32)
    key_ttl_seconds: int | None = Field(default=None, ge=300, le=7776000)
    session_ttl_seconds: int = Field(default=28800, ge=60, le=43200)
    reason: str = Field(..., min_length=8, max_length=500)


class WorkloadSessionRenewalBody(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=128)
    public_jwk: Ed25519PublicJWK
    session_ttl_seconds: int = Field(default=28800, ge=60, le=43200)
    reason: str = Field(..., min_length=8, max_length=500)

    class Config:
        extra = "forbid"


class EngineeringWorkerSessionRenewalChallengeBody(BaseModel):
    workspace_id: str = Field(..., min_length=1, max_length=128)
    agent_id: str = Field(..., min_length=1, max_length=128)
    worker_id: str = Field(..., min_length=1, max_length=96, pattern="^kdo-engineering-worker-[a-z0-9-]{1,64}$")
    public_jwk: Ed25519PublicJWK

    class Config:
        extra = "forbid"


class EngineeringWorkerSessionRenewalBody(EngineeringWorkerSessionRenewalChallengeBody):
    possession_proof: str = Field(..., min_length=1, max_length=16384)
    session_ttl_seconds: int = Field(default=28800, ge=60, le=43200)

    class Config:
        extra = "forbid"


class DirectorSessionRenewalChallengeBody(BaseModel):
    workspace_id: str = Field(..., min_length=1, max_length=128)
    agent_id: str = Field(..., min_length=1, max_length=128)
    public_jwk: Ed25519PublicJWK

    class Config:
        extra = "forbid"


class DirectorSessionRenewalBody(DirectorSessionRenewalChallengeBody):
    possession_proof: str = Field(..., min_length=1, max_length=16384)
    session_ttl_seconds: int = Field(default=28800, ge=60, le=43200)

    class Config:
        extra = "forbid"


class WorkloadRevocationBody(BaseModel):
    reason: str = Field(..., min_length=8, max_length=500)


def _registry_for_request(request: Request) -> PostgresAgentRegistryRepository:
    existing = getattr(request.app.state, "kdo_director_workload_repository", None)
    if existing is not None:
        return existing
    try:
        repository = PostgresAgentRegistryRepository()
        repository.verify("workload-registry-configuration-probe")
    except Exception as exc:
        logger.warning(
            "director_workload_dependency_unavailable dependency=registry error_type=%s",
            type(exc).__name__,
        )
        raise HTTPException(503, "Restricted workload registry is unavailable") from exc
    request.app.state.kdo_director_workload_repository = repository
    return repository


def _external_mount_prefix(request: Request) -> str:
    """Return the trusted external mount prefix used in DPoP htu bindings.

    Prefer the ASGI root_path set by the host/mount. Some gateway/mount
    combinations expose the prefix in the request path instead, so retain the
    same /director fallback already used by the authorization middleware.
    """
    root_path = str(request.scope.get("root_path") or "").rstrip("/")
    if root_path:
        return root_path
    path = str(getattr(getattr(request, "url", None), "path", "") or "")
    if path.startswith("/director/"):
        return "/director"
    return ""


def _runtime_for_request(request: Request) -> dict[str, Any]:
    existing = getattr(request.app.state, "kdo_director_workload_runtime", None)
    if existing is not None:
        return existing
    try:
        repository = _registry_for_request(request)
        redis_client = getattr(request.app.state, "kdo_director_workload_redis", None)
        if redis_client is None or not bool(getattr(redis_client, "is_available", False)):
            logger.warning(
                "director_workload_dependency_unavailable dependency=shared_redis client_present=%s",
                redis_client is not None,
            )
            raise WorkloadReplayStoreUnavailable("shared Redis replay store is unavailable")
        issuer = os.getenv("KDO_DIRECTOR_WORKLOAD_ISSUER", "").strip()
        audience = os.getenv("KDO_DIRECTOR_WORKLOAD_AUDIENCE", "").strip()
        public_origin = os.getenv("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN", "").strip()
        environment = os.getenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "").strip()
        if not all((issuer, audience, public_origin, environment)):
            raise WorkloadKeyUnavailable("in-process workload issuer configuration is incomplete")
        origin = urlsplit(public_origin)
        if origin.scheme != "https" or not origin.hostname or origin.path not in ("", "/") or origin.query or origin.fragment:
            raise WorkloadKeyUnavailable("workload public origin must be an HTTPS origin without a path")

        # Signing and verification share the Vault-backed provider. The only
        # private-key access path is the restricted signer DB login and its
        # fixed-key SECURITY DEFINER function; there is no env-key fallback.
        provider = VaultDirectorWorkloadKeyProvider()
        resolver = PostgresDirectorWorkloadGrantResolver(repository)
        # When the Director FastAPI app is mounted under /director, bind DPoP
        # htu to the externally visible mounted path. Direct app tests retain
        # the unmounted /workload path.
        root_path = _external_mount_prefix(request)
        replay_store = RedisDPoPReplayStore(redis_client)
        token_verifier = WorkloadTokenVerifier(
            issuer=issuer, audience=audience, key_provider=provider
        )
        token_issuer = WorkloadTokenIssuer(
            issuer=issuer,
            audience=audience,
            key_id=DIRECTOR_SIGNING_KEY_ID,
            key_provider=provider,
            grant_resolver=resolver,
            possession_verifier=WorkloadKeyPossessionVerifier(replay_store),
            token_endpoint_uri=public_origin.rstrip("/") + root_path + "/workload/token",
        )
        runtime = {
            "repository": repository,
            "resolver": resolver,
            "replay_store": replay_store,
            "token_verifier": token_verifier,
            "token_issuer": token_issuer,
            "dpop_verifier": DPoPVerifier(replay_store, token_verifier=token_verifier),
            "public_origin": public_origin.rstrip("/"),
            "environment": environment,
        }
        request.app.state.kdo_director_workload_runtime = runtime
        return runtime
    except HTTPException as exc:
        logger.warning(
            "director_workload_runtime_initialization_rejected status=%s",
            exc.status_code,
        )
        raise
    except Exception as exc:
        logger.warning(
            "director_workload_runtime_initialization_failed error_type=%s",
            type(exc).__name__,
        )
        raise HTTPException(503, "Director workload identity is not configured or available") from exc


def _human_workspace_operator(request: Request) -> tuple[str, str]:
    context = getattr(request.state, "request_context", None)
    identity = getattr(request.state, "auth_identity", None)
    metadata = getattr(context, "metadata", None) if context is not None else None
    # Direct backend requests carry the validated SpeciesAuth identity.
    # Requests proxied by KCPG authenticate with the gateway service credential,
    # then replace the machine context with a human RequestContext only after
    # verifying the signed actor envelope in core.security.deps. That trusted
    # context intentionally has no raw auth_identity object.
    directly_verified = bool(getattr(identity, "valid", False))
    gateway_verified = (
        isinstance(metadata, Mapping)
        and metadata.get("authority_source") == "verified_kcpg_hmac"
    )
    if (
        context is None
        or not (directly_verified or gateway_verified)
        or str(getattr(context, "principal_type", "") or "").lower() != "human"
        or str(getattr(context, "auth_method", "") or "").lower() != "supabase_jwt"
        or bool(getattr(context, "species_privileges", False))
    ):
        raise HTTPException(403, "A verified human workspace operator is required")
    workspace = str(getattr(context, "workspace_id", "") or "").strip()
    actor = str(getattr(context, "principal_id", "") or "").strip()
    role = str(getattr(context, "role", "") or "").lower()
    platform_role = str(getattr(context, "platform_role", "") or "").lower()
    platform_role_verified = directly_verified or (
        gateway_verified
        and isinstance(metadata, Mapping)
        and metadata.get("platform_role_source") == "verified_kcpg_hmac"
    )
    has_platform_access = getattr(context, "has_permission", None)
    platform_super_admin = (
        platform_role_verified
        and platform_role == "super_admin"
        and callable(has_platform_access)
        and bool(has_platform_access("platform:control_plane:access"))
    )
    if not workspace or not actor or (
        role not in {"admin", "owner"} and not platform_super_admin
    ):
        raise HTTPException(403, "Workspace owner, admin, or verified platform super-admin authority is required")
    return workspace, actor


def _live_grant(runtime: Mapping[str, Any], workspace: str, agent: str, thumbprint: str):
    try:
        grant = runtime["resolver"].resolve_active_grant(
            workspace_id=workspace, agent_id=agent, key_thumbprint=thumbprint
        )
    except Exception as exc:
        logger.warning(
            "director_workload_grant_resolution_failed error_type=%s",
            type(exc).__name__,
        )
        raise HTTPException(503, "Live workload grant verification is unavailable") from exc
    if grant is None:
        raise HTTPException(403, "No active registered workload grant")
    return grant


def _probe_failure_response(reason: str, status_code: int) -> JSONResponse:
    """Return a bounded probe failure without registry or exception detail."""
    return JSONResponse(
        {
            "status": "unavailable" if status_code == 503 else "failed",
            "probe": "director_workload_session_renewal",
            "reason": reason,
            "renewal_attempted": False,
            "renewal_succeeded": False,
            "authority_added": False,
            "dispatch_triggered": False,
        },
        status_code=status_code,
    )


def _normalize_workload_route_path(path: str, root_path: str) -> str:
    """Normalize mounted and unmounted ASGI paths to the Director-local route."""
    root = str(root_path or "").rstrip("/")
    value = str(path or "")
    if root and value.startswith(root + "/"):
        return value[len(root):]
    # Some ASGI server/mount combinations expose the external prefix in
    # request.url.path without reflecting it in scope.root_path.
    if value.startswith("/director/"):
        return value[len("/director"):]
    return value


def _route_policy(method: str, path: str) -> str | None:
    """Explicit workload route allowlist. Unlisted Director routes are denied."""
    # /status exposes platform-wide diagnostics, counters and learning state.
    # Workspace agents receive only the workspace-filtered mission index.
    if method == "GET" and path == "/missions":
        return "director:read"
    if method == "POST" and path == "/workload/resource-nonce":
        return "director:read"
    if method == "POST" and path == "/workload/engineering/authorize":
        return "engineering:execute_build"
    if method == "POST" and re.fullmatch(
        r"/missions/[^/]{1,128}/orchestration/swarm/assess", path
    ):
        return "director:swarm"
    if method == "POST" and re.fullmatch(
        r"/missions/[^/]{1,128}/orchestration/worker-wave", path
    ):
        return "director:swarm"
    if method == "POST" and re.fullmatch(
        r"/missions/[^/]{1,128}/orchestration/advisory/finalize", path
    ):
        return "director:swarm"
    if method == "POST" and re.fullmatch(
        r"/missions/[^/]{1,128}/orchestration/publish/handoff", path
    ):
        return "director:publish_handoff"
    if method == "POST" and re.fullmatch(r"/strategic-plans/[^/]{1,128}/stage", path):
        return "director:dispatch"
    return None


def install_director_workload_identity(app, *, redis_client=None) -> None:
    """Install the opt-in token endpoints and route-level DPoP authorization."""
    router = APIRouter()
    app.state.kdo_director_workload_redis = redis_client
    app.state.kdo_director_workload_runtime = None
    app.state.kdo_director_workload_repository = None

    @router.post("/workload/sessions/renew", status_code=201)
    async def renew_workload_session(body: WorkloadSessionRenewalBody, request: Request):
        """Renew an expired session for an existing browser-held public key."""
        await require_auth_context(request)
        workspace, actor = _human_workspace_operator(request)
        environment = os.getenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "").strip()
        if not environment:
            raise HTTPException(503, "Director workload environment is not configured")

        repository = _registry_for_request(request)
        try:
            identity_row = repository.get_agent_identity(
                workspace_id=workspace, agent_id=body.agent_id
            )
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Agent identity registry is unavailable") from exc
        if not isinstance(identity_row, dict):
            raise HTTPException(404, "Agent identity not found in this workspace")
        try:
            from services.v71_1_agent_identity import AgentIdentity, AgentStatus
            declared = identity_row["declared_capabilities"]
            if isinstance(declared, str):
                declared = json.loads(declared)
            if not isinstance(declared, (list, tuple)) or any(not isinstance(x, str) for x in declared):
                raise ValueError("invalid declared capabilities")
            identity = AgentIdentity(
                agent_id=str(identity_row["agent_id"]),
                workspace_id=str(identity_row["workspace_id"]),
                name=str(identity_row["name"]),
                purpose=str(identity_row["purpose"]),
                agent_class=str(identity_row["agent_class"]),
                version=str(identity_row["version"]),
                status=AgentStatus(str(identity_row["status"])),
                declared_capabilities=tuple(declared),
                metadata=(
                    identity_row["metadata"] if isinstance(identity_row["metadata"], dict)
                    else json.loads(identity_row["metadata"]) if identity_row["metadata"] else {}
                ),
                identity_fingerprint=str(identity_row["identity_fingerprint"]),
            )
            if (
                identity.workspace_id != workspace
                or identity.status != AgentStatus.ACTIVE
                or identity.identity_fingerprint != identity.fingerprint()
                or set(identity.declared_capabilities) not in (
                    {"director:read", "director:dispatch"},
                    {"director:read", "director:dispatch", "director:swarm"},
                    {"director:read", "director:dispatch", "director:swarm", "director:publish_handoff"},
                    {"director:read", "director:dispatch", "verification:request", "verification:read"},
                    {"director:read", "director:dispatch", "director:swarm", "verification:request", "verification:read"},
                    {"director:read", "director:dispatch", "director:swarm", "director:publish_handoff", "verification:request", "verification:read"},
                )
                or len(identity.declared_capabilities) not in (2, 3, 4, 5, 6)
            ):
                raise ValueError("identity is outside the Director workload contract")
            jwk = body.public_jwk.model_dump()
            thumbprint = public_jwk_thumbprint(jwk)
        except Exception as exc:
            raise HTTPException(409, "Director identity or registered public key is invalid") from exc

        try:
            result = repository.renew_workload_session(
                workspace_id=workspace,
                agent_id=body.agent_id,
                key_thumbprint=thumbprint,
                public_jwk=jwk,
                environment=environment,
                session_id="ws_" + secrets.token_urlsafe(18),
                session_ttl_seconds=body.session_ttl_seconds,
                created_by=actor,
                creation_reason=body.reason,
            )
        except RegistryRecordConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Workload session renewal registry is unavailable") from exc
        except Exception as exc:
            raise HTTPException(503, "Workload session renewal failed closed") from exc
        return {
            "status": "active",
            "workspace_id": workspace,
            "agent_id": body.agent_id,
            "key_id": result["key_id"],
            "key_expires_at": None,
            "session_id": result["session_id"],
            "environment": result["environment"],
            "expires_at": result["expires_at"].isoformat(),
            "renewed_by": actor,
            "authority_added": False,
        }

    @router.post("/workload/session-renewal-probe")
    async def director_session_renewal_probe(request: Request):
        """Operator-only, no-dispatch live probe of the signed renewal path.

        The route accepts no workspace, agent, scope or key input. It uses the
        verified operator workspace plus the server-configured Director
        identity, and runs the real client/manager renewal in a worker thread so
        the self-call can be served by this same event loop.
        """
        from .workload_session_probe import (
            DirectorWorkloadProbeConfigurationError,
            configured_probe_workspace,
            probe_enabled,
            run_director_workload_session_renewal_probe,
        )

        await require_auth_context(request)
        workspace, actor = _human_workspace_operator(request)
        if not probe_enabled():
            raise HTTPException(503, "Director workload session probe is disabled")
        configured_workspace = configured_probe_workspace()
        if configured_workspace is not None and configured_workspace != workspace:
            raise HTTPException(
                403, "Director workload session probe workspace mismatch"
            )
        agent_id = os.getenv("KDO_DIRECTOR_WORKLOAD_AGENT_ID", "").strip()
        if not agent_id:
            raise HTTPException(503, "Director workload agent identity is not configured")
        try:
            identity = _registry_for_request(request).get_agent_identity(
                workspace_id=workspace, agent_id=agent_id
            )
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Agent identity registry is unavailable") from exc
        except Exception as exc:
            logger.warning(
                "director_workload_session_probe_identity_check_failed error_type=%s",
                type(exc).__name__,
            )
            raise HTTPException(503, "Agent identity registry is unavailable") from exc
        if not isinstance(identity, dict):
            raise HTTPException(
                403, "Configured Director identity is not registered in this workspace"
            )

        logger.info(
            "director_workload_session_renewal_probe_invoked workspace_id=%s actor_id=%s",
            workspace,
            actor[:128],
        )
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    run_director_workload_session_renewal_probe,
                    workspace_id=workspace,
                ),
                timeout=DIRECTOR_WORKLOAD_PROBE_REQUEST_TIMEOUT_SECONDS,
            )
        except DirectorWorkloadProbeConfigurationError as exc:
            reason = str(exc)
            if not re.fullmatch(r"[a-z0-9_:]{1,160}", reason):
                reason = "probe_configuration_invalid"
            logger.warning(
                "director_workload_session_probe_unavailable workspace_id=%s reason=%s",
                workspace,
                reason,
            )
            return _probe_failure_response(reason, 503)
        except asyncio.TimeoutError:
            logger.warning(
                "director_workload_session_probe_timeout workspace_id=%s", workspace
            )
            return _probe_failure_response("probe_timeout", 504)
        except Exception as exc:
            logger.warning(
                "director_workload_session_probe_error workspace_id=%s error_type=%s",
                workspace,
                type(exc).__name__,
            )
            return _probe_failure_response("probe_unexpected_error", 502)
        return JSONResponse(
            result, status_code=200 if result["status"] != "failed" else 502
        )

    @router.post("/workload/engineering/session-renewal-nonce")
    async def engineering_session_renewal_nonce(
        body: EngineeringWorkerSessionRenewalChallengeBody, request: Request,
    ):
        """Issue a one-time challenge for a registered Engineering Worker key, even after session expiry."""
        runtime = _runtime_for_request(request)
        environment = runtime["environment"]
        try:
            thumbprint = public_jwk_thumbprint(body.public_jwk.model_dump())
            records = _registry_for_request(request).get_workload_grant_records(
                workspace_id=body.workspace_id, agent_id=body.agent_id,
                key_thumbprint=thumbprint,
            )
            identity = records.get("identity") or {}
            key = records.get("key") or {}
            permissions = records.get("permissions") or []
            from services.v71_1_agent_identity import AgentIdentity, AgentStatus
            declared = identity.get("declared_capabilities") or []
            if isinstance(declared, str):
                declared = json.loads(declared)
            metadata = identity.get("metadata") or {}
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            identity_model = AgentIdentity(
                agent_id=str(identity.get("agent_id", "")),
                workspace_id=str(identity.get("workspace_id", "")),
                name=str(identity.get("name", "")),
                purpose=str(identity.get("purpose", "")),
                agent_class=str(identity.get("agent_class", "")),
                version=str(identity.get("version", "")),
                status=AgentStatus(str(identity.get("status", ""))),
                declared_capabilities=tuple(declared),
                metadata=metadata,
                identity_fingerprint=str(identity.get("identity_fingerprint", "")),
            )
            grant_scope = _json_object(
                permissions[0].get("scope_json") if len(permissions) == 1 else None
            )
            grant_ok = (
                len(permissions) == 1
                and permissions[0].get("capability") == "engineering:execute_build"
                and permissions[0].get("effect") == "allow"
                and grant_scope == {"environment": environment}
            )
            now = datetime.now(timezone.utc)
            key_expiry = _as_utc_datetime(key.get("expires_at"))
            key_valid_from = _as_utc_datetime(key.get("valid_from"))
            key_jwk = _json_object(key.get("public_jwk"))
            if (
                identity_model.status != AgentStatus.ACTIVE
                or identity_model.agent_class != "engineering_worker"
                or identity_model.identity_fingerprint != identity_model.fingerprint()
                or tuple(identity_model.declared_capabilities) != ("engineering:execute_build",)
                or str(metadata.get("worker_id", "")) != body.worker_id
                or identity_model.workspace_id != body.workspace_id
                or identity_model.agent_id != body.agent_id
                or not grant_ok
                or key.get("workspace_id") != body.workspace_id
                or key.get("agent_id") != body.agent_id
                or key.get("status") != "active"
                or key.get("revoked_at") is not None
                or key.get("key_thumbprint") != thumbprint
                or key_jwk != body.public_jwk.model_dump()
                or key_valid_from is None
                or key_valid_from > now
                or (key_expiry is not None and key_expiry <= now)
            ):
                raise HTTPException(403, "Engineering Worker renewal contract rejected")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(403, "Engineering Worker renewal contract rejected") from exc
        renewal_binding = "engineering-renewal:" + body.agent_id
        try:
            nonce = issue_dpop_nonce(
                runtime["replay_store"], key_thumbprint=thumbprint,
                session_id=renewal_binding, purpose="session_renewal",
            )
        except Exception as exc:
            raise HTTPException(503, "Engineering Worker renewal challenge unavailable") from exc
        root_path = _external_mount_prefix(request)
        return {
            "nonce": nonce,
            "expires_in": 60,
            "purpose": "session_renewal",
            "renewal_endpoint_uri": runtime["public_origin"] + root_path + "/workload/engineering/session-renewal",
            "session_ttl_seconds": 28800,
        }

    @router.post("/workload/engineering/session-renewal", status_code=201)
    async def engineering_session_renewal(
        body: EngineeringWorkerSessionRenewalBody, request: Request,
    ):
        """Rotate only the Engineering Worker session after key-possession proof."""
        runtime = _runtime_for_request(request)
        try:
            thumbprint = public_jwk_thumbprint(body.public_jwk.model_dump())
            renewal_binding = "engineering-renewal:" + body.agent_id
            root_path = _external_mount_prefix(request)
            target_uri = runtime["public_origin"] + root_path + "/workload/engineering/session-renewal"
            WorkloadKeyPossessionVerifier(runtime["replay_store"]).verify(
                proof=body.possession_proof,
                expected_thumbprint=thumbprint,
                session_id=renewal_binding,
                method="POST",
                target_uri=target_uri,
                purpose="session_renewal",
            )
            result = _registry_for_request(request).renew_engineering_worker_session(
                workspace_id=body.workspace_id,
                agent_id=body.agent_id,
                worker_id=body.worker_id,
                key_thumbprint=thumbprint,
                public_jwk=body.public_jwk.model_dump(),
                environment=runtime["environment"],
                session_id="ews_" + secrets.token_urlsafe(18),
                session_ttl_seconds=body.session_ttl_seconds,
            )
        except RegistryRecordConflict as exc:
            raise HTTPException(403, "Engineering Worker session renewal rejected") from exc
        except (WorkloadIdentityError, WorkloadReplayStoreUnavailable) as exc:
            raise HTTPException(401, "Engineering Worker key-possession proof rejected") from exc
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Engineering Worker registry unavailable") from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(503, "Engineering Worker session renewal failed closed") from exc
        return {
            "status": "active",
            "workspace_id": body.workspace_id,
            "agent_id": body.agent_id,
            "worker_id": body.worker_id,
            "session_id": result["session_id"],
            "environment": result["environment"],
            "expires_at": result["expires_at"].isoformat(),
            "key_expires_at": result["key_expires_at"].isoformat() if result["key_expires_at"] else None,
            "session_reused": result["reused"],
            "authority_added": False,
            "scope": ["engineering:execute_build"],
        }

    def _director_renewal_thumbprint(
        body: DirectorSessionRenewalChallengeBody, request: Request,
    ) -> str:
        """Validate the exact registered Director key contract without requiring a live session."""
        runtime = _runtime_for_request(request)
        environment = runtime["environment"]
        required_scopes = None  # Derived from the fingerprint-verified registry identity.
        try:
            thumbprint = public_jwk_thumbprint(body.public_jwk.model_dump())
            records = _registry_for_request(request).get_workload_grant_records(
                workspace_id=body.workspace_id, agent_id=body.agent_id,
                key_thumbprint=thumbprint,
            )
            identity = records.get("identity") or {}
            key = records.get("key") or {}
            permissions = records.get("permissions") or []
            from services.v71_1_agent_identity import AgentIdentity, AgentStatus
            declared = identity.get("declared_capabilities") or []
            if isinstance(declared, str):
                declared = json.loads(declared)
            metadata = identity.get("metadata") or {}
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            identity_model = AgentIdentity(
                agent_id=str(identity.get("agent_id", "")),
                workspace_id=str(identity.get("workspace_id", "")),
                name=str(identity.get("name", "")),
                purpose=str(identity.get("purpose", "")),
                agent_class=str(identity.get("agent_class", "")),
                version=str(identity.get("version", "")),
                status=AgentStatus(str(identity.get("status", ""))),
                declared_capabilities=tuple(declared),
                metadata=metadata,
                identity_fingerprint=str(identity.get("identity_fingerprint", "")),
            )
            normalized_grants = set()
            for permission in permissions:
                scope = permission.get("scope_json", permission.get("scope"))
                if isinstance(scope, str):
                    scope = json.loads(scope)
                normalized_grants.add((
                    permission.get("capability"), permission.get("effect"),
                    json.dumps(scope, sort_keys=True),
                ))
            required_scopes = set(identity_model.declared_capabilities)
            allowed_scope_sets = (
                {"director:read", "director:dispatch", "director:swarm"},
                {"director:read", "director:dispatch", "director:swarm", "director:publish_handoff"},
                {"director:read", "director:dispatch", "verification:request", "verification:read"},
                {"director:read", "director:dispatch", "director:swarm", "verification:request", "verification:read"},
                {"director:read", "director:dispatch", "director:swarm", "director:publish_handoff", "verification:request", "verification:read"},
            )
            if required_scopes not in allowed_scope_sets:
                raise ValueError("Director identity scopes are outside the approved least-privilege contract")
            expected_grants = {
                (capability, "allow", json.dumps({"environment": environment}, sort_keys=True))
                for capability in required_scopes
            }
            now = datetime.now(timezone.utc)
            key_valid_from = _as_utc_datetime(key.get("valid_from"))
            key_jwk = _json_object(key.get("public_jwk"))
            rejection_reason = None
            if identity_model.status != AgentStatus.ACTIVE:
                rejection_reason = "identity_not_active"
            elif identity_model.agent_class != "director":
                rejection_reason = "identity_class_mismatch"
            elif identity_model.identity_fingerprint != identity_model.fingerprint():
                rejection_reason = "identity_fingerprint_mismatch"
            elif identity_model.workspace_id != body.workspace_id or identity_model.agent_id != body.agent_id:
                rejection_reason = "identity_binding_mismatch"
            elif set(identity_model.declared_capabilities) != required_scopes or len(identity_model.declared_capabilities) != len(required_scopes):
                rejection_reason = "identity_capabilities_mismatch"
            elif len(permissions) != len(expected_grants) or normalized_grants != expected_grants:
                rejection_reason = "registered_grants_mismatch"
            elif key.get("workspace_id") != body.workspace_id or key.get("agent_id") != body.agent_id:
                rejection_reason = "key_binding_mismatch"
            elif key.get("status") != "active":
                rejection_reason = "key_not_active"
            elif key.get("revoked_at") is not None:
                rejection_reason = "key_revoked"
            elif key.get("expires_at") is not None:
                rejection_reason = "key_expiry_not_perpetual"
            elif key.get("key_thumbprint") != thumbprint:
                rejection_reason = "key_thumbprint_mismatch"
            elif key_jwk != body.public_jwk.model_dump():
                rejection_reason = "registered_public_key_mismatch"
            elif key_valid_from is None:
                rejection_reason = "key_valid_from_missing"
            elif key_valid_from > now:
                rejection_reason = "key_not_yet_valid"

            if rejection_reason:
                logger.warning(
                    "director_session_renewal_contract_rejected reason_code=%s",
                    rejection_reason,
                )
                raise HTTPException(403, "Director session renewal contract rejected")
            return thumbprint
        except HTTPException:
            raise
        except RegistryRecordConflict as exc:
            logger.warning(
                "director_session_renewal_contract_rejected reason_code=registry_record_conflict"
            )
            raise HTTPException(403, "Director session renewal contract rejected") from exc
        except RegistryPersistenceUnavailable as exc:
            logger.warning(
                "director_session_renewal_contract_unavailable error_type=%s",
                type(exc).__name__,
            )
            raise HTTPException(503, "Director workload registry unavailable") from exc
        except Exception as exc:
            logger.warning(
                "director_session_renewal_contract_rejected reason_code=registry_validation_error error_type=%s",
                type(exc).__name__,
            )
            raise HTTPException(403, "Director session renewal contract rejected") from exc

    @router.post("/workload/session-renewal-nonce")
    async def director_session_renewal_nonce(
        body: DirectorSessionRenewalChallengeBody, request: Request,
    ):
        """Issue a one-time challenge for the exact registered Director key, even after session expiry."""
        runtime = _runtime_for_request(request)
        thumbprint = _director_renewal_thumbprint(body, request)
        renewal_binding = f"director-renewal:{body.workspace_id}:{body.agent_id}"
        try:
            nonce = issue_dpop_nonce(
                runtime["replay_store"], key_thumbprint=thumbprint,
                session_id=renewal_binding, purpose="session_renewal",
            )
        except Exception as exc:
            raise HTTPException(503, "Director renewal challenge unavailable") from exc
        root_path = _external_mount_prefix(request)
        return {
            "nonce": nonce,
            "expires_in": 60,
            "purpose": "session_renewal",
            "renewal_endpoint_uri": runtime["public_origin"] + root_path + "/workload/session-renewal",
            "session_ttl_seconds": 28800,
        }

    @router.post("/workload/session-renewal", status_code=201)
    async def director_session_renewal(
        body: DirectorSessionRenewalBody, request: Request,
    ):
        """Renew the bounded Director session after registered-key proof."""
        runtime = _runtime_for_request(request)
        try:
            thumbprint = public_jwk_thumbprint(body.public_jwk.model_dump())
            renewal_binding = f"director-renewal:{body.workspace_id}:{body.agent_id}"
            root_path = _external_mount_prefix(request)
            target_uri = runtime["public_origin"] + root_path + "/workload/session-renewal"
            WorkloadKeyPossessionVerifier(runtime["replay_store"]).verify(
                proof=body.possession_proof,
                expected_thumbprint=thumbprint,
                session_id=renewal_binding,
                method="POST",
                target_uri=target_uri,
                purpose="session_renewal",
            )
            result = _registry_for_request(request).renew_director_workload_session(
                workspace_id=body.workspace_id,
                agent_id=body.agent_id,
                key_thumbprint=thumbprint,
                public_jwk=body.public_jwk.model_dump(),
                environment=runtime["environment"],
                session_id="wds_" + secrets.token_urlsafe(18),
                session_ttl_seconds=body.session_ttl_seconds,
            )
        except RegistryRecordConflict as exc:
            raise HTTPException(403, "Director session renewal rejected") from exc
        except WorkloadIdentityError as exc:
            raise HTTPException(401, "Director key-possession proof rejected") from exc
        except WorkloadReplayStoreUnavailable as exc:
            raise HTTPException(503, "Director renewal replay store unavailable") from exc
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Director workload registry unavailable") from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(503, "Director session renewal failed closed") from exc
        return {
            "status": "active",
            "workspace_id": body.workspace_id,
            "agent_id": body.agent_id,
            "session_id": result["session_id"],
            "environment": result["environment"],
            "expires_at": result["expires_at"].isoformat(),
            "key_expires_at": None,
            "session_reused": result["reused"],
            "granted_scopes": result.get("granted_scopes") or ["director:read", "director:dispatch", "director:swarm"],
            "authority_added": False,
            "renewal_source": "director_workload_self_renewal",
        }

    @router.get("/workload/jwks")
    async def workload_signing_jwks(request: Request):
        """Publish only the active Vault-backed Director signing public key."""
        # JWKS discovery must not depend on Redis replay protection or the
        # Agent Registry. It reads only the fixed public key derived by the
        # restricted Vault signer provider; no private key bytes are returned.
        try:
            public_key = VaultDirectorWorkloadKeyProvider().verification_key(
                DIRECTOR_SIGNING_KEY_ID
            )
            public_raw = public_key.public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        except Exception as exc:
            logger.warning(
                "director_workload_public_key_unavailable error_type=%s",
                type(exc).__name__,
            )
            raise HTTPException(503, "Director workload public key is unavailable") from exc

        return {
            "keys": [{
                "kty": "OKP",
                "crv": "Ed25519",
                "use": "sig",
                "alg": "EdDSA",
                "kid": DIRECTOR_SIGNING_KEY_ID,
                "x": base64.urlsafe_b64encode(public_raw).rstrip(b"=").decode("ascii"),
            }]
        }

    @router.post("/workload/nonce")
    async def workload_issuance_nonce(body: WorkloadNonceBody, request: Request):
        runtime = _runtime_for_request(request)
        try:
            jwk = body.public_jwk.model_dump()
            thumbprint = public_jwk_thumbprint(jwk)
        except WorkloadIdentityError as exc:
            raise HTTPException(422, "Registered Ed25519 public JWK is required") from exc
        grant = _live_grant(runtime, body.workspace_id, body.agent_id, thumbprint)
        if grant.environment != runtime["environment"]:
            raise HTTPException(403, "Registered workload session belongs to a different environment")
        try:
            nonce = issue_dpop_nonce(
                runtime["replay_store"], key_thumbprint=thumbprint,
                session_id=grant.session_id, purpose="issuance",
            )
        except Exception as exc:
            logger.warning(
                "director_workload_issuance_nonce_failed error_type=%s",
                type(exc).__name__,
            )
            raise HTTPException(503, "Workload proof nonce service is unavailable") from exc
        return {
            "nonce": nonce,
            "expires_in": 60,
            "purpose": "issuance",
            "token_endpoint_uri": runtime["token_issuer"].token_endpoint_uri,
        }

    @router.post("/workload/token")
    async def workload_token(body: WorkloadTokenBody, request: Request):
        runtime = _runtime_for_request(request)
        try:
            jwk = body.public_jwk.model_dump()
            thumbprint = public_jwk_thumbprint(jwk)
        except WorkloadIdentityError as exc:
            raise HTTPException(422, "Registered Ed25519 public JWK is required") from exc
        grant = _live_grant(runtime, body.workspace_id, body.agent_id, thumbprint)
        if grant.environment != runtime["environment"]:
            raise HTTPException(403, "Registered workload session belongs to a different environment")
        try:
            token = runtime["token_issuer"].issue(
                workspace_id=body.workspace_id,
                agent_id=body.agent_id,
                public_jwk=jwk,
                requested_scopes=body.requested_scopes,
                possession_proof=body.possession_proof,
            )
        except WorkloadIdentityError as exc:
            # The exception text is a stable internal reason code. Restrict it
            # to a conservative identifier alphabet and never log proof/JWK,
            # nonce, token, or request-body material.
            logger.warning(
                "director_workload_token_rejected",
                extra={
                    "reason_code": _safe_workload_rejection_code(exc),
                    "workspace_id": body.workspace_id,
                    "agent_id": body.agent_id,
                    "route": "workload_token",
                },
            )
            raise HTTPException(401, "Workload credential or possession proof was rejected") from exc
        except (WorkloadKeyUnavailable, WorkloadReplayStoreUnavailable, RegistryPersistenceUnavailable) as exc:
            raise HTTPException(503, "Director workload issuer dependency is unavailable") from exc
        except Exception as exc:
            raise HTTPException(503, "Director workload token issuance failed closed") from exc
        try:
            principal = runtime["token_verifier"].verify(token)
        except (WorkloadIdentityError, WorkloadKeyUnavailable) as exc:
            raise HTTPException(503, "Director workload issuer returned an unverifiable token") from exc
        session_expires_at = getattr(grant, "session_expires_at", None)
        if hasattr(session_expires_at, "isoformat"):
            session_expires_at = session_expires_at.isoformat()
        elif session_expires_at is not None:
            session_expires_at = str(session_expires_at)
        return {
            "access_token": token,
            "token_type": "DPoP",
            "expires_in": max(0, principal.expires_at - principal.issued_at),
            "scope": sorted(principal.scopes),
            # Caller's own registry session expiry, for client-side proactive
            # renewal scheduling only. It does not grant or widen any scope.
            "session_expires_at": session_expires_at,
        }

    @router.post("/workload/engineering/authorize")
    async def authorize_engineering_workload(
        body: EngineeringWorkloadAuthorizationBody, request: Request,
    ):
        principal = getattr(request.state, "workload_principal", None)
        if principal is None:
            raise HTTPException(401, "Authenticated Engineering Worker workload principal required")
        if (
            body.workspace_id != principal.workspace_id
            or body.tenant_id != principal.workspace_id
            or body.action != "execute_build"
        ):
            raise HTTPException(403, "Engineering Worker workspace or action scope mismatch")
        repository = _registry_for_request(request)
        try:
            identity_row = repository.get_agent_identity(
                workspace_id=principal.workspace_id, agent_id=principal.agent_id
            )
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Engineering Worker identity lookup unavailable") from exc
        if not isinstance(identity_row, dict):
            raise HTTPException(403, "Registered Engineering Worker identity required")
        metadata = identity_row.get("metadata") or {}
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except Exception as exc:
                raise HTTPException(403, "Engineering Worker identity metadata invalid") from exc
        declared = identity_row.get("declared_capabilities") or []
        if isinstance(declared, str):
            try:
                declared = json.loads(declared)
            except Exception as exc:
                raise HTTPException(403, "Engineering Worker capability declaration invalid") from exc
        if (
            identity_row.get("agent_class") != "engineering_worker"
            or str(metadata.get("worker_id", "")) != body.worker_id
            or str(identity_row.get("status", "")) != "active"
            or "engineering:execute_build" not in declared
        ):
            raise HTTPException(403, "Workload identity is not the registered Engineering Worker")
        return {
            "authorized": True, "agent_id": principal.agent_id,
            "worker_id": body.worker_id, "workspace_id": principal.workspace_id,
            "action": "execute_build", "authority": "engineering_build_only",
        }

    @router.post("/workload/resource-nonce")
    async def workload_resource_nonce(request: Request):
        runtime = _runtime_for_request(request)
        authorization = request.headers.get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "dpop" or not token:
            raise HTTPException(401, "DPoP workload token required")
        try:
            principal = runtime["token_verifier"].verify(token)
        except WorkloadIdentityError as exc:
            raise HTTPException(401, "Workload token rejected") from exc
        grant = _live_grant(
            runtime, principal.workspace_id, principal.agent_id,
            principal.confirmation_thumbprint,
        )
        if (
            grant.session_id != principal.session_id
            or grant.environment != principal.environment
            or grant.environment != runtime["environment"]
            or not principal.scopes.issubset(grant.granted_scopes)
        ):
            raise HTTPException(403, "Workload token no longer matches active registry grants")
        try:
            nonce = issue_dpop_nonce(
                runtime["replay_store"],
                key_thumbprint=principal.confirmation_thumbprint,
                session_id=principal.session_id,
                purpose="resource",
            )
        except Exception as exc:
            raise HTTPException(503, "Workload proof nonce service is unavailable") from exc
        return {"nonce": nonce, "expires_in": 60, "purpose": "resource"}

    @router.post("/workload/identities/director", status_code=201)
    async def provision_director_workload_identity(body: DirectorIdentityProvisionBody, request: Request):
        """Create one workspace-bound, audited Director identity with read/stage only."""
        # Bind KCPG's verified signed human envelope before checking authority.
        # Otherwise this route sees only the gateway service principal context.
        await require_auth_context(request)
        workspace, actor = _human_workspace_operator(request)
        environment = os.getenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "").strip()
        if not environment:
            raise HTTPException(503, "Director workload environment is not configured")
        import hashlib
        agent_id = "director-" + hashlib.sha256(workspace.encode("utf-8")).hexdigest()[:20]
        from services.v71_1_agent_identity import AgentIdentity, AgentStatus
        from services.v71_2_agent_capability_permissions import AgentCapabilityPermission, PermissionEffect
        identity = AgentIdentity(
            agent_id=agent_id, workspace_id=workspace, name="KDO Director Workload",
            purpose="Workspace-bound Director principal for mission reads and governed plan staging",
            agent_class="director", version="1", status=AgentStatus.ACTIVE,
            declared_capabilities=("director:dispatch", "director:read"),
            metadata={"provisioning":"verified_human_owner_admin","authority":"none",
                      "execution":"not_granted","publishing":"not_granted"},
        )
        identity = AgentIdentity(**{**identity.__dict__, "identity_fingerprint": identity.fingerprint()})
        permissions = []
        for capability in ("director:read", "director:dispatch"):
            permission = AgentCapabilityPermission(
                permission_id="perm_" + secrets.token_urlsafe(18), workspace_id=workspace,
                agent_id=agent_id, capability=capability, effect=PermissionEffect.ALLOW,
                scope={"environment": environment}, version="1",
            )
            permissions.append(AgentCapabilityPermission(
                **{**permission.__dict__, "permission_fingerprint": permission.fingerprint()}
            ))
        repository = _registry_for_request(request)
        try:
            repository.create_director_workload_identity(
                identity=identity, permissions=permissions, actor_id=actor,
                reason=body.reason, environment=environment,
            )
        except RegistryRecordConflict as exc:
            raise HTTPException(409, "Director workload identity already exists; refusing replacement") from exc
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Director identity provisioning registry is unavailable") from exc
        except Exception as exc:
            raise HTTPException(503, "Director identity provisioning failed closed") from exc
        return {
            "agent_id": agent_id, "workspace_id": workspace, "status": "active",
            "environment": environment, "granted_scopes": ["director:read", "director:dispatch"],
            "key_enrolled": False, "session_created": False, "swarm_scope_granted": False,
            "execution_authority": False, "publishing_authority": False, "created_by": actor,
            "next_step": "Enroll a client-held Ed25519 public key through /workload/keys.",
        }

    @router.post("/workload/identities/director/publish-handoff-authority", status_code=200)
    async def grant_director_publish_handoff_authority(body: DirectorSwarmAuthorityUpgradeBody, request: Request):
        """Audited, one-way grant for the single Director publish-handoff route."""
        await require_auth_context(request)
        workspace, actor = _human_workspace_operator(request)
        environment = os.getenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "").strip()
        if not environment:
            raise HTTPException(503, "Director workload environment is not configured")
        import hashlib
        from services.v71_1_agent_identity import AgentIdentity, AgentStatus
        from services.v71_2_agent_capability_permissions import AgentCapabilityPermission, PermissionEffect
        agent_id = "director-" + hashlib.sha256(workspace.encode("utf-8")).hexdigest()[:20]
        repository = _registry_for_request(request)
        try:
            row = repository.get_agent_identity(workspace_id=workspace, agent_id=agent_id)
            if not isinstance(row, dict):
                raise HTTPException(404, "Director identity not found in this workspace")
            declared = row["declared_capabilities"]
            if isinstance(declared, str): declared = json.loads(declared)
            metadata = row.get("metadata") or {}
            if isinstance(metadata, str): metadata = json.loads(metadata)
            current = AgentIdentity(agent_id=str(row["agent_id"]), workspace_id=str(row["workspace_id"]),
                name=str(row["name"]), purpose=str(row["purpose"]), agent_class=str(row["agent_class"]),
                version=str(row["version"]), status=AgentStatus(str(row["status"])),
                declared_capabilities=tuple(declared), metadata=metadata,
                identity_fingerprint=str(row["identity_fingerprint"]))
            base = {"director:read", "director:dispatch"}
            current_scopes = set(current.declared_capabilities)
            allowed_previous = (base | {"director:swarm"},)
            target = current_scopes | {"director:publish_handoff"}
            if (current.workspace_id != workspace or current.agent_class != "director"
                or current.status != AgentStatus.ACTIVE or current.identity_fingerprint != current.fingerprint()
                or current_scopes not in allowed_previous):
                raise HTTPException(409, "Director identity is not at an eligible least-privilege revision")
            if "director:publish_handoff" in current_scopes:
                raise HTTPException(409, "Publish-handoff scope is already declared; verify its live permission grant before retrying")
            updated_metadata = dict(current.metadata)
            updated_metadata["publish_handoff_authority"] = "single_mission_bound_action_kernel_handoff_only"
            updated = AgentIdentity(agent_id=current.agent_id, workspace_id=current.workspace_id,
                name=current.name, purpose=current.purpose, agent_class=current.agent_class,
                version=current.version, status=current.status,
                declared_capabilities=tuple(sorted(target)), metadata=updated_metadata)
            updated = AgentIdentity(**{**updated.__dict__, "identity_fingerprint": updated.fingerprint()})
            permission = AgentCapabilityPermission(permission_id="perm_" + secrets.token_urlsafe(18),
                workspace_id=workspace, agent_id=agent_id, capability="director:publish_handoff",
                effect=PermissionEffect.ALLOW, scope={"environment": environment}, version="1")
            permission = AgentCapabilityPermission(**{**permission.__dict__,
                "permission_fingerprint": permission.fingerprint()})
            repository.grant_director_publish_handoff_authority(identity=updated,
                expected_fingerprint=current.identity_fingerprint, permission=permission,
                actor_id=actor, reason=body.reason, environment=environment)
        except HTTPException:
            raise
        except RegistryRecordConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Director authority registry is unavailable") from exc
        except Exception as exc:
            raise HTTPException(503, "Director publish-handoff authority grant failed closed") from exc
        return {"agent_id": agent_id, "workspace_id": workspace, "status": "active",
            "granted_scopes": sorted(target), "authority_added": True,
            "publish_handoff_route_only": True, "swarm_scope_is_not_publish_authority": True,
            "unrestricted_execution_authority": False, "created_by": actor}

    @router.post("/workload/identities/director/swarm-authority", status_code=200)
    async def grant_director_swarm_authority(body: DirectorSwarmAuthorityUpgradeBody, request: Request):
        """Audited, one-way upgrade of the existing Director identity for bounded Swarm routes."""
        await require_auth_context(request)
        workspace, actor = _human_workspace_operator(request)
        environment = os.getenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "").strip()
        if not environment:
            raise HTTPException(503, "Director workload environment is not configured")
        import hashlib
        from services.v71_1_agent_identity import AgentIdentity, AgentStatus
        from services.v71_2_agent_capability_permissions import AgentCapabilityPermission, PermissionEffect
        agent_id = "director-" + hashlib.sha256(workspace.encode("utf-8")).hexdigest()[:20]
        repository = _registry_for_request(request)
        try:
            row = repository.get_agent_identity(workspace_id=workspace, agent_id=agent_id)
            if not isinstance(row, dict):
                raise HTTPException(404, "Director identity not found in this workspace")
            declared = row["declared_capabilities"]
            if isinstance(declared, str): declared = json.loads(declared)
            metadata = row.get("metadata") or {}
            if isinstance(metadata, str): metadata = json.loads(metadata)
            current = AgentIdentity(agent_id=str(row["agent_id"]), workspace_id=str(row["workspace_id"]),
                name=str(row["name"]), purpose=str(row["purpose"]), agent_class=str(row["agent_class"]),
                version=str(row["version"]), status=AgentStatus(str(row["status"])),
                declared_capabilities=tuple(declared), metadata=metadata,
                identity_fingerprint=str(row["identity_fingerprint"]))
            base = {"director:read", "director:dispatch"}
            expanded = base | {"director:swarm"}
            if (current.workspace_id != workspace or current.agent_class != "director"
                or current.status != AgentStatus.ACTIVE or current.identity_fingerprint != current.fingerprint()
                or set(current.declared_capabilities) not in (base, expanded)):
                raise HTTPException(409, "Director identity is not at an eligible revision")
            if set(current.declared_capabilities) == expanded:
                return {"agent_id": agent_id, "workspace_id": workspace, "status": "already_enabled",
                    "granted_scopes": sorted(expanded), "authority_added": False}
            updated_metadata = dict(current.metadata)
            updated_metadata["swarm_authority"] = "bounded_worker_wave_and_advisory_assessment"
            updated = AgentIdentity(agent_id=current.agent_id, workspace_id=current.workspace_id,
                name=current.name, purpose=current.purpose, agent_class=current.agent_class,
                version=current.version, status=current.status,
                declared_capabilities=("director:dispatch", "director:read", "director:swarm"),
                metadata=updated_metadata)
            updated = AgentIdentity(**{**updated.__dict__, "identity_fingerprint": updated.fingerprint()})
            permission = AgentCapabilityPermission(permission_id="perm_" + secrets.token_urlsafe(18),
                workspace_id=workspace, agent_id=agent_id, capability="director:swarm",
                effect=PermissionEffect.ALLOW, scope={"environment": environment}, version="1")
            permission = AgentCapabilityPermission(**{**permission.__dict__,
                "permission_fingerprint": permission.fingerprint()})
            repository.upgrade_director_swarm_authority(identity=updated,
                expected_fingerprint=current.identity_fingerprint, permission=permission,
                actor_id=actor, reason=body.reason, environment=environment)
        except HTTPException:
            raise
        except RegistryRecordConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Director authority registry is unavailable") from exc
        except Exception as exc:
            raise HTTPException(503, "Director Swarm authority upgrade failed closed") from exc
        return {"agent_id": agent_id, "workspace_id": workspace, "status": "active",
            "granted_scopes": ["director:read", "director:dispatch", "director:swarm"],
            "authority_added": True, "worker_wave_execution": True, "advisory_swarm_assessment": True,
            "publishing_authority": False, "unrestricted_execution_authority": False, "created_by": actor}

    @router.post("/workload/identities/director/verification-authority", status_code=200)
    async def grant_director_verification_authority(
        body: DirectorSwarmAuthorityUpgradeBody, request: Request,
    ):
        """Audited one-way grant of only the native verifier request/read scopes."""
        await require_auth_context(request)
        workspace, actor = _human_workspace_operator(request)
        environment = os.getenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "").strip()
        if not environment:
            raise HTTPException(503, "Director workload environment is not configured")
        import hashlib
        from services.v71_1_agent_identity import AgentIdentity, AgentStatus
        from services.v71_2_agent_capability_permissions import (
            AgentCapabilityPermission, PermissionEffect,
        )

        agent_id = "director-" + hashlib.sha256(workspace.encode("utf-8")).hexdigest()[:20]
        repository = _registry_for_request(request)
        try:
            row = repository.get_agent_identity(workspace_id=workspace, agent_id=agent_id)
            if not isinstance(row, dict):
                raise HTTPException(404, "Director identity not found in this workspace")
            declared = row["declared_capabilities"]
            if isinstance(declared, str):
                declared = json.loads(declared)
            metadata = row.get("metadata") or {}
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            current = AgentIdentity(
                agent_id=str(row["agent_id"]),
                workspace_id=str(row["workspace_id"]),
                name=str(row["name"]),
                purpose=str(row["purpose"]),
                agent_class=str(row["agent_class"]),
                version=str(row["version"]),
                status=AgentStatus(str(row["status"])),
                declared_capabilities=tuple(declared),
                metadata=metadata,
                identity_fingerprint=str(row["identity_fingerprint"]),
            )
            base = {"director:read", "director:dispatch"}
            verification_scopes = {"verification:request", "verification:read"}
            current_scopes = set(current.declared_capabilities)
            allowed_previous = {
                frozenset(base),
                frozenset(base | {"director:swarm"}),
                frozenset(base | {"director:swarm", "director:publish_handoff"}),
            }
            if (
                current.workspace_id != workspace
                or current.agent_class != "director"
                or current.status != AgentStatus.ACTIVE
                or current.identity_fingerprint != current.fingerprint()
                or frozenset(current_scopes) not in allowed_previous
            ):
                raise HTTPException(409, "Director identity is not at an eligible least-privilege revision")

            target = current_scopes | verification_scopes
            updated_metadata = dict(current.metadata)
            updated_metadata["verification_authority"] = "native_verifier_request_and_read_only"
            updated = AgentIdentity(
                agent_id=current.agent_id,
                workspace_id=current.workspace_id,
                name=current.name,
                purpose=current.purpose,
                agent_class=current.agent_class,
                version=current.version,
                status=current.status,
                declared_capabilities=tuple(sorted(target)),
                metadata=updated_metadata,
            )
            updated = AgentIdentity(**{
                **updated.__dict__, "identity_fingerprint": updated.fingerprint()
            })
            permissions = []
            for capability in sorted(verification_scopes):
                permission = AgentCapabilityPermission(
                    permission_id="perm_" + secrets.token_urlsafe(18),
                    workspace_id=workspace,
                    agent_id=agent_id,
                    capability=capability,
                    effect=PermissionEffect.ALLOW,
                    scope={"environment": environment},
                    version="1",
                )
                permissions.append(AgentCapabilityPermission(**{
                    **permission.__dict__,
                    "permission_fingerprint": permission.fingerprint(),
                }))
            repository.grant_director_verification_authority(
                identity=updated,
                expected_fingerprint=current.identity_fingerprint,
                permissions=tuple(permissions),
                actor_id=actor,
                reason=body.reason,
                environment=environment,
            )
        except HTTPException:
            raise
        except RegistryRecordConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Director verification authority registry is unavailable") from exc
        except Exception as exc:
            raise HTTPException(503, "Director verification authority grant failed closed") from exc

        return {
            "agent_id": agent_id,
            "workspace_id": workspace,
            "status": "active",
            "granted_scopes": sorted(target),
            "new_scopes": sorted(verification_scopes),
            "authority_added": True,
            "verification_request_read_only": True,
            "execution_authority": False,
            "publishing_authority": False,
            "mission_admission_authority": False,
            "created_by": actor,
        }

    @router.post("/workload/identities/engineering-worker", status_code=201)
    async def provision_engineering_worker_identity(
        body: EngineeringWorkerIdentityProvisionBody, request: Request,
    ):
        """Register a proposed Engineering Worker identity; never grant authority."""
        await require_auth_context(request)
        workspace, actor = _human_workspace_operator(request)
        import hashlib
        agent_id = "kdo-engineering-worker-" + hashlib.sha256(
            workspace.encode("utf-8")
        ).hexdigest()[:20]
        from services.v71_1_agent_identity import AgentIdentity, AgentStatus

        identity = AgentIdentity(
            agent_id=agent_id,
            workspace_id=workspace,
            name="KDO Engineering Worker",
            purpose="Workspace-bound identity for the dedicated KDO Engineering Vertical worker",
            agent_class="engineering_worker",
            version="1",
            status=AgentStatus.PROPOSED,
            declared_capabilities=(),
            metadata={
                "worker_id": body.worker_id,
                "provisioning": "verified_human_owner_admin",
                "authority": "none",
                "execution": "not_granted",
                "publishing": "not_granted",
                "director": "not_granted",
            },
        )
        identity = AgentIdentity(**{
            **identity.__dict__, "identity_fingerprint": identity.fingerprint()
        })
        repository = _registry_for_request(request)
        try:
            repository.create_engineering_worker_identity(
                identity=identity, actor_id=actor, worker_id=body.worker_id,
                reason=body.reason,
            )
        except RegistryRecordConflict as exc:
            raise HTTPException(
                409, "Engineering Worker identity already exists; refusing replacement"
            ) from exc
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(
                503, "Engineering Worker identity registry is unavailable"
            ) from exc
        except Exception as exc:
            raise HTTPException(
                503, "Engineering Worker identity registration failed closed"
            ) from exc
        return {
            "agent_id": agent_id,
            "worker_id": body.worker_id,
            "workspace_id": workspace,
            "status": "proposed",
            "declared_capabilities": [],
            "permission_grants_created": 0,
            "workload_keys_created": 0,
            "workload_sessions_created": 0,
            "execution_authority": False,
            "publishing_authority": False,
            "director_authority": False,
            "created_by": actor,
            "next_step": "Review identity and separately authorize it through the governed Agent Registry lifecycle.",
        }

    @router.post("/workload/identities/engineering-worker/{agent_id}/activate", status_code=200)
    async def activate_engineering_worker_identity(
        agent_id: str, body: EngineeringWorkerActivationBody, request: Request,
    ):
        """Human-authorized atomic activation with one build capability and one key/session."""
        await require_auth_context(request)
        workspace, actor = _human_workspace_operator(request)
        environment = os.getenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "").strip()
        if not environment or (body.environment is not None and body.environment != environment):
            raise HTTPException(409, "Requested workload environment does not match server policy")
        repository = _registry_for_request(request)
        try:
            row = repository.get_agent_identity(workspace_id=workspace, agent_id=agent_id)
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Agent identity registry is unavailable") from exc
        if not isinstance(row, dict):
            raise HTTPException(404, "Proposed Engineering Worker identity not found")
        try:
            from services.v71_1_agent_identity import AgentIdentity, AgentStatus
            from services.v71_2_agent_capability_permissions import AgentCapabilityPermission, PermissionEffect
            declared = row["declared_capabilities"]
            if isinstance(declared, str):
                declared = json.loads(declared)
            metadata = row["metadata"]
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            if not isinstance(metadata, Mapping):
                raise ValueError("invalid identity metadata")
            proposed = AgentIdentity(
                agent_id=str(row["agent_id"]), workspace_id=str(row["workspace_id"]),
                name=str(row["name"]), purpose=str(row["purpose"]),
                agent_class=str(row["agent_class"]), version=str(row["version"]),
                status=AgentStatus(str(row["status"])),
                declared_capabilities=tuple(declared or ()), metadata=dict(metadata),
                identity_fingerprint=str(row["identity_fingerprint"]),
            )
            if (
                proposed.status != AgentStatus.PROPOSED
                or proposed.agent_class != "engineering_worker"
                or proposed.declared_capabilities
                or proposed.identity_fingerprint != proposed.fingerprint()
                or str(metadata.get("worker_id", "")) != body.worker_id
            ):
                raise ValueError("identity is not an unchanged proposed Engineering Worker")
            capability = "engineering:execute_build"
            active = AgentIdentity(**{
                **proposed.__dict__, "status": AgentStatus.ACTIVE,
                "declared_capabilities": (capability,), "identity_fingerprint": "",
            })
            active = AgentIdentity(**{
                **active.__dict__, "identity_fingerprint": active.fingerprint()
            })
            permission = AgentCapabilityPermission(
                permission_id="perm_" + secrets.token_urlsafe(18),
                workspace_id=workspace, agent_id=agent_id, capability=capability,
                effect=PermissionEffect.ALLOW, scope={"environment": environment}, version="1",
            )
            permission = AgentCapabilityPermission(**{
                **permission.__dict__, "permission_fingerprint": permission.fingerprint()
            })
            jwk = body.public_jwk.model_dump()
            thumbprint = public_jwk_thumbprint(jwk)
        except Exception as exc:
            raise HTTPException(409, "Engineering Worker identity or public key is invalid") from exc
        now = datetime.now(timezone.utc)
        key_id = "wk_" + secrets.token_urlsafe(12)
        session_id = "ws_" + secrets.token_urlsafe(18)
        # Engineering Worker keys are stable until explicit revocation/rotation.
        # Only workload sessions receive a bounded expiry.
        key_expires = None
        session_expires = now + timedelta(seconds=body.session_ttl_seconds)
        try:
            repository.activate_engineering_worker_identity(
                identity=active, expected_fingerprint=proposed.identity_fingerprint,
                permission=permission, key_id=key_id, key_thumbprint=thumbprint,
                public_jwk=jwk, key_expires_at=key_expires, session_id=session_id,
                environment=environment, session_expires_at=session_expires,
                actor_id=actor, reason=body.reason,
            )
        except RegistryRecordConflict as exc:
            raise HTTPException(409, "Engineering Worker changed or conflicts with an existing grant/key; no activation committed") from exc
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Engineering Worker activation registry is unavailable") from exc
        except Exception as exc:
            raise HTTPException(503, "Engineering Worker activation failed closed") from exc
        return {
            "agent_id": agent_id, "worker_id": body.worker_id,
            "workspace_id": workspace, "status": "active",
            "granted_scopes": [capability], "key_id": key_id,
            "key_thumbprint": thumbprint, "session_id": session_id,
            "environment": environment, "key_expires_at": None,
            "session_expires_at": session_expires.isoformat(),
            "publishing_authority": False, "director_authority": False,
            "created_by": actor,
        }

    @router.post("/workload/runtime-key/enroll-and-verify")
    async def enroll_runtime_director_key(
        body: RuntimeDirectorKeyEnrollmentBody, request: Request,
    ):
        """Owner-authorized enrollment and proof of the backend-held Director key."""
        await require_auth_context(request)
        workspace, actor = _human_workspace_operator(request)
        environment = os.getenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "").strip()
        configured_agent_id = os.getenv("KDO_DIRECTOR_WORKLOAD_AGENT_ID", "").strip()
        if not environment or not configured_agent_id:
            raise HTTPException(503, "Director runtime key identity configuration is incomplete")

        # Load and derive the public key from the exact private seed held by the
        # KDO service. The private key never leaves this process.
        try:
            from services.director.runtime_agent_proof_key import (
                create_runtime_possession_proof, load_runtime_director_proof_key,
            )
            proof_key, public_jwk = load_runtime_director_proof_key()
            thumbprint = public_jwk_thumbprint(public_jwk)
            runtime = _runtime_for_request(request)
            # Fail before writing a new registry binding if the independent
            # Vault signer cannot provide its dedicated Ed25519 signing key.
            signing_key = runtime["token_issuer"].key_provider.signing_key(DIRECTOR_SIGNING_KEY_ID)
            if signing_key is None:
                raise RuntimeError("director_vault_signer_unavailable")
        except Exception as exc:
            raise HTTPException(503, "Director runtime proof key or Vault signer is unavailable") from exc

        repository = _registry_for_request(request)
        try:
            row = repository.get_agent_identity(
                workspace_id=workspace, agent_id=configured_agent_id
            )
            if not isinstance(row, dict):
                raise HTTPException(404, "Configured Director identity was not found in this workspace")
            from services.v71_1_agent_identity import AgentIdentity, AgentStatus
            declared = row.get("declared_capabilities") or []
            if isinstance(declared, str):
                declared = json.loads(declared)
            metadata = row.get("metadata") or {}
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            identity = AgentIdentity(
                agent_id=str(row.get("agent_id", "")),
                workspace_id=str(row.get("workspace_id", "")),
                name=str(row.get("name", "")),
                purpose=str(row.get("purpose", "")),
                agent_class=str(row.get("agent_class", "")),
                version=str(row.get("version", "")),
                status=AgentStatus(str(row.get("status", ""))),
                declared_capabilities=tuple(declared),
                metadata=metadata,
                identity_fingerprint=str(row.get("identity_fingerprint", "")),
            )
            allowed_director_scope_sets = (
                {"director:read", "director:dispatch"},
                {"director:read", "director:dispatch", "director:swarm"},
                {"director:read", "director:dispatch", "director:swarm", "director:publish_handoff"},
                {"director:read", "director:dispatch", "verification:request", "verification:read"},
                {"director:read", "director:dispatch", "director:swarm", "verification:request", "verification:read"},
                {"director:read", "director:dispatch", "director:swarm", "director:publish_handoff", "verification:request", "verification:read"},
            )
            if (
                identity.workspace_id != workspace
                or identity.status != AgentStatus.ACTIVE
                or identity.agent_class != "director"
                or identity.identity_fingerprint != identity.fingerprint()
                or set(identity.declared_capabilities) not in allowed_director_scope_sets
                or len(identity.declared_capabilities) not in (2, 3, 4, 5, 6)
            ):
                raise HTTPException(409, "Existing Director identity is outside the approved workload contract")

            # Reuse a live binding for this exact key. If the key exists but its
            # bounded session expired, rotate only the session; never replace
            # the identity, grants, or an unrelated browser-held key.
            grant = runtime["resolver"].resolve_active_grant(
                workspace_id=workspace, agent_id=configured_agent_id,
                key_thumbprint=thumbprint,
            )
            key_id = None
            session_id = None
            if grant is None:
                key_id = "wk_" + secrets.token_urlsafe(12)
                session_id = "ws_" + secrets.token_urlsafe(18)
                now = datetime.now(timezone.utc)
                try:
                    repository.register_workload_binding(
                        workspace_id=workspace,
                        agent_id=configured_agent_id,
                        key_id=key_id,
                        key_thumbprint=thumbprint,
                        public_jwk=public_jwk,
                        key_expires_at=None,
                        session_id=session_id,
                        environment=environment,
                        session_expires_at=now + timedelta(seconds=28800),
                        created_by=actor,
                        creation_reason=body.reason,
                    )
                except RegistryRecordConflict:
                    renewed = repository.renew_workload_session(
                        workspace_id=workspace,
                        agent_id=configured_agent_id,
                        key_thumbprint=thumbprint,
                        public_jwk=public_jwk,
                        environment=environment,
                        session_id="ws_" + secrets.token_urlsafe(18),
                        session_ttl_seconds=28800,
                        created_by=actor,
                        creation_reason=body.reason,
                    )
                    key_id = renewed["key_id"]
                    session_id = renewed["session_id"]
                grant = runtime["resolver"].resolve_active_grant(
                    workspace_id=workspace, agent_id=configured_agent_id,
                    key_thumbprint=thumbprint,
                )
            if (
                grant is None
                or grant.workspace_id != workspace
                or grant.agent_id != configured_agent_id
                or grant.key_thumbprint != thumbprint
                or grant.environment != environment
                or grant.agent_status != "active" or grant.session_status != "active"
                or not {"director:read", "director:dispatch"}.issubset(grant.granted_scopes)
                or not grant.granted_scopes.issubset(set(identity.declared_capabilities))
            ):
                raise HTTPException(403, "Runtime Director key has no matching active least-privilege grant")
            session_id = grant.session_id
            records = repository.get_workload_grant_records(
                workspace_id=workspace, agent_id=configured_agent_id,
                key_thumbprint=thumbprint,
            )
            key_record = records.get("key") or {}
            key_id = key_record.get("key_id") or key_id

            enrollment_scopes = _runtime_enrollment_scopes(grant.granted_scopes)
            nonce = issue_dpop_nonce(
                runtime["replay_store"], key_thumbprint=thumbprint,
                session_id=session_id, purpose="issuance",
            )
            possession_proof = create_runtime_possession_proof(
                proof_key, public_jwk, nonce=nonce,
                target_uri=runtime["token_issuer"].token_endpoint_uri,
            )
            token = runtime["token_issuer"].issue(
                workspace_id=workspace,
                agent_id=configured_agent_id,
                public_jwk=public_jwk,
                requested_scopes=sorted(enrollment_scopes),
                possession_proof=possession_proof,
            )
            principal = runtime["token_verifier"].verify(token)
            if (
                principal.workspace_id != workspace
                or principal.agent_id != configured_agent_id
                or principal.session_id != session_id
                or principal.confirmation_thumbprint != thumbprint
                or principal.scopes != enrollment_scopes
            ):
                raise RuntimeError("director_runtime_token_self_check_failed")
            # The access token and private key are deliberately discarded.
            return {
                "status": "active",
                "workspace_id": workspace,
                "agent_id": configured_agent_id,
                "key_id": key_id,
                "key_thumbprint": thumbprint,
                "session_id": session_id,
                "environment": environment,
                "key_expires_at": None,
                "session_expires_at": (
                    records.get("sessions", [{}])[0].get("expires_at").isoformat()
                    if records.get("sessions")
                    and isinstance(records.get("sessions")[0], dict)
                    and hasattr(records.get("sessions")[0].get("expires_at"), "isoformat")
                    else (
                        records.get("sessions", [{}])[0].get("expires_at")
                        if records.get("sessions")
                        and isinstance(records.get("sessions")[0], dict)
                        else None
                    )
                ),
                "granted_scopes": sorted(principal.scopes),
                "runtime_key_custody": "backend_secret",
                "dpop_possession_verified": True,
                "vault_signer_verified": True,
                "token_discarded": True,
                "execution_authority": False,
                "publishing_authority": False,
                "verified_by": actor,
            }
        except HTTPException:
            raise
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Director workload registry is unavailable") from exc
        except RegistryRecordConflict as exc:
            raise HTTPException(409, "Runtime Director key binding conflicts with an existing registry record") from exc
        except Exception as exc:
            logger.warning(
                "director_runtime_key_enrollment_failed",
                extra={"workspace_id": workspace, "agent_id": configured_agent_id},
            )
            raise HTTPException(503, "Director runtime key enrollment or cryptographic verification failed closed") from exc

    @router.post("/workload/keys")
    async def enroll_workload_key(body: WorkloadKeyEnrollmentBody, request: Request):
        await require_auth_context(request)
        workspace, actor = _human_workspace_operator(request)
        environment = os.getenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "").strip()
        if not environment or (body.environment is not None and body.environment != environment):
            raise HTTPException(409, "Requested workload environment does not match server policy")
        if body.key_ttl_seconds is not None and body.session_ttl_seconds > body.key_ttl_seconds:
            raise HTTPException(422, "Session expiry cannot exceed key expiry")
        repository = _registry_for_request(request)
        try:
            identity_row = repository.get_agent_identity(
                workspace_id=workspace, agent_id=body.agent_id
            )
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Agent identity registry is unavailable") from exc
        if not isinstance(identity_row, dict):
            raise HTTPException(404, "Agent identity not found in this workspace")
        try:
            from services.v71_1_agent_identity import AgentIdentity, AgentStatus
            declared = identity_row["declared_capabilities"]
            if isinstance(declared, str):
                declared = json.loads(declared)
            if not isinstance(declared, (list, tuple)) or any(not isinstance(x, str) for x in declared):
                raise ValueError("invalid declared capabilities")
            identity = AgentIdentity(
                agent_id=str(identity_row["agent_id"]),
                workspace_id=str(identity_row["workspace_id"]),
                name=str(identity_row["name"]),
                purpose=str(identity_row["purpose"]),
                agent_class=str(identity_row["agent_class"]),
                version=str(identity_row["version"]),
                status=AgentStatus(str(identity_row["status"])),
                declared_capabilities=tuple(declared),
                metadata=(
                    identity_row["metadata"] if isinstance(identity_row["metadata"], dict)
                    else json.loads(identity_row["metadata"]) if identity_row["metadata"] else {}
                ),
                identity_fingerprint=str(identity_row["identity_fingerprint"]),
            )
            if identity.status != AgentStatus.ACTIVE or identity.identity_fingerprint != identity.fingerprint():
                raise ValueError("agent identity is not active and fingerprint-valid")
            jwk = body.public_jwk.model_dump()
            thumbprint = public_jwk_thumbprint(jwk)
        except Exception as exc:
            raise HTTPException(409, "Agent identity or public key is invalid") from exc
        now = datetime.now(timezone.utc)
        key_id = "wk_" + secrets.token_urlsafe(12)
        session_id = "ws_" + secrets.token_urlsafe(18)
        try:
            repository.register_workload_binding(
                workspace_id=workspace,
                agent_id=body.agent_id,
                key_id=key_id,
                key_thumbprint=thumbprint,
                public_jwk=jwk,
                key_expires_at=(now + timedelta(seconds=body.key_ttl_seconds) if body.key_ttl_seconds is not None else None),
                session_id=session_id,
                environment=environment,
                session_expires_at=now + timedelta(seconds=body.session_ttl_seconds),
                created_by=actor,
                creation_reason=body.reason,
            )
        except RegistryRecordConflict as exc:
            raise HTTPException(409, "Workload key/session enrollment conflicts with an existing binding") from exc
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Workload key/session enrollment could not reach the registry") from exc
        except Exception as exc:
            raise HTTPException(409, "Workload key/session enrollment was not committed") from exc
        return {
            "agent_id": body.agent_id,
            "key_id": key_id,
            "key_thumbprint": thumbprint,
            "session_id": session_id,
            "environment": environment,
            "key_expires_at": (now + timedelta(seconds=body.key_ttl_seconds)).isoformat() if body.key_ttl_seconds is not None else None,
            "session_expires_at": (now + timedelta(seconds=body.session_ttl_seconds)).isoformat(),
            "created_by": actor,
            "status": "active",
        }

    @router.post("/workload/keys/{key_thumbprint}/revoke")
    async def revoke_workload_key(
        key_thumbprint: str, body: WorkloadRevocationBody, request: Request
    ):
        await require_auth_context(request)
        workspace, actor = _human_workspace_operator(request)
        repository = _registry_for_request(request)
        try:
            repository.revoke_workload_key(
                workspace_id=workspace, key_thumbprint=key_thumbprint,
                revoked_by=actor, reason=body.reason,
            )
        except RegistryRecordConflict as exc:
            # Never reveal whether a thumbprint belongs to another workspace.
            raise HTTPException(404, "Active workload key not found in this workspace") from exc
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Workload key revocation is unavailable") from exc
        except Exception as exc:
            raise HTTPException(503, "Workload key revocation failed closed") from exc
        return {"key_thumbprint": key_thumbprint, "status": "revoked", "revoked_by": actor}

    @router.post("/workload/sessions/{session_id}/revoke")
    async def revoke_workload_session(
        session_id: str, body: WorkloadRevocationBody, request: Request
    ):
        await require_auth_context(request)
        workspace, actor = _human_workspace_operator(request)
        repository = _registry_for_request(request)
        try:
            repository.revoke_workload_session_by_id(
                workspace_id=workspace, session_id=session_id,
                revoked_by=actor, reason=body.reason,
            )
        except RegistryRecordConflict as exc:
            raise HTTPException(404, "Active workload session not found in this workspace") from exc
        except RegistryPersistenceUnavailable as exc:
            raise HTTPException(503, "Workload session revocation is unavailable") from exc
        except Exception as exc:
            raise HTTPException(503, "Workload session revocation failed closed") from exc
        return {"session_id": session_id, "status": "revoked", "revoked_by": actor}

    app.include_router(router)

    @app.middleware("http")
    async def director_workload_authorization(request: Request, call_next):
        authorization = request.headers.get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        # RFC 9449 uses the distinct DPoP authorization scheme. This avoids
        # confusing human Supabase Bearer JWTs with agent workload tokens.
        if scheme.lower() != "dpop" or token.count(".") != 2:
            return await call_next(request)
        root_path = str(request.scope.get("root_path") or "")
        original_path = request.url.path
        path = _normalize_workload_route_path(original_path, root_path)
        external_prefix = root_path.rstrip("/")
        if not external_prefix and original_path.startswith("/director/"):
            external_prefix = "/director"
        if path in {"/workload/nonce", "/workload/token", "/workload/keys"} or re.fullmatch(
            r"/workload/(?:keys/[^/]+/revoke|sessions/[^/]+/revoke)", path
        ):
            return await call_next(request)
        try:
            policy = _route_policy(request.method.upper(), path)
            if policy is None:
                return JSONResponse({"detail": "This Director route is not available to workload principals"}, status_code=403)
            runtime = _runtime_for_request(request)
            principal = runtime["token_verifier"].verify(token)
            if path == "/workload/resource-nonce":
                allowed_nonce_scopes = {"director:read", "engineering:execute_build"}
                policy = next((scope for scope in sorted(allowed_nonce_scopes) if scope in principal.scopes), None)
                if policy is None:
                    return JSONResponse({"detail": "Workload token lacks a supported resource scope"}, status_code=403)
            grant = _live_grant(
                runtime, principal.workspace_id, principal.agent_id,
                principal.confirmation_thumbprint,
            )
            if (
                grant.session_id != principal.session_id
                or grant.environment != principal.environment
                or grant.environment != runtime["environment"]
                or not principal.scopes.issubset(grant.granted_scopes)
            ):
                return JSONResponse({"detail": "Workload token has been revoked or narrowed by current registry policy"}, status_code=403)
            if policy not in principal.scopes:
                return JSONResponse({"detail": "Workload token lacks the required Director scope"}, status_code=403)
            if not (request.method.upper() == "POST" and path == "/workload/resource-nonce"):
                proof = request.headers.get("dpop", "")
                if not proof:
                    return JSONResponse({"detail": "DPoP proof is required"}, status_code=401)
                target_path = external_prefix + path
                target = runtime["public_origin"] + (target_path if target_path.startswith("/") else "/" + target_path)
                runtime["dpop_verifier"].verify(
                    access_token=token, principal=principal, proof=proof,
                    method=request.method, target_uri=target,
                )
            request.state.workload_principal = principal
            request.state.auth_identity = SimpleNamespace(valid=True)
            request.state.request_context = SimpleNamespace(
                workspace_id=principal.workspace_id,
                principal_id=principal.agent_id,
                principal_type="agent",
                auth_method="workload_token",
                role="operator",
                platform_role="",
                species_privileges=False,
            )
        except WorkloadIdentityError as exc:
            # The exception message is a bounded internal identity reason
            # code. Log only that code and the normalized route; never log
            # the bearer token, DPoP proof, nonce, JWK, or request body.
            logger.warning(
                "director_workload_authorization_rejected route=%s reason_code=%s",
                path,
                _safe_workload_rejection_code(exc),
            )
            return JSONResponse({"detail": "Workload token or DPoP proof rejected"}, status_code=401)
        except (WorkloadReplayStoreUnavailable, RegistryPersistenceUnavailable, WorkloadKeyUnavailable) as exc:
            logger.warning(
                "director_workload_authorization_dependency_unavailable route=%s error_type=%s",
                path,
                type(exc).__name__,
            )
            return JSONResponse({"detail": "Workload identity dependencies are unavailable"}, status_code=503)
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        except Exception:
            return JSONResponse({"detail": "Workload authorization failed closed"}, status_code=503)
        return await call_next(request)

