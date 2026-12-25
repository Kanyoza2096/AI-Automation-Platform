"""Director-side client for the isolated native verification API.

Credentials are injected from the Director's dedicated workload identity
composition. This client never creates or stores signing keys. The credential
provider must return a fresh short-lived Bearer token and matching DPoP proof
for the exact method and URL, bound to the Director workload session.
"""
from __future__ import annotations

import asyncio
import inspect
import threading
from typing import Any, Mapping, Protocol
from urllib.parse import quote

from services.director.evidence_verification import (
    VerificationAuthority,
    VerificationContractError,
    VerificationRecord,
)

VERIFICATION_SCOPES = frozenset({"verification:request", "verification:read"})


class VerificationClientError(RuntimeError):
    """Sanitized verifier transport, authentication, or contract failure."""


class VerificationCredentialProvider(Protocol):
    async def headers(
        self, *, method: str, url: str, workspace_id: str,
        scopes: tuple[str, ...],
    ) -> Mapping[str, str]: ...


class DirectorWorkloadVerificationCredentialProvider:
    """Reuse the Director's renewable workload session for verifier-only scopes."""

    def __init__(self, *, client_factory: Any = None) -> None:
        self._client_factory = client_factory
        self._clients: dict[str, Any] = {}
        self._lock = threading.Lock()

    def _client_for_workspace(self, workspace_id: str):
        workspace = str(workspace_id or "").strip()
        if not workspace:
            raise VerificationClientError("verification_workspace_required")
        with self._lock:
            client = self._clients.get(workspace)
            if client is None:
                factory = self._client_factory
                if factory is None:
                    from services.director_workload_identity_client import DirectorWorkloadClient
                    factory = DirectorWorkloadClient.from_environment
                client = factory(workspace_id=workspace)
                self._clients[workspace] = client
            return client

    async def headers(
        self, *, method: str, url: str, workspace_id: str,
        scopes: tuple[str, ...],
    ) -> Mapping[str, str]:
        if len(scopes) != 1 or scopes[0] not in VERIFICATION_SCOPES:
            raise VerificationClientError("verification_scope_invalid")
        client = self._client_for_workspace(workspace_id)
        try:
            return await asyncio.to_thread(
                client.verification_headers,
                method=method,
                url=url,
                workspace_id=workspace_id,
                scope=scopes[0],
            )
        except Exception as exc:
            raise VerificationClientError("verification_credentials_unavailable") from exc


