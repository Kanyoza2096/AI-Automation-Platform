"""Ed25519 DPoP client for the dedicated Engineering Worker.

The private key is supplied only as a Render secret. The Agent Registry stores
its public JWK; the worker obtains short-lived DPoP-bound access tokens and
rechecks its live capability before each protected Engineering action.
"""
from __future__ import annotations

import base64
import json
import os
import hashlib
import secrets
import threading
import time
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


def _b64u(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


class EngineeringWorkloadAuthenticationError(RuntimeError):
    """The worker could not prove its registered machine identity."""


class EngineeringWorkerWorkloadClient:
    """Obtain DPoP tokens and ask the KDO boundary to authorize one build action."""

    def __init__(
        self,
        *,
        origin: str,
        workspace_id: str,
        agent_id: str,
        worker_id: str,
        private_key_b64: str,
        timeout_seconds: float = 8.0,
        clock=time.time,
    ):
        parsed = urlsplit(str(origin or "").strip())
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or parsed.username is not None or parsed.password is not None
        ):
            raise EngineeringWorkloadAuthenticationError("workload_https_origin_required")
        self.origin = f"https://{parsed.netloc}"
        self.workspace_id = str(workspace_id or "").strip()
        self.agent_id = str(agent_id or "").strip()
        self.worker_id = str(worker_id or "").strip()
        if not all((self.workspace_id, self.agent_id, self.worker_id)):
            raise EngineeringWorkloadAuthenticationError("registered_worker_identity_required")
        try:
            raw = base64.urlsafe_b64decode(
                str(private_key_b64).strip() + "=" * ((4 - len(str(private_key_b64).strip()) % 4) % 4)
            )
            if len(raw) != 32:
                raise ValueError("Ed25519 seed must be 32 bytes")
            self.private_key = Ed25519PrivateKey.from_private_bytes(raw)
        except Exception as exc:
            raise EngineeringWorkloadAuthenticationError("engineering_workload_private_key_invalid") from exc
        public_bytes = self.private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.public_jwk = {"kty": "OKP", "crv": "Ed25519", "x": _b64u(public_bytes)}
        self.timeout_seconds = max(1.0, min(float(timeout_seconds), 15.0))
        self.clock = clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._token_expires_at = 0

    def _post(self, path: str, body: Mapping[str, Any], *, authorization: str | None = None,
              proof: str | None = None) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if authorization:
            headers["Authorization"] = authorization
        if proof:
            headers["DPoP"] = proof
        request = Request(
            self.origin + path,
            data=json.dumps(dict(body), separators=(",", ":")).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read(65536).decode("utf-8"))
        except HTTPError as exc:
            # Extract only a tiny allowlist of server rejection reasons. Never
            # surface arbitrary response bodies, identifiers, or request data.
            safe_detail = ""
            try:
                payload = json.loads(exc.read(2048).decode("utf-8"))
                detail = payload.get("detail") if isinstance(payload, dict) else None
                safe_detail = {
                    "No active registered workload grant": "no_active_registered_workload_grant",
                    "Registered workload session belongs to a different environment": "workload_environment_mismatch",
                    "Workload token has been revoked or narrowed by current registry policy": "workload_token_registry_mismatch",
                    "Workload token lacks a supported resource scope": "workload_token_scope_not_supported",
                    "Workload token lacks the required Director scope": "workload_token_scope_not_granted",
                    "This Director route is not available to workload principals": "workload_route_not_allowed",
                    "Workload token rejected": "workload_token_rejected",
                    "Workload token or DPoP proof rejected": "workload_token_or_dpop_proof_rejected",
                    "DPoP proof is required": "dpop_proof_required",
                }.get(detail, "")
            except Exception:
                pass
            suffix = f":{safe_detail}" if safe_detail else ""
            raise EngineeringWorkloadAuthenticationError(
                f"workload_endpoint_rejected:{path}:{exc.code}{suffix}"
            ) from exc
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            detail = type(reason).__name__
            errno = getattr(reason, "errno", None)
            if isinstance(errno, int):
                detail += f":errno_{errno}"
            raise EngineeringWorkloadAuthenticationError(
                f"workload_endpoint_unavailable:{path}:{detail}"
            ) from exc
        if not isinstance(payload, dict):
            raise EngineeringWorkloadAuthenticationError("invalid_workload_endpoint_response")
        return payload

    def _proof(self, *, method: str, uri: str, nonce: str, access_token: str | None = None) -> str:
        header = {"typ": "dpop+jwt", "alg": "EdDSA", "jwk": self.public_jwk}
        claims = {
            "htm": method.upper(),
            "htu": uri,
            "iat": int(self.clock()),
            "jti": secrets.token_urlsafe(24),
            "nonce": nonce,
        }
        if access_token is not None:
            claims["ath"] = _b64u(hashlib.sha256(access_token.encode("ascii")).digest())
        left = _b64u(json.dumps(header, sort_keys=True, separators=(",", ":")).encode())
        right = _b64u(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode())
        signing_input = f"{left}.{right}".encode("ascii")
        return f"{left}.{right}.{_b64u(self.private_key.sign(signing_input))}"

    def _renew_session(self) -> None:
        """Recover an expired session only after proving the existing registered key."""
        identity = {
            "workspace_id": self.workspace_id,
            "agent_id": self.agent_id,
            "worker_id": self.worker_id,
            "public_jwk": self.public_jwk,
        }
        challenge = self._post(
            "/director/workload/engineering/session-renewal-nonce", identity
        )
        renewal_uri = str(challenge.get("renewal_endpoint_uri") or "")
        parsed = urlsplit(renewal_uri)
        if (
            parsed.scheme != "https"
            or parsed.netloc != urlsplit(self.origin).netloc
            or parsed.path != "/director/workload/engineering/session-renewal"
            or parsed.query or parsed.fragment
            or challenge.get("purpose") != "session_renewal"
        ):
            raise EngineeringWorkloadAuthenticationError("untrusted_engineering_session_renewal_endpoint")
        proof = self._proof(
            method="POST", uri=renewal_uri, nonce=str(challenge.get("nonce") or "")
        )
        result = self._post(
            "/director/workload/engineering/session-renewal",
            {
                **identity,
                "possession_proof": proof,
                "session_ttl_seconds": int(challenge.get("session_ttl_seconds") or 28800),
            },
        )
        if (
            result.get("status") != "active"
            or result.get("agent_id") != self.agent_id
            or result.get("worker_id") != self.worker_id
            or result.get("workspace_id") != self.workspace_id
            or result.get("scope") != ["engineering:execute_build"]
            or result.get("authority_added") is not False
        ):
            raise EngineeringWorkloadAuthenticationError("invalid_engineering_session_renewal_response")

    def _access_token(self) -> str:
        with self._lock:
            if self._token and self._token_expires_at > int(self.clock()) + 15:
                return self._token
            identity = {
                "workspace_id": self.workspace_id,
                "agent_id": self.agent_id,
                "public_jwk": self.public_jwk,
            }
            try:
                nonce = self._post("/director/workload/nonce", identity)
            except EngineeringWorkloadAuthenticationError as exc:
                if not str(exc).endswith(":no_active_registered_workload_grant"):
                    raise
                self._renew_session()
                # Exactly one retry: renewal failures or a second rejection fail closed.
                nonce = self._post("/director/workload/nonce", identity)
            token_uri = str(nonce.get("token_endpoint_uri") or "")
            parsed = urlsplit(token_uri)
            if (
                parsed.scheme != "https" or parsed.netloc != urlsplit(self.origin).netloc
                or parsed.path != "/director/workload/token" or parsed.query or parsed.fragment
            ):
                raise EngineeringWorkloadAuthenticationError("untrusted_workload_token_endpoint")
            proof = self._proof(method="POST", uri=token_uri, nonce=str(nonce.get("nonce") or ""))
            token_payload = self._post(
                "/director/workload/token",
                {
                    **identity,
                    "requested_scopes": ["engineering:execute_build"],
                    "possession_proof": proof,
                },
            )
            token = str(token_payload.get("access_token") or "")
            expires = int(token_payload.get("expires_in") or 0)
            if token_payload.get("token_type") != "DPoP" or not token or expires < 1:
                raise EngineeringWorkloadAuthenticationError("invalid_workload_token_response")
            self._token = token
            self._token_expires_at = int(self.clock()) + expires
            return token

    def authorize(self, *, actor_id: str, action: str, tenant_id: str, workspace_id: str) -> bool:
        if (
            actor_id != self.agent_id or action != "execute_build"
            or tenant_id != self.workspace_id or workspace_id != self.workspace_id
        ):
            return False
        token = self._access_token()
        try:
            nonce = self._post(
                "/director/workload/resource-nonce", {},
                authorization="DPoP " + token,
            )
        except EngineeringWorkloadAuthenticationError as exc:
            if not str(exc).endswith(":no_active_registered_workload_grant"):
                raise
            # The token may have been cached just before the session expired
            # (for example, after a sleeping worker resumed). Discard it and
            # let the single bounded issuance path renew the session once.
            self._token = None
            self._token_expires_at = 0
            token = self._access_token()
            nonce = self._post(
                "/director/workload/resource-nonce", {},
                authorization="DPoP " + token,
            )
        proof = self._proof(
            method="POST",
            uri=self.origin + "/director/workload/engineering/authorize",
            nonce=str(nonce.get("nonce") or ""),
            access_token=token,
        )
        receipt = self._post(
            "/director/workload/engineering/authorize",
            {
                "worker_id": self.worker_id,
                "action": action,
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
            },
            authorization="DPoP " + token,
            proof=proof,
        )
        return (
            receipt.get("authorized") is True
            and receipt.get("agent_id") == self.agent_id
            and receipt.get("worker_id") == self.worker_id
            and receipt.get("workspace_id") == self.workspace_id
            and receipt.get("action") == "execute_build"
        )


__all__ = [
    "EngineeringWorkloadAuthenticationError",
    "EngineeringWorkerWorkloadClient",
]
