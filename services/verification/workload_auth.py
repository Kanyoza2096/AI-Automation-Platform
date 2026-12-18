"""Bridge KDO's existing Ed25519/DPoP workload identity into the verifier API.

This adapter grants no authority itself. It accepts only short-lived, signed
workload tokens whose exact verification scopes are still present in the live
Agent Registry, then consumes a request-bound DPoP proof before returning the
narrow service-principal shape expected by the internal verifier router.
"""
from __future__ import annotations

from typing import Any

from fastapi import Request

from core.director_workload_identity import WorkloadIdentityError


VERIFICATION_SCOPES = frozenset({"verification:request", "verification:read"})


class DirectorVerificationWorkloadAuthenticator:
    """Authenticate one dedicated Director agent for verifier API operations.

    `expected_service_id` is the registered Director agent ID. The configured
    origin is trusted deployment configuration, never the incoming Host header.
    """

    def __init__(
        self,
        *,
        token_verifier: Any,
        grant_resolver: Any,
        dpop_verifier: Any,
        expected_service_id: str,
        expected_origin: str,
    ) -> None:
        self.token_verifier = token_verifier
        self.grant_resolver = grant_resolver
        self.dpop_verifier = dpop_verifier
        self.expected_service_id = str(expected_service_id or "").strip()
        self.expected_origin = str(expected_origin or "").strip().rstrip("/")
        if not self.expected_service_id or not self.expected_origin.startswith("https://"):
            raise ValueError("verification_workload_identity_configuration_invalid")

    async def authenticate(self, request: Request):
        from .api import VerificationCaller

        authorization = request.headers.get("authorization", "")
        scheme, _, access_token = authorization.partition(" ")
        proof = request.headers.get("dpop", "")
        if scheme.lower() != "bearer" or not access_token or not proof:
            raise WorkloadIdentityError("verification_workload_credentials_required")

        workspace_id = str(request.path_params.get("workspace_id") or "").strip()
        method = request.method.upper()
        if method == "POST":
            required_scope = "verification:request"
        elif method == "GET":
            required_scope = "verification:read"
        else:
            raise WorkloadIdentityError("verification_workload_method_not_allowed")
        if not workspace_id:
            raise WorkloadIdentityError("verification_workspace_required")

        principal = self.token_verifier.verify(access_token)
        scopes = frozenset(principal.scopes)
        if (
            principal.actor_type != "agent"
            or principal.agent_id != self.expected_service_id
            or principal.workspace_id != workspace_id
            or required_scope not in scopes
            or not scopes.issubset(VERIFICATION_SCOPES)
        ):
            raise WorkloadIdentityError("verification_workload_identity_or_scope_mismatch")

        grant = self.grant_resolver.resolve_active_grant(
            workspace_id=workspace_id,
            agent_id=principal.agent_id,
            key_thumbprint=principal.confirmation_thumbprint,
        )
        if grant is None or (
            grant.workspace_id != workspace_id
            or grant.agent_id != principal.agent_id
            or grant.session_id != principal.session_id
            or grant.environment != principal.environment
            or grant.key_thumbprint != principal.confirmation_thumbprint
            or grant.agent_status != "active"
            or grant.session_status != "active"
            or not scopes.issubset(grant.granted_scopes)
        ):
            raise WorkloadIdentityError("verification_live_registry_grant_required")

        # Build the DPoP target from a trusted configured origin and the ASGI
        # route path. Never trust Host/X-Forwarded-Host to choose the proof URI.
        raw_path = request.scope.get("raw_path")
        try:
            path = raw_path.decode("ascii") if isinstance(raw_path, bytes) else request.url.path
        except UnicodeDecodeError as exc:
            raise WorkloadIdentityError("verification_request_path_invalid") from exc
        if not path.startswith("/internal/verification/"):
            raise WorkloadIdentityError("verification_request_path_invalid")
        target_uri = self.expected_origin + path
        self.dpop_verifier.verify(
            access_token=access_token,
            principal=principal,
            proof=proof,
            method=method,
            target_uri=target_uri,
        )
        return VerificationCaller(
            service_id=principal.agent_id,
            workspace_id=workspace_id,
            scopes=tuple(sorted(scopes)),
            principal_type="service",
        )


__all__ = ["DirectorVerificationWorkloadAuthenticator", "VERIFICATION_SCOPES"]