class DirectorNativeVerificationClient:
    """Call the verifier using a short-lived DPoP-bound Director identity.

    The HTTP client and credential provider are explicit dependencies. No
    fallback credentials, caller-provided evidence, or alternate origin are
    accepted. Only the two verification scopes can be requested.
    """

    def __init__(
        self,
        *,
        base_url: str,
        credential_provider: VerificationCredentialProvider,
        authority: VerificationAuthority,
        expected_verifier_id: str,
        http_client: Any = None,
        timeout_seconds: float = 8.0,
    ) -> None:
        from urllib.parse import urlsplit

        origin = str(base_url or "").rstrip("/")
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "https" or not parsed.netloc
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
        ):
            raise ValueError("verification_client_https_origin_required")
        if not expected_verifier_id or len(expected_verifier_id) > 128:
            raise ValueError("verification_client_verifier_id_required")
        if not 0.1 <= float(timeout_seconds) <= 30:
            raise ValueError("verification_client_timeout_out_of_range")
        if credential_provider is None or authority is None:
            raise ValueError("verification_client_trust_dependencies_required")
        self.base_url = origin
        self.credentials = credential_provider
        self.authority = authority
        self.expected_verifier_id = expected_verifier_id
        self.timeout_seconds = float(timeout_seconds)
        self._http = http_client

    async def _request(
        self, *, method: str, path: str, workspace_id: str,
        required_scope: str, json_body: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> Mapping[str, Any] | None:
        url = self.base_url + path
        try:
            headers = self.credentials.headers(
                method=method, url=url, workspace_id=workspace_id,
                scopes=(required_scope,),
            )
            if inspect.isawaitable(headers):
                headers = await headers
            if not isinstance(headers, Mapping):
                raise VerificationClientError("verification_credentials_unavailable")
            safe_headers = {str(k): str(v) for k, v in headers.items()}
            if idempotency_key:
                safe_headers["Idempotency-Key"] = idempotency_key
            if not safe_headers.get("Authorization", safe_headers.get("authorization", "")).lower().startswith("bearer "):
                raise VerificationClientError("verification_credentials_unavailable")
            if not safe_headers.get("DPoP", safe_headers.get("dpop", "")):
                raise VerificationClientError("verification_credentials_unavailable")
            if self._http is None:
                import httpx
                async with httpx.AsyncClient(timeout=self.timeout_seconds, follow_redirects=False) as client:
                    response = await client.request(
                        method, url, headers=safe_headers, json=json_body,
                        timeout=self.timeout_seconds,
                    )
            else:
                response = await self._http.request(
                    method, url, headers=safe_headers, json=json_body,
                    timeout=self.timeout_seconds,
                )
            status = int(response.status_code)
            if status == 404 and method == "GET":
                return None
            if status not in ((201,) if method == "POST" else (200,)):
                raise VerificationClientError(
                    "verification_service_unavailable"
                    if status >= 500 else "verification_request_rejected"
                )
            value = response.json()
            if not isinstance(value, Mapping):
                raise VerificationClientError("verification_response_invalid")
            return value
        except VerificationClientError:
            raise
        except Exception as exc:
            # Do not include URLs, headers, response bodies, tokens, or key data.
            raise VerificationClientError("verification_service_unavailable") from exc

    def _trusted_record(
        self, value: Mapping[str, Any], *, workspace_id: str,
        mission_id: str, task_id: str, verification_id: str,
    ) -> VerificationRecord:
        try:
            record = VerificationRecord.from_mapping(value)
            if (
                record.workspace_id != workspace_id
                or record.mission_id != mission_id
                or record.task_id != task_id
                or record.verification_id != verification_id
                or record.verifier_id != self.expected_verifier_id
                or record.signer_key_id != self.expected_verifier_id
                or record.independent is not True
                or not record.producer_id
                or record.producer_id == record.verifier_id
                or not self.authority.verify_signature(record)
            ):
                raise VerificationClientError("verification_record_untrusted")
            return record
        except Exception as exc:
            raise VerificationClientError("verification_record_untrusted") from exc

    async def request_verification(
        self, *, workspace_id: str, mission_id: str, task_id: str,
        verification_id: str,
    ) -> VerificationRecord:
        ids = (workspace_id, mission_id, task_id, verification_id)
        if any(not isinstance(x, str) or not x.strip() or len(x) > 160 for x in ids):
            raise ValueError("verification_request_identifiers_invalid")
        path = (
            f"/internal/verification/workspaces/{quote(workspace_id, safe='')}"
            f"/missions/{quote(mission_id, safe='')}/tasks/{quote(task_id, safe='')}"
        )
        value = await self._request(
            method="POST", path=path, workspace_id=workspace_id,
            required_scope="verification:request",
            json_body={"verification_id": verification_id},
            idempotency_key=verification_id,
        )
        assert value is not None
        return self._trusted_record(
            value, workspace_id=workspace_id, mission_id=mission_id,
            task_id=task_id, verification_id=verification_id,
        )

    async def get_verification(
        self, *, workspace_id: str, mission_id: str, task_id: str,
        verification_id: str,
    ) -> VerificationRecord | None:
        ids = (workspace_id, mission_id, task_id, verification_id)
        if any(not isinstance(x, str) or not x.strip() or len(x) > 160 for x in ids):
            raise ValueError("verification_request_identifiers_invalid")
        path = (
            f"/internal/verification/workspaces/{quote(workspace_id, safe='')}"
            f"/missions/{quote(mission_id, safe='')}/tasks/{quote(task_id, safe='')}"
            f"/{quote(verification_id, safe='')}"
        )
        value = await self._request(
            method="GET", path=path, workspace_id=workspace_id,
            required_scope="verification:read",
        )
        if value is None:
            return None
        return self._trusted_record(
            value, workspace_id=workspace_id, mission_id=mission_id,
            task_id=task_id, verification_id=verification_id,
        )


def build_in_process_native_verification_client(
    app: Any,
    *,
    verification_components: Any,
    base_url: str,
    authority: VerificationAuthority | None = None,
    credential_provider: VerificationCredentialProvider | None = None,
    timeout_seconds: float = 30.0,
) -> tuple[VerificationAuthority, DirectorNativeVerificationClient]:
    """Build Director trust from the in-process verifier's public key.

    The verifier private key remains inside its server-side signing component.
    Only the derived raw Ed25519 public key is given to VerificationAuthority.
    The ASGI client preserves the configured public HTTPS origin for DPoP while
    avoiding a network round-trip through the same application.
    """
    signing_key = getattr(verification_components, "signing_key", None)
    verifier_id = str(getattr(signing_key, "verifier_id", "") or "").strip()
    public_key = getattr(signing_key, "public_key_b64url", None)
    if not verifier_id or not callable(public_key):
        raise ValueError("in_process_verifier_signing_identity_unavailable")
    trusted_authority = authority or VerificationAuthority(
        trusted_verifiers={verifier_id: public_key()}
    )
    if verifier_id not in set(trusted_authority.trusted_verifier_ids):
        raise ValueError("in_process_verifier_not_in_director_trust_set")
    from services.verification.integration import in_process_verification_client

    http_client = in_process_verification_client(
        app, base_url=base_url, timeout=timeout_seconds
    )
    client = DirectorNativeVerificationClient(
        base_url=base_url,
        credential_provider=credential_provider or DirectorWorkloadVerificationCredentialProvider(),
        authority=trusted_authority,
        expected_verifier_id=verifier_id,
        http_client=http_client,
        timeout_seconds=timeout_seconds,
    )
    return trusted_authority, client


__all__ = [
    "DirectorNativeVerificationClient",
    "build_in_process_native_verification_client",
    "DirectorWorkloadVerificationCredentialProvider",
    "VerificationClientError",
    "VerificationCredentialProvider",
    "VERIFICATION_SCOPES",
]
