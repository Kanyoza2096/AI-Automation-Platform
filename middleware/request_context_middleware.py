"""
Canonical HTTP middleware:

  Authentication → RequestContext → Workspace binding

Public/health paths skip auth. Everything under /api/ requires credentials
unless explicitly allowlisted — including webhook ingress, which is
authenticated by the source secret at the handler, not by a user token.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from types import SimpleNamespace
from typing import Callable, Set

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from core.inspection_context import (
    INSPECTION_STAGE,
    InspectionRequestContext,
    clear_inspection_context,
    is_inspection_request,
    set_inspection_context,
)
from core.request_context import (
    bind_from_auth_identity_with_token,
    clear_request_context,
)
from core.workspace_context import clear_workspace_context, set_workspace_context

logger = logging.getLogger("kanyoza.middleware.request_context")


def _reset_context_tokens(tokens: list[tuple[Callable, object]]) -> None:
    """Reset ContextVars in reverse binding order, restoring any outer context."""
    while tokens:
        reset, token = tokens.pop()
        try:
            reset(token)
        except (ValueError, RuntimeError):
            # A token can only be used once; a double reset must not mask the
            # original response path.
            logger.debug("Context token already reset", exc_info=True)


# Paths that never require authentication
PUBLIC_PREFIXES: Set[str] = {
    "/health",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/favicon.ico",
    "/api/v1/status",
    "/api/v1/health",
    "/api/v1/system-health",    # ← add
    "/api/v1/guardian/status",  # ← add
}

SERVICE_AUTH_ONLY_EXACT: Set[str] = {
    # These routes authenticate the KCPG service credential in their own
    # FastAPI dependency. They deliberately do not bind a tenant workspace;
    # the exchange endpoint validates the supplied human Supabase JWT itself.
    "/api/v1/auth/exchange",
    "/api/v1/auth/workspace",
    # Session repair: KCPG resolves the canonical active workspace for a human
    # principal it has already authenticated. No browser reaches this route.
    "/api/v1/auth/workspace/resolve",
    "/api/v1/system/auth/validate",
}


PUBLIC_EXACT: Set[str] = {
    # Google redirects here without the KDO bearer token. The callback
    # validates its single-use, short-lived OAuth state and restores the
    # owner/workspace recorded by the authenticated /oauth/start request.
    # Keep this exact path public; all account and mutation routes stay gated.
    "/api/v1/email-triage/oauth/callback",
    "/",
    "/api/v1/architecture/laws",
    "/api/v1/architecture/health-model",
    "/api/v1/status",
    "/director/health",
    # Agent workload exchanges use their own registered-key/DPoP trust chain.
    # These exact endpoints must reach the Director sub-app without a human
    # API token; the workload API validates grants, proofs and scopes.
    "/director/workload/nonce",
    "/director/workload/token",
    "/director/workload/resource-nonce",
    "/director/workload/engineering/authorize",
    "/director/workload/engineering/session-renewal-nonce",
    "/director/workload/engineering/session-renewal",
}


def _is_webhook_ingress(path: str) -> bool:
    """Webhook ingress is authenticated by the source secret, not a user token.

    These paths carry `X-KDO-Webhook-Secret` and are validated inside the
    business automation ingress handler. The user-token middleware must not
    intercept them, or external systems cannot deliver events.
    """
    if path.startswith("/api/v1/business-automation/event-sources/") and path.endswith("/ingest"):
        return True
    if path.startswith("/api/v1/business-automation/lead-capture/"):
        return True
    return False


def _is_service_auth_only(path: str) -> bool:
    """Service-token-only endpoints are authenticated by route dependencies.

    They must bypass tenant context binding, not authentication: the route
    handlers retain their mandatory require_auth dependency.
    """
    return path in SERVICE_AUTH_ONLY_EXACT


KDO_MCP_TRANSPORT_PATH = "/api/v1/kdo/system-testing/mcp"
DIRECTOR_MCP_TRANSPORT_PATH = "/director/mcp"


def _is_director_mcp_transport(request: Request) -> bool:
    """Skip outer human auth only for the exact read-only Director MCP POST.

    The Director MCP adapter authenticates this request itself with a dedicated
    bearer token plus the KCPG-signed actor envelope, and resolves the workspace
    from an operator-owned allowlist. It is not a SpeciesAuth credential. There
    is no prefix or wildcard: every other method and sibling Director path keeps
    normal middleware authentication.
    """
    if str(getattr(request, "method", "") or "").upper() != "POST":
        return False
    path = str(getattr(getattr(request, "url", None), "path", "") or "")
    return path == DIRECTOR_MCP_TRANSPORT_PATH


def _is_kdo_mcp_transport(request: Request) -> bool:
    """Skip outer human auth only for the exact KDO MCP POST.

    The MCP adapter authenticates this request itself with a dedicated bearer
    token, HMAC identity envelope, nonce replay state and trusted gateway
    workspace/tenant binding; it is not a SpeciesAuth credential. There is no
    prefix or wildcard: every other method and sibling path keeps normal
    middleware authentication.
    """
    if str(getattr(request, "method", "") or "").upper() != "POST":
        return False
    path = str(getattr(getattr(request, "url", None), "path", "") or "")
    return path == KDO_MCP_TRANSPORT_PATH


def _is_director_jwks_read(request: Request) -> bool:
    """Allow only GET of the public signing-key document without human auth.

    The response contains the public Ed25519 verification key only. Token
    issuance, key enrollment, session renewal and all other workload routes
    retain their existing authentication and DPoP controls.
    """
    return (
        str(getattr(request, "method", "") or "").upper() == "GET"
        and str(getattr(getattr(request, "url", None), "path", "") or "")
        == "/director/workload/jwks"
    )


def _is_director_session_renewal_transport(request: Request) -> bool:
    """Allow only the exact machine-authenticated Director renewal POSTs.

    The mounted Director handlers independently validate the registered key,
    workspace/grants and DPoP proof. This bypasses only the outer human-token
    middleware; it does not make the renewal handlers unauthenticated.
    """
    if str(getattr(request, "method", "") or "").upper() != "POST":
        return False
    path = str(getattr(getattr(request, "url", None), "path", "") or "")
    return path in {
        "/director/workload/session-renewal-nonce",
        "/director/workload/session-renewal",
    }


def _is_director_dpop_workload_request(request: Request) -> bool:
    """Let only exact DPoP advisory lifecycle routes reach the Director verifier.

    This bypasses the outer human-token middleware only. The mounted Director
    sub-app still verifies the short-lived token, live workspace grant, scope,
    canonical DPoP target, signature, nonce and replay state before the route.
    """
    import re

    if str(getattr(request, "method", "") or "").upper() != "POST":
        return False
    path = str(getattr(getattr(request, "url", None), "path", "") or "")
    if not re.fullmatch(
        r"/director/missions/[^/]{1,128}/orchestration/(?:swarm/assess|worker-wave|advisory/finalize|publish/handoff)",
        path,
    ):
        return False
    headers = getattr(request, "headers", {}) or {}
    authorization = str(headers.get("authorization", "") or "")
    scheme, _, token = authorization.partition(" ")
    token = token.strip()
    proof = str(headers.get("dpop", "") or "").strip()
    return (
        scheme.lower() == "dpop"
        and token.count(".") == 2
        and not any(character.isspace() for character in token)
        and bool(proof)
    )

def _is_website_connector_ingress(path: str) -> bool:
    """Only the integration event-ingress route uses connector-purpose auth.

    The route dependency validates the persisted website_connector token and
    its exact integration constraint. All sibling management routes retain
    ordinary human/workspace authentication.
    """
    import re
    return bool(re.fullmatch(r"/api/v1/website-integrations/[^/]+/events", path))


def _is_public(path: str) -> bool:
    if _is_webhook_ingress(path) or _is_website_connector_ingress(path):
        return True
    if path in PUBLIC_EXACT:
        return True
    for prefix in PUBLIC_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def _resolve_supabase_client(container):
    """Resolve Supabase client from container or direct import."""
    try:
        from services.supabase import supabase_service
        client = supabase_service.client if supabase_service else None
        if client is None:
            client = getattr(supabase_service, "service_client", None)
        return client
    except Exception:
        pass

    try:
        return getattr(getattr(container, "supabase_service", None), "client", None)
    except Exception:
        return None


class RequestContextMiddleware(BaseHTTPMiddleware):
    """
    Species Law: every non-public request gets AuthIdentity → RequestContext.
    Client X-Workspace-ID is only honored for species operators.
    """

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        path = request.url.path
        correlation_id = (
            request.headers.get("X-Correlation-ID")
            or request.headers.get("x-correlation-id")
            or str(uuid.uuid4())
        )
        request.state.correlation_id = correlation_id

        if (
            request.method == "OPTIONS"
            or _is_public(path)
            or _is_service_auth_only(path)
            or _is_kdo_mcp_transport(request)
            or _is_director_mcp_transport(request)
            or _is_director_jwks_read(request)
            or _is_director_session_renewal_transport(request)
            or _is_director_dpop_workload_request(request)
        ):
            response = await call_next(request)
            response.headers["X-Correlation-ID"] = correlation_id
            return response

        if not (
            path.startswith("/api/")
            or path.startswith("/director")
            or path.startswith("/plugins/")
        ):
            response = await call_next(request)
            response.headers["X-Correlation-ID"] = correlation_id
            return response

        context_tokens: list[tuple[Callable, object]] = []
        try:
            identity = self._authenticate(request)
            if not identity.valid:
                return JSONResponse(
                    status_code=401,
                    content={"detail": identity.error or "Authentication required"},
                    headers={"X-Correlation-ID": correlation_id},
                )

            client_ws = (
                request.headers.get("X-Workspace-ID")
                or request.headers.get("x-workspace-id")
                or ""
            ).strip()
            ctx, request_ctx_token = bind_from_auth_identity_with_token(
                identity, correlation_id=correlation_id
            )
            context_tokens.append((clear_request_context, request_ctx_token))
            container = getattr(request.app.state, "container", None)
            # ✅ FIX: Use helper to resolve Supabase client
            supabase_client = _resolve_supabase_client(container)

            if identity.is_species:
                if client_ws:
                    if len(client_ws) > 128 or any(c in client_ws for c in (" ", "\n", "\r")):
                        return JSONResponse(
                            status_code=400,
                            content={"detail": "Invalid X-Workspace-ID"},
                            headers={"X-Correlation-ID": correlation_id},
                        )
                    effective_ws = client_ws
                else:
                    # A species credential without an explicit tenant selector is
                    # operating at platform scope, not impersonating a default tenant.
                    effective_ws = "platform"

                if client_ws:
                    from core.species_auth import validate_species_workspace

                    # A privileged tenant selector must still be validated against
                    # the authoritative workspace registry before it is bound.
                    if supabase_client is None:
                        logger.error("Supabase client unavailable — refusing species workspace selection: %s", effective_ws)
                        return JSONResponse(
                            status_code=503,
                            content={"detail": "Workspace authorization service unavailable"},
                            headers={"X-Correlation-ID": correlation_id},
                        )
                    workspace_is_valid = await asyncio.to_thread(
                        validate_species_workspace, effective_ws, supabase_client
                    )
                    if not workspace_is_valid:
                        return JSONResponse(
                            status_code=403,
                            content={"detail": "Selected workspace does not exist or is not active"},
                            headers={"X-Correlation-ID": correlation_id},
                        )

                from core.request_context import RequestContext, set_request_context as _set

                ctx = RequestContext(
                    principal_id=ctx.principal_id,
                    workspace_id=str(effective_ws),
                    role=ctx.role,
                    permissions=ctx.permissions,
                    species_privileges=True,
                    auth_method=ctx.auth_method,
                    correlation_id=correlation_id,
                    brand_id=ctx.brand_id,
                    user_email=ctx.user_email,
                )
                species_ctx_token = _set(ctx)
                context_tokens.append((clear_request_context, species_ctx_token))
            elif client_ws and not identity.is_species:
                if client_ws != str(ctx.workspace_id or ""):
                    logger.warning(
                        "Ignoring client X-Workspace-ID for non-species principal "
                        "header=%s bound=%s",
                        client_ws[:64],
                        ctx.workspace_id,
                    )

            if not (ctx.workspace_id or "").strip() and not identity.is_species:
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": "No workspace bound to credentials. "
                        "Membership required; X-Workspace-ID is not authority."
                    },
                    headers={"X-Correlation-ID": correlation_id},
                )

            bound_ws = (ctx.workspace_id or "").strip() or "platform"
            workspace_ctx_token = set_workspace_context(
                workspace_id=bound_ws,
                is_species=bool(identity.is_species),
                auth_method=getattr(identity, "method", "") or "",
            )
            context_tokens.append((clear_workspace_context, workspace_ctx_token))

            try:
                from api.support import auth_workspace_id_var
                auth_ws_token = auth_workspace_id_var.set(bound_ws)
                context_tokens.append((auth_workspace_id_var.reset, auth_ws_token))
            except Exception:
                pass

            request.state.auth_identity = identity
            request.state.request_context = ctx
            request.state.workspace_id = bound_ws

            # Phase 37.14 — lifecycle truth: an authenticated workspace must
            # have a started organism runtime before downstream health/status
            # routes report its state.  Creation alone is not "alive".
            #
            # Stage 1 inspection exception: only dedicated GET inspection
            # requests skip this start. Authentication, identity binding,
            # workspace validation, RequestContext creation and tenant
            # isolation above are unchanged. The skip is recorded explicitly
            # so it cannot be confused with an alive or failed runtime.
            try:
                if identity.is_species and bound_ws == "platform":
                    # Platform operators do not own a tenant organism. A tenant
                    # organism starts only after an explicit, DB-validated selector.
                    request.state.organism_lifecycle = "PLATFORM"
                elif is_inspection_request(request):
                    request.state.organism_lifecycle = "INSPECTION_SKIPPED"
                    request.state.inspection_request = True
                    inspection_ctx_token = set_inspection_context(
                        InspectionRequestContext(
                            path=request.url.path,
                            method=request.method,
                            workspace_id=bound_ws,
                            principal_id=str(ctx.principal_id),
                            correlation_id=correlation_id,
                            stage=INSPECTION_STAGE,
                        )
                    )
                    context_tokens.append(
                        (clear_inspection_context, inspection_ctx_token)
                    )
                else:
                    from core.organism import organism_registry
                    await organism_registry.ensure_started(bound_ws)
                    request.state.organism_lifecycle = "ALIVE"
            except Exception as exc:
                # Fail closed for lifecycle reporting without turning every
                # authenticated request into a 500.  The vitals endpoint will
                # expose the unobservable condition explicitly.
                logger.warning(
                    "Organism lifecycle start unavailable workspace=%s error=%s",
                    bound_ws,
                    type(exc).__name__,
                )
                request.state.organism_lifecycle = "UNOBSERVABLE"

            response = await call_next(request)

            response.headers["X-Correlation-ID"] = correlation_id
            response.headers["X-Workspace-ID"] = bound_ws
            return response

        except Exception as exc:
            logger.exception("RequestContext middleware failure")
            return JSONResponse(
                status_code=500,
                content={"detail": "Authentication pipeline failure"},
                headers={"X-Correlation-ID": correlation_id},
            )
        finally:
            _reset_context_tokens(context_tokens)

    def _authenticate(self, request: Request):
        """Authenticate request and return identity object with attribute access."""
        from core.species_auth import SpeciesAuth, extract_token_from_request

        bearer_token, api_key_header = extract_token_from_request(request)
        container = getattr(request.app.state, "container", None)
        # ✅ FIX: Use helper to resolve Supabase client
        supabase_client = _resolve_supabase_client(container)
        key_store = getattr(request.app.state, "key_store", None)

        result = SpeciesAuth().validate(
            bearer_token=bearer_token or "",
            api_key_header=api_key_header or "",
            supabase_client=supabase_client,
            key_store=key_store,
        )

        if isinstance(result, dict):
            result["valid"] = bool(result.get("valid", False))
            result["is_species"] = bool(result.get("is_species", False))
            return SimpleNamespace(**result)

        if not hasattr(result, "valid"):
            return SimpleNamespace(
                valid=False,
                error="Invalid auth response",
                is_species=False,
                method="",
                principal_id=None,
                role=None,
                permissions=[],
                brand_id=None,
                user_email=None,
            )

        return result
