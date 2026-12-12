"""In-process KDO Director workload client for bounded advisory swarm dispatch.

The client runs inside the existing KDO backend process. Its Ed25519 proof
private key is supplied as a restricted runtime secret; only the matching
public JWK is registered in the Agent Registry. It never uses a human token,
generic service bearer, or publishing capability.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import re
import secrets
import threading
import time
from typing import Any, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


class DirectorWorkloadDispatchError(RuntimeError):
    """The Director could not authenticate or dispatch its bounded swarm work."""


def _b64u(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


class DirectorWorkloadClient:
    """Obtain short-lived DPoP tokens and invoke only the advisory swarm routes."""

    MAX_WAVE_AGENTS = 4

    def __init__(
        self,
        *,
        origin: str,
        workspace_id: str,
        agent_id: str,
        private_key_b64: str,
        transport_origin: str | None = None,
        timeout_seconds: float = 135.0,
        clock=time.time,
    ) -> None:
        parsed = urlsplit(str(origin or "").strip())
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or parsed.username is not None or parsed.password is not None
        ):
            raise DirectorWorkloadDispatchError("director_workload_https_origin_required")
        self.origin = f"https://{parsed.netloc}"
        # Keep the externally visible origin for DPoP htu binding. The
        # optional transport origin only changes the socket destination and
        # is restricted to loopback HTTP, for same-process service calls.
        transport = str(transport_origin or "").strip()
        if transport:
            local = urlsplit(transport)
            try:
                is_loopback = (
                    local.hostname == "localhost"
                    or (
                        local.hostname is not None
                        and ipaddress.ip_address(local.hostname).is_loopback
                    )
                )
            except ValueError:
                is_loopback = False
            if (
                local.scheme != "http" or not is_loopback
                or local.path not in ("", "/") or local.query or local.fragment
                or local.username is not None or local.password is not None
            ):
                raise DirectorWorkloadDispatchError(
                    "director_workload_loopback_transport_origin_required"
                )
            self.transport_origin = f"http://{local.netloc}"
        else:
            self.transport_origin = self.origin
        self.workspace_id = str(workspace_id or "").strip()
        self.agent_id = str(agent_id or "").strip()
        if not self.workspace_id or not self.agent_id:
            raise DirectorWorkloadDispatchError("director_workload_identity_configuration_required")
        encoded = str(private_key_b64 or "").strip()
        try:
            raw = base64.b64decode(
                encoded.encode("ascii") + b"=" * ((4 - len(encoded) % 4) % 4),
                altchars=b"-_",
                validate=True,
            )
            if len(raw) != 32:
                raise ValueError("Ed25519 seed must be 32 bytes")
            self.private_key = Ed25519PrivateKey.from_private_bytes(raw)
        except Exception as exc:
            raise DirectorWorkloadDispatchError("director_workload_proof_key_invalid") from exc
        public_bytes = self.private_key.public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw
        )
        self.public_jwk = {
            "kty": "OKP",
            "crv": "Ed25519",
            "x": _b64u(public_bytes),
        }
        self.timeout_seconds = max(2.0, min(float(timeout_seconds), 150.0))
        self.clock = clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._token_expires_at = 0

    @classmethod
    def from_environment(cls, *, workspace_id: str) -> "DirectorWorkloadClient":
        return cls(
            origin=os.getenv("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN", ""),
            workspace_id=workspace_id,
            agent_id=os.getenv("KDO_DIRECTOR_WORKLOAD_AGENT_ID", ""),
            private_key_b64=os.getenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", ""),
            transport_origin=os.getenv("KDO_DIRECTOR_WORKLOAD_TRANSPORT_ORIGIN", ""),
        )

    def _post(
        self,
        path: str,
        body: Mapping[str, Any],
        *,
        authorization: str | None = None,
        proof: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if authorization:
            headers["Authorization"] = authorization
        if proof:
            headers["DPoP"] = proof
        request = Request(
            self.transport_origin + path,
            data=json.dumps(dict(body), separators=(",", ":")).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read(65536).decode("utf-8"))
        except HTTPError as exc:
            status = int(exc.code)
            safe_code = "request_rejected"
            raw_body = b""
            try:
                raw_body = exc.read(2048)
                body_data = json.loads(raw_body.decode("utf-8"))
                if isinstance(body_data, dict):
                    detail = body_data.get("detail")
                    safe_code = {
                        "No active registered workload grant": "no_active_registered_workload_grant",
                        "Workload token rejected": "workload_token_rejected",
                        "Workload token or DPoP proof rejected": "workload_token_or_dpop_proof_rejected",
                        "This Director route is not available to workload principals": "workload_route_not_allowed",
                        "Workload identity dependencies are unavailable": "workload_dependencies_unavailable",
                        "A verified advisory swarm workload grant is required": "workload_scope_not_granted",
                        "Restricted workload registry is unavailable": "workload_registry_unavailable",
                        "Live workload grant verification is unavailable": "workload_grant_verification_unavailable",
                        "Director workload identity is not configured or available": "workload_runtime_unavailable",
                        "Workload proof nonce service is unavailable": "workload_nonce_service_unavailable",
                        "Director workload issuer dependency is unavailable": "workload_issuer_dependency_unavailable",
                        "Director workload issuer returned an unverifiable token": "workload_issuer_token_unverifiable",
                        "Director workload token issuance failed closed": "workload_token_issuance_failed",
                        "Workload credential or possession proof was rejected": "workload_credential_or_proof_rejected",
                    }.get(detail, safe_code)

                    # Some platform/middleware 503 responses use top-level
                    # status/code fields rather than FastAPI detail.
                    # Surface only a short machine-readable identifier;
                    # never log arbitrary response text or response bodies.
                    for field in ("error_code", "code", "status", "error"):
                        candidate = body_data.get(field)
                        if (
                            safe_code == "request_rejected"
                            and isinstance(candidate, str)
                            and re.fullmatch(r"[a-z][a-z0-9_]{1,79}", candidate)
                        ):
                            safe_code = candidate
                            break
                    if (
                        safe_code == "request_rejected"
                        and isinstance(detail, str)
                        and re.fullmatch(r"[a-z][a-z0-9_]{1,79}", detail)
                    ):
                        safe_code = detail
            except (UnicodeDecodeError, json.JSONDecodeError):
                # Render/proxy failures may return HTML or plain text rather
                # than the JSON contract used by the Director API. Classify
                # only the response shape, never its contents.
                lowered = raw_body.lstrip().lower()
                if not raw_body:
                    safe_code = "empty_response_body"
                elif lowered.startswith(b"<!doctype html") or b"<html" in lowered[:512]:
                    safe_code = "non_json_html_response"
                else:
                    safe_code = "non_json_response"
            except Exception:
                pass
            raise DirectorWorkloadDispatchError(
                f"director_workload_http_rejected:{path}:{status}:{safe_code}"
            ) from exc
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            raise DirectorWorkloadDispatchError(
                f"director_workload_endpoint_unavailable:{path}:{type(reason).__name__}"
            ) from exc
        if not isinstance(payload, dict):
            raise DirectorWorkloadDispatchError("director_workload_invalid_endpoint_response")
        return payload

    def _proof(
        self,
        *,
        method: str,
        uri: str,
        nonce: str,
        access_token: str | None = None,
    ) -> str:
        header = {"typ": "dpop+jwt", "alg": "EdDSA", "jwk": self.public_jwk}
        claims: dict[str, Any] = {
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

    def _access_token(self) -> str:
        with self._lock:
            if self._token and self._token_expires_at > int(self.clock()) + 15:
                return self._token
            identity = {
                "workspace_id": self.workspace_id,
                "agent_id": self.agent_id,
                "public_jwk": self.public_jwk,
            }
            challenge = self._post("/director/workload/nonce", identity)
            token_uri = str(challenge.get("token_endpoint_uri") or "")
            parsed = urlsplit(token_uri)
            if (
                parsed.scheme != "https"
                or parsed.netloc != urlsplit(self.origin).netloc
                or parsed.path != "/director/workload/token"
                or parsed.query or parsed.fragment
                or challenge.get("purpose") != "issuance"
            ):
                raise DirectorWorkloadDispatchError("director_workload_token_endpoint_untrusted")
            proof = self._proof(
                method="POST",
                uri=token_uri,
                nonce=str(challenge.get("nonce") or ""),
            )
            token_payload = self._post(
                "/director/workload/token",
                {
                    **identity,
                    "requested_scopes": ["director:read", "director:swarm"],
                    "possession_proof": proof,
                },
            )
            token = str(token_payload.get("access_token") or "")
            expires = int(token_payload.get("expires_in") or 0)
            scopes = set(token_payload.get("scope") or [])
            if (
                token_payload.get("token_type") != "DPoP"
                or not token or expires < 1 or "director:swarm" not in scopes
            ):
                raise DirectorWorkloadDispatchError("director_workload_token_response_invalid")
            self._token = token
            self._token_expires_at = int(self.clock()) + expires
            return token

    def _authorized_post(self, path: str, body: Mapping[str, Any]) -> dict[str, Any]:
        token = self._access_token()
        nonce_response = self._post(
            "/director/workload/resource-nonce",
            {},
            authorization="DPoP " + token,
        )
        nonce = str(nonce_response.get("nonce") or "")
        if not nonce or nonce_response.get("purpose") not in (None, "resource"):
            raise DirectorWorkloadDispatchError("director_workload_resource_nonce_invalid")
        target_uri = self.origin + path
        proof = self._proof(
            method="POST",
            uri=target_uri,
            nonce=nonce,
            access_token=token,
        )
        return self._post(
            path,
            body,
            authorization="DPoP " + token,
            proof=proof,
        )

    def dispatch_mission(
        self,
        *,
        mission_id: str,
        task_ids: Sequence[str],
        correlation_id: str,
        request_id: str,
        task_dependencies: Mapping[str, Sequence[str]] | None = None,
        candidate_assignments: Sequence[Mapping[str, Any]] | None = None,
        complexity_score: float | None = None,
    ) -> dict[str, Any]:
        """Assess, register and execute advisory specialists in dependency order."""
        mission = str(mission_id or "").strip()
        tasks = [str(item).strip() for item in task_ids if str(item).strip()]
        correlation = str(correlation_id or "").strip()
        request = str(request_id or "").strip()
        if (
            not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", mission)
            or not tasks or len(tasks) > 12 or len(tasks) != len(set(tasks))
            or any(not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", task) for task in tasks)
            or not correlation or not request
        ):
            raise DirectorWorkloadDispatchError("director_workload_mission_dispatch_input_invalid")

        dependencies = {
            str(task): [str(value) for value in (values or [])]
            for task, values in (task_dependencies or {}).items()
        }
        if set(dependencies) - set(tasks) or any(
            dependency not in tasks for values in dependencies.values() for dependency in values
        ):
            raise DirectorWorkloadDispatchError("director_workload_task_dependency_scope_invalid")
        ordered_tasks: list[str] = []
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(task: str) -> None:
            if task in visiting:
                raise DirectorWorkloadDispatchError("director_workload_task_dependency_cycle")
            if task in visited:
                return
            visiting.add(task)
            for dependency in dependencies.get(task, []):
                visit(dependency)
            visiting.remove(task)
            visited.add(task)
            ordered_tasks.append(task)

        for task in tasks:
            visit(task)

        digest = hashlib.sha256(f"{mission}:{request}".encode("utf-8")).hexdigest()
        assess_body: dict[str, Any] = {
            "task_ids": ordered_tasks,
            "idempotency_prefix": "swp_" + digest[:12],
            "correlation_id": correlation[:128],
        }
        if candidate_assignments is not None:
            roster = [dict(item) for item in candidate_assignments if isinstance(item, Mapping)]
            if not roster or len(roster) != len(candidate_assignments) or len(roster) > 24:
                raise DirectorWorkloadDispatchError("director_workload_persisted_roster_invalid")
            assess_body["candidate_assignments"] = roster
            if complexity_score is not None:
                if isinstance(complexity_score, bool) or not isinstance(complexity_score, (int, float)) or not 0 <= float(complexity_score) <= 1:
                    raise DirectorWorkloadDispatchError("director_workload_complexity_score_invalid")
                assess_body["complexity_score"] = float(complexity_score)
        assessment = self._authorized_post(
            f"/director/missions/{mission}/orchestration/swarm/assess",
            assess_body,
        )
        agent_records = assessment.get("agents") or {}
        completed_task_ids: set[str] = set()
        if isinstance(agent_records, Mapping):
            for record in agent_records.values():
                if not isinstance(record, Mapping):
                    continue
                task_id = str(record.get("task_id") or "").strip()
                contribution = record.get("contribution")
                contribution_status = (
                    str(contribution.get("status") or "")
                    if isinstance(contribution, Mapping) else ""
                )
                if (
                    task_id in ordered_tasks
                    and str(record.get("status") or "") == "completed"
                    and contribution_status == "completed"
                ):
                    completed_task_ids.add(task_id)

        agents = [
            str(item).strip()
            for item in (assessment.get("spawned_agents") or [])
            if isinstance(item, str) and item.strip()
        ]
        if not agents and all(task in completed_task_ids for task in ordered_tasks):
            return {
                "mission_id": mission,
                "assessment": assessment,
                "worker_waves": [],
                "status": "already_completed",
                "external_actions_permitted": False,
            }
        if not agents:
            raise DirectorWorkloadDispatchError("director_workload_assessment_spawned_no_specialists")

        agents_by_task: dict[str, list[str]] = {task: [] for task in ordered_tasks}
        for agent_id in agents:
            record = agent_records.get(agent_id) if isinstance(agent_records, Mapping) else None
            task_id = str(record.get("task_id") or "").strip() if isinstance(record, Mapping) else ""
            if task_id not in agents_by_task:
                raise DirectorWorkloadDispatchError("director_workload_spawned_agent_task_out_of_scope")
            agents_by_task[task_id].append(agent_id)

        waves = []
        for task_id in ordered_tasks:
            task_agents = agents_by_task[task_id]
            if not task_agents:
                if task_id in completed_task_ids:
                    continue
                raise DirectorWorkloadDispatchError(
                    "director_workload_task_without_active_specialist"
                )
            for offset in range(0, len(task_agents), self.MAX_WAVE_AGENTS):
                batch = task_agents[offset:offset + self.MAX_WAVE_AGENTS]
                batch_identity = hashlib.sha256(
                    f"{task_id}|{'|'.join(batch)}".encode("utf-8")
                ).hexdigest()[:12]
                wave = self._authorized_post(
                    f"/director/missions/{mission}/orchestration/worker-wave",
                    {
                        "agent_ids": batch,
                        "idempotency_prefix": f"wvw_{digest[:10]}_{batch_identity}",
                        "correlation_id": correlation[:128],
                        "timeout_seconds": 120,
                    },
                )
                waves.append(wave)
        if not waves:
            return {
                "mission_id": mission,
                "assessment": assessment,
                "worker_waves": [],
                "status": "already_completed",
                "external_actions_permitted": False,
            }
        return {
            "mission_id": mission,
            "assessment": assessment,
            "worker_waves": waves,
            "status": "dispatched",
            "external_actions_permitted": False,
        }


__all__ = ["DirectorWorkloadClient", "DirectorWorkloadDispatchError"]
