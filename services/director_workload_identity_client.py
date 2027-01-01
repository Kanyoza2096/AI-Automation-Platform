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
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .telemetry.propagation import inject_trace_headers

logger = logging.getLogger("kanyoza.director.workload_session")

# Stable, sanitized event names. Only outcome codes, the renewal trigger and
# the resulting expiry are logged; session ids, tokens, possession proofs and
# private key material never are.
SESSION_RENEWED_EVENT = "director_workload_session_renewed"
SESSION_RENEWAL_FAILED_EVENT = "director_workload_session_renewal_failed"
SESSION_BOOTSTRAP_SUCCEEDED_EVENT = "director_workload_session_bootstrap_succeeded"
SESSION_BOOTSTRAP_FAILED_EVENT = "director_workload_session_bootstrap_failed"
SESSION_SUPERVISOR_STARTED_EVENT = "director_workload_session_supervisor_started"
SESSION_SUPERVISOR_SKIPPED_EVENT = "director_workload_session_supervisor_skipped"
SESSION_SUPERVISOR_FAILED_EVENT = "director_workload_session_supervisor_failed"

DIRECTOR_SERVICE_MODES = frozenset({"full", "core", "director"})

# Persisted lifecycle states that prove a worker wave did not finish cleanly.
# ``dispatching``/``running`` mean an adapter may have been invoked; a timeout
# or lost acknowledgement is never proof that no side effect occurred.
UNCERTAIN_WAVE_STATUSES = frozenset(
    {"needs_reconciliation", "outcome_unknown", "unknown", "timeout"}
)
UNCERTAIN_AGENT_STATUSES = frozenset(
    {"needs_reconciliation", "outcome_unknown", "unknown", "timeout", "dispatching", "running"}
)
# The handoff route returns ``queued_for_publication`` for a fresh enqueue and
# the durable outbox status for an idempotent replay (``core/publish_outbox``
# uses pending|processing|published|failed|dead|uncertain). Both shapes are
# receipts; neither is provider confirmation.
PUBLISH_HANDOFF_QUEUED_STATUSES = frozenset(
    {"queued_for_publication", "pending", "processing", "published"}
)
PUBLISH_HANDOFF_HELD_STATUSES = frozenset(
    {"held", "blocked", "failed", "dead", "uncertain"}
)
RECOGNIZED_PUBLISH_HANDOFF_STATUSES = (
    PUBLISH_HANDOFF_QUEUED_STATUSES | PUBLISH_HANDOFF_HELD_STATUSES
)
# Advisory finalization closes a mission as ``partial``; an already terminal
# mission replays its own terminal status. Both are confirmed finalization
# receipts. Anything else is not.
CONFIRMED_FINALIZATION_STATUSES = frozenset({"partial", "completed"})


class DirectorWorkloadDispatchError(RuntimeError):
    """The Director could not authenticate or dispatch its bounded swarm work."""


def _b64u(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _safe_outcome(exc: BaseException) -> str:
    """Return only a bounded machine code, never proof/token/body material."""
    match = re.search(r":([a-z][a-z0-9_]{1,79})$", str(exc))
    return match.group(1) if match else type(exc).__name__


def _safe_reason(exc: BaseException) -> str:
    """Return a trailing machine code or a bare code, never free-form text."""
    match = re.search(r":([a-z][a-z0-9_]{1,79})$", str(exc))
    if match:
        return match.group(1)
    text = str(exc).strip()
    if re.fullmatch(r"[a-z][a-z0-9_]{1,79}", text):
        return text
    return type(exc).__name__


def _normalize_mount_path(value: str | None) -> str:
    """Return a trusted, normalized mount prefix such as ``/director``."""
    raw = str("/director" if value is None else value).strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    if raw != "/":
        raw = raw.rstrip("/")
    if raw == "/":
        return ""
    if (
        "//" in raw
        or "\\" in raw
        or re.search(r"[\s?#]", raw)
        or any(segment in ("", ".", "..") for segment in raw.split("/")[1:])
        or not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)+", raw)
    ):
        raise DirectorWorkloadDispatchError("director_workload_mount_path_invalid")
    return raw


def _worker_wave_reconciliation(
    *,
    mission_id: str,
    waves: Sequence[Any],
    agent_records: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Derive a fail-closed reconciliation receipt from durable wave receipts.

    Only identifiers and lifecycle states are copied. Objectives, provider
    output and wave payloads never leave the Director API response, so the
    receipt is safe to log and persist. A wave is unresolved when its own
    status or any of its agent results is uncertain, and a persisted mission
    agent is unresolved when its status is uncertain. An unresolved wave is
    never converted into success and never automatically retried.
    """
    unresolved_agents: set[str] = set()
    unresolved_waves: list[dict[str, Any]] = []
    for wave in waves or ():
        if not isinstance(wave, Mapping):
            continue
        wave_status = str(wave.get("status") or "").strip().lower() or "unknown"
        agents: list[dict[str, str]] = []
        for item in wave.get("results") or ():
            if not isinstance(item, Mapping):
                continue
            agent_id = str(item.get("agent_id") or "").strip()
            agent_status = str(item.get("status") or "").strip().lower() or "unknown"
            if agent_id:
                agents.append({"agent_id": agent_id, "status": agent_status})
                if agent_status in UNCERTAIN_AGENT_STATUSES:
                    unresolved_agents.add(agent_id)
        if wave_status not in UNCERTAIN_WAVE_STATUSES and not any(
            agent["status"] in UNCERTAIN_AGENT_STATUSES for agent in agents
        ):
            continue
        unresolved_waves.append(
            {
                "wave_id": str(wave.get("wave_id") or "").strip(),
                "status": wave_status,
                "recovery": "outcome_unknown",
                "operator_review_required": True,
                "agents": agents,
                "automatic_retry_permitted": False,
            }
        )
    for agent_id, record in (agent_records or {}).items():
        if not isinstance(record, Mapping):
            continue
        if str(record.get("status") or "").strip().lower() in UNCERTAIN_AGENT_STATUSES:
            unresolved_agents.add(str(agent_id))
    required = bool(unresolved_waves or unresolved_agents)
    return {
        "required": required,
        "blocked_reason": (
            "uncertain_worker_wave_requires_reconciliation" if required else None
        ),
        "unresolved_agent_ids": sorted(unresolved_agents),
        "waves": unresolved_waves,
        "operator_review_required": required,
        "operator_action": {
            "method": "POST",
            "path": f"/missions/{mission_id}/orchestration/worker-waves/{{wave_id}}/reconcile",
            "bulk_path": f"/missions/{mission_id}/orchestration/worker-waves/reconcile-stale",
            "read_path": f"/missions/{mission_id}/orchestration/worker-waves",
            "feature_flag": "KDO_DIRECTOR_WORKER_WAVE_RECONCILIATION_ENABLED",
            "required_role": "workspace_operator",
            "documentation": "docs/DIRECTOR_WORKER_WAVE_RECONCILIATION.md",
        },
        "automatic_retry_permitted": False,
        "external_actions_permitted": False,
    }


def _publish_handoff_receipt(
    *,
    requested: bool,
    mission_id: str,
    stop_reason: str,
    finalization: Any,
    finalization_confirmed: bool,
    receipt: Any,
    reconciliation: Mapping[str, Any],
) -> dict[str, Any]:
    """Return one explicit publish handoff receipt for every dispatch outcome.

    ``None`` is never returned: an absent receipt is indistinguishable from a
    lost receipt, so every state maps to a machine-readable status and reason.
    Only an explicitly recognized handoff receipt can report a queued
    publication, and external action authority stays false in all cases.
    """
    base = {
        "mission_id": mission_id,
        "mission_finalized": finalization is not None,
        "external_actions_permitted": False,
        "publication_started": False,
        "publication_queued": False,
        "provider_outcome_uncertain": False,
        "reconciliation": dict(reconciliation),
    }
    if not requested:
        return {
            **base,
            "status": "not_requested",
            "reason": "publish_handoff_not_requested",
        }
    if finalization is None:
        return {
            **base,
            "status": "blocked",
            "reason": (
                "mission_finalization_blocked_uncertain_worker_wave"
                if stop_reason == "uncertain_worker_wave_requires_reconciliation"
                else (
                    "mission_finalization_blocked_active_agents"
                    if stop_reason == "active_agents_pending_completion"
                    else "mission_finalization_not_confirmed"
                )
            ),
            "blocked_reason": stop_reason,
        }
    if not finalization_confirmed:
        return {
            **base,
            "status": "blocked",
            "reason": "mission_finalization_receipt_invalid",
            "blocked_reason": "mission_finalization_receipt_invalid",
        }
    if not isinstance(receipt, Mapping):
        return {
            **base,
            "status": "invalid",
            "reason": "publish_handoff_receipt_missing",
            "blocked_reason": "publish_handoff_receipt_missing",
        }
    status = str(receipt.get("status") or "").strip().lower()
    if status not in RECOGNIZED_PUBLISH_HANDOFF_STATUSES:
        return {
            **base,
            "status": "invalid",
            "reason": "publish_handoff_receipt_unrecognized",
            "blocked_reason": "publish_handoff_receipt_unrecognized",
        }
    result = {**dict(receipt), **base}
    result["status"] = status
    result["publication_queued"] = status in PUBLISH_HANDOFF_QUEUED_STATUSES
    result["provider_outcome_uncertain"] = status == "uncertain"
    result["publication_started"] = status in (
        PUBLISH_HANDOFF_QUEUED_STATUSES | {"uncertain"}
    )
    if receipt.get("reason"):
        result["reason"] = str(receipt["reason"])
    elif status == "queued_for_publication":
        result["reason"] = "none"
    elif status == "uncertain":
        result["reason"] = "publish_outbox_outcome_uncertain"
    elif status in {"failed", "dead"}:
        result["reason"] = "publish_outbox_failed"
    else:
        result["reason"] = status
    return result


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
        mount_path: str | None = "/director",
        timeout_seconds: float = 135.0,
        clock=time.time,
        session_observer: Callable[[float], None] | None = None,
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
        self.mount_path = _normalize_mount_path(mount_path)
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
        self.session_observer = session_observer
        self.session_expires_at: float | None = None
        # Sanitized description of the last accepted renewal receipt. It is
        # kept in memory for operator diagnostics and never returned verbatim.
        self.last_renewal_receipt: dict[str, Any] | None = None
        self._lock = threading.Lock()
        self._token: str | None = None
        self._token_expires_at = 0
        self._scoped_tokens: dict[tuple[str, ...], tuple[str, int]] = {}

    def _observe_session_expiry(self, value: Any) -> None:
        """Record the registry session expiry when the server reports it."""
        expiry = self._parse_session_expiry(value)
        if expiry is None:
            return
        self.session_expires_at = expiry
        if self.session_observer is not None:
            try:
                self.session_observer(expiry)
            except Exception:
                # Observability must never break authentication.
                pass

    @staticmethod
    def _parse_session_expiry(value: Any) -> float | None:
        """Parse a registry session expiry without accepting ambiguous values."""
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        if isinstance(value, str) and value.strip():
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        return None

    @classmethod
    def from_environment(cls, *, workspace_id: str) -> "DirectorWorkloadClient":
        return cls(
            origin=os.getenv("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN", ""),
            workspace_id=workspace_id,
            agent_id=os.getenv("KDO_DIRECTOR_WORKLOAD_AGENT_ID", ""),
            private_key_b64=os.getenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", ""),
            transport_origin=os.getenv("KDO_DIRECTOR_WORKLOAD_TRANSPORT_ORIGIN", ""),
            mount_path=os.getenv("KDO_DIRECTOR_WORKLOAD_MOUNT_PATH", "/director"),
        )

    def _endpoint(self, suffix: str) -> str:
        return f"{self.mount_path}{suffix}"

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
        # W3C trace context only. DPoP signs method+URI+nonce+token claims, not
        # headers, so an extra header cannot weaken authentication; when no span
        # is active this returns the same mapping unchanged.
        headers = inject_trace_headers(headers)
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
                        "Workload token no longer matches active registry grants": "no_active_registered_workload_grant",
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
                        "A verified Director publish-handoff grant is required": "publish_handoff_scope_not_granted",
                        "A trusted workspace identity is required": "trusted_workspace_identity_required",
                        "Another publish handoff for this brand is already being admitted": "publish_handoff_lock_conflict",
                        "Mission handoff evidence is temporarily unavailable": "mission_handoff_evidence_unavailable",
                        "Only a finalized advisory mission in review can enter the publish handoff": "mission_not_finalized_for_handoff",
                        "Mission state is not an advisory-only publish candidate": "mission_authority_contract_invalid",
                        "Persisted mission plan is temporarily unavailable": "workspace_mission_plan_unavailable",
                        "Scheduled trigger provenance is not bound to this mission": "scheduled_trigger_provenance_mismatch",
                        "Scheduled source-job receipt is temporarily unavailable": "scheduled_source_job_receipt_unavailable",
                        "Scheduled source job is not durably delegated to this mission": "scheduled_source_job_not_delegated",
                        "A persisted workspace-native mission plan is required": "workspace_mission_plan_missing",
                        "Persisted mission plan is missing or invalid": "workspace_mission_plan_invalid",
                        "Persisted mission plan fingerprint or identity is invalid": "workspace_mission_plan_fingerprint_invalid",
                        "Persisted mission task manifest does not match runtime state": "mission_task_manifest_mismatch",
                        "Manual trigger provenance is not bound to this mission": "manual_trigger_provenance_mismatch",
                        "Manual trigger receipt storage is unavailable": "manual_trigger_receipt_store_unavailable",
                        "Manual trigger receipt verification failed": "manual_trigger_receipt_verification_failed",
                        "Durable manual trigger receipt does not match this mission": "manual_trigger_receipt_mismatch",
                        "Manual trigger request is proposal-only and does not request publication": "manual_publication_intent_not_requested",
                        "Only authenticated manual or due scheduled missions can publish": "trigger_source_not_publishable",
                        "A canonical mission task is missing": "canonical_mission_task_missing",
                        "Internet research tasks are not permitted in the autonomous publishing path": "internet_research_forbidden",
                        "Exactly one canonical content-drafting task is required": "draft_task_count_invalid",
                        "Canonical draft task is not an unapproved advisory contribution": "draft_task_not_advisory",
                        "A single completed advisory draft contribution is required": "draft_contribution_invalid",
                        "Draft caption failed the content contract": "draft_caption_invalid",
                        "A completed Knowledge Base dependency is required": "knowledge_dependency_missing",
                        "Content draft must depend only on the brand-scoped Knowledge Base": "knowledge_dependency_scope_invalid",
                        "Exactly one completed brand-scoped Knowledge Base source is required": "knowledge_source_invalid",
                        "Mission plan has no valid brand/platform binding": "brand_platform_binding_invalid",
                        "Brand policy storage is unavailable": "brand_policy_storage_unavailable",
                        "Brand policy could not be loaded": "brand_policy_load_failed",
                        "Brand is inactive or publication is disabled": "brand_publication_disabled",
                        "Brand posting schedule is disabled or invalid": "brand_schedule_invalid",
                        "Scheduled slot does not match the brand timezone": "scheduled_slot_timezone_mismatch",
                        "Scheduled slot is malformed": "scheduled_slot_invalid",
                        "Brand posting timezone is invalid": "brand_timezone_invalid",
                        "Scheduled mission is not due in the brand posting window": "scheduled_slot_not_due",
                        "Brand publishing limits are not configured safely": "brand_publish_limits_invalid",
                        "Durable publish outbox is unavailable": "publish_outbox_unavailable",
                        "Brand publish handoff lock is unavailable": "publish_lock_unavailable",
                        "Brand publish handoff lock could not be acquired": "publish_lock_acquisition_failed",
                        "Brand publishing limit evidence is unavailable": "brand_limit_evidence_unavailable",
                        "Brand daily publishing limit has been reached": "brand_daily_limit_reached",
                        "Recent brand publish evidence is unavailable": "brand_recent_publish_evidence_unavailable",
                        "Brand minimum publishing interval has not elapsed": "brand_minimum_interval_not_elapsed",
                        "Canonical publish handoff could not be queued": "canonical_publish_handoff_failed",
                        "Canonical publish outbox did not confirm a durable queue receipt": "publish_outbox_receipt_missing",
                        "Workload token lacks the required Director scope": "workload_token_scope_missing",
                        "Workload token has been revoked or narrowed by current registry policy": "workload_grant_narrowed",
                        "advisory_mission_has_active_agents": "advisory_mission_has_active_agents",
                        "DPoP proof is required": "dpop_proof_required",
                        "Workload authorization failed closed": "workload_authorization_failed_closed",
                        "Workload token lacks a supported resource scope": "workload_resource_scope_missing",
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
            diagnostic_path = re.sub(
                r"(/missions/)[^/]+(/orchestration/publish/handoff)$",
                r"\1{mission_id}\2",
                path,
            )
            raise DirectorWorkloadDispatchError(
                f"director_workload_http_rejected:{diagnostic_path}:{status}:{safe_code}"
            ) from exc
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            diagnostic_path = re.sub(
                r"(/missions/)[^/]+(/orchestration/publish/handoff)$",
                r"\1{mission_id}\2",
                path,
            )
            raise DirectorWorkloadDispatchError(
                f"director_workload_endpoint_unavailable:{diagnostic_path}:{type(reason).__name__}"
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

    @staticmethod
    def _is_expired_session_error(exc: Exception) -> bool:
        """True only for the registry's 403 no-active-session rejection."""
        return bool(
            re.search(
                r":403:no_active_registered_workload_grant$",
                str(exc),
            )
        )

    def _issue_token(self, identity: Mapping[str, Any], requested_scopes: Sequence[str] | None = None) -> str:
        challenge = self._post(self._endpoint("/workload/nonce"), identity)
        token_uri = str(challenge.get("token_endpoint_uri") or "")
        parsed = urlsplit(token_uri)
        if (
            parsed.scheme != "https"
            or parsed.netloc != urlsplit(self.origin).netloc
            or parsed.path != self._endpoint("/workload/token")
            or parsed.query or parsed.fragment
            or challenge.get("purpose") != "issuance"
        ):
            raise DirectorWorkloadDispatchError("director_workload_token_endpoint_untrusted")
        proof = self._proof(
            method="POST",
            uri=token_uri,
            nonce=str(challenge.get("nonce") or ""),
        )
        requested = tuple(sorted(set(requested_scopes or ("director:read", "director:swarm"))))
        token_payload = self._post(
            self._endpoint("/workload/token"),
            {
                **identity,
                "requested_scopes": list(requested),
                "possession_proof": proof,
            },
        )
        token = str(token_payload.get("access_token") or "")
        expires = int(token_payload.get("expires_in") or 0)
        scopes = set(token_payload.get("scope") or [])
        if (
            token_payload.get("token_type") != "DPoP"
            or not token or expires < 1 or not set(requested).issubset(scopes)
        ):
            raise DirectorWorkloadDispatchError("director_workload_token_response_invalid")
        expiry = int(self.clock()) + expires
        if requested == ("director:read", "director:swarm"):
            self._token = token
            self._token_expires_at = expiry
        else:
            self._scoped_tokens[requested] = (token, expiry)
        self._observe_session_expiry(token_payload.get("session_expires_at"))
        return token

    def _renew_session(self) -> None:
        """Recover an expired Director session only after proving the registered key."""
        identity = {
            "workspace_id": self.workspace_id,
            "agent_id": self.agent_id,
            "public_jwk": self.public_jwk,
        }
        challenge = self._post(self._endpoint("/workload/session-renewal-nonce"), identity)
        renewal_uri = str(challenge.get("renewal_endpoint_uri") or "")
        parsed = urlsplit(renewal_uri)
        if (
            parsed.scheme != "https"
            or parsed.netloc != urlsplit(self.origin).netloc
            or parsed.path != self._endpoint("/workload/session-renewal")
            or parsed.query or parsed.fragment
            or challenge.get("purpose") != "session_renewal"
        ):
            raise DirectorWorkloadDispatchError(
                "director_workload_session_renewal_endpoint_untrusted"
            )
        proof = self._proof(
            method="POST", uri=renewal_uri, nonce=str(challenge.get("nonce") or "")
        )
        result = self._post(
            self._endpoint("/workload/session-renewal"),
            {
                **identity,
                "possession_proof": proof,
                "session_ttl_seconds": int(challenge.get("session_ttl_seconds") or 28800),
            },
        )
        scopes = set(result.get("granted_scopes") or [])
        expiry = self._parse_session_expiry(result.get("expires_at"))
        expected_scope_sets = {
            frozenset({"director:read", "director:dispatch", "director:swarm"}),
            frozenset({"director:read", "director:dispatch", "director:swarm", "director:publish_handoff"}),
            frozenset({"director:read", "director:dispatch", "verification:request", "verification:read"}),
            frozenset({"director:read", "director:dispatch", "director:swarm", "verification:request", "verification:read"}),
            frozenset({"director:read", "director:dispatch", "director:swarm", "director:publish_handoff", "verification:request", "verification:read"}),
        }
        if (
            result.get("status") != "active"
            or result.get("workspace_id") != self.workspace_id
            or result.get("agent_id") != self.agent_id
            or not isinstance(result.get("session_id"), str)
            or not result.get("session_id").strip()
            or not isinstance(result.get("environment"), str)
            or not result.get("environment").strip()
            or frozenset(scopes) not in expected_scope_sets
            or result.get("key_expires_at") is not None
            or result.get("authority_added") is not False
            or result.get("renewal_source") != "director_workload_self_renewal"
            or not isinstance(result.get("session_reused"), bool)
            or expiry is None
            or expiry <= self.clock()
        ):
            raise DirectorWorkloadDispatchError(
                "director_workload_session_renewal_response_invalid"
            )
        self._token = None
        self._token_expires_at = 0
        self._scoped_tokens.clear()
        self._observe_session_expiry(expiry)
        self.last_renewal_receipt = {
            "session_id": str(result["session_id"]),
            "expires_at": expiry,
            "environment": str(result["environment"]),
            "session_reused": bool(result["session_reused"]),
            "renewal_source": str(result["renewal_source"]),
        }

    def renew_session(self) -> None:
        """Public, lock-serialized session renewal for the proactive scheduler."""
        with self._lock:
            self._renew_session()

    def bootstrap_session_expiry(self) -> float | None:
        """Hydrate ``session_expires_at`` without admitting or dispatching a mission.

        Only the ordinary bounded DPoP token route is used, so the existing
        token response records the current session expiry. An already-expired
        session recovers solely through the existing registered-key possession
        proof renewal path inside ``_access_token``. No mission, dispatch or
        probe route is touched.
        """
        if self.session_expires_at is not None:
            return self.session_expires_at
        # Session supervision needs no Swarm or dispatch capability. A single
        # read-only token is sufficient to observe the registry session expiry.
        self._access_token_for_scopes(("director:read",))
        return self.session_expires_at

    def _renew_session_for_fallback(self, *, trigger: str) -> None:
        """Renew an expired session on the implicit path and log one sanitized event."""
        try:
            self._renew_session()
        except Exception as exc:
            logger.warning(
                "%s outcome=%s trigger=%s",
                SESSION_RENEWAL_FAILED_EVENT,
                _safe_outcome(exc),
                trigger,
            )
            raise
        logger.info(
            "%s outcome=renewed trigger=%s session_expires_at=%s",
            SESSION_RENEWED_EVENT,
            trigger,
            _iso_utc(self.session_expires_at),
        )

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
                return self._issue_token(identity)
            except DirectorWorkloadDispatchError as exc:
                if not self._is_expired_session_error(exc):
                    raise
                # Only the explicit no-active-session rejection may trigger
                # renewal. Prove the exact registered key once, then retry
                # nonce/token issuance exactly once; a second failure is final.
                self._renew_session_for_fallback(trigger="expired_session_fallback")
                return self._issue_token(identity)

    def _access_token_for_scopes(self, requested_scopes: Sequence[str]) -> str:
        """Acquire a separately cached token for one exact least-privilege scope set."""
        requested = tuple(sorted(set(str(scope) for scope in requested_scopes)))
        allowed_exact_scope_sets = {
            ("director:dispatch", "director:publish_handoff", "director:read", "director:swarm"),
            ("director:read",),
            ("verification:request",),
            ("verification:read",),
        }
        if requested not in allowed_exact_scope_sets:
            raise DirectorWorkloadDispatchError("director_workload_scoped_token_request_invalid")
        with self._lock:
            cached = self._scoped_tokens.get(requested)
            if cached and cached[1] > int(self.clock()) + 15:
                return cached[0]
            identity = {"workspace_id": self.workspace_id, "agent_id": self.agent_id, "public_jwk": self.public_jwk}
            try:
                return self._issue_token(identity, requested_scopes=requested)
            except DirectorWorkloadDispatchError as exc:
                if not self._is_expired_session_error(exc):
                    raise
                self._renew_session_for_fallback(trigger="expired_session_fallback")
                return self._issue_token(identity, requested_scopes=requested)

    def _resource_nonce(self, token: str) -> str:
        nonce_response = self._post(
            self._endpoint("/workload/resource-nonce"),
            {},
            authorization="DPoP " + token,
        )
        nonce = str(nonce_response.get("nonce") or "")
        if not nonce or nonce_response.get("purpose") not in (None, "resource"):
            raise DirectorWorkloadDispatchError("director_workload_resource_nonce_invalid")
        return nonce

    def _authorized_post(
        self, path: str, body: Mapping[str, Any], *, requested_scopes: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        token = self._access_token_for_scopes(requested_scopes) if requested_scopes else self._access_token()
        try:
            nonce = self._resource_nonce(token)
        except DirectorWorkloadDispatchError as exc:
            if not self._is_expired_session_error(exc):
                raise
            # A token cached just before the session expired must be discarded.
            # Re-acquisition may renew the session once; the retry is bounded.
            if requested_scopes:
                self._scoped_tokens.pop(tuple(sorted(set(requested_scopes))), None)
                token = self._access_token_for_scopes(requested_scopes)
            else:
                self._token = None
                self._token_expires_at = 0
                token = self._access_token()
            nonce = self._resource_nonce(token)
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

    def verification_headers(
        self, *, method: str, url: str, workspace_id: str, scope: str,
    ) -> dict[str, str]:
        """Create a short-lived, narrowly scoped DPoP request for native verification."""
        workspace = str(workspace_id or "").strip()
        if workspace != self.workspace_id:
            raise DirectorWorkloadDispatchError("director_workload_workspace_mismatch")
        if scope not in {"verification:request", "verification:read"}:
            raise DirectorWorkloadDispatchError("director_workload_verification_scope_invalid")
        parsed = urlsplit(str(url or "").strip())
        expected = urlsplit(self.origin)
        if (
            parsed.scheme != "https"
            or parsed.netloc != expected.netloc
            or not parsed.path.startswith("/internal/verification/")
            or parsed.query or parsed.fragment
            or parsed.username is not None or parsed.password is not None
            or method.upper() not in {"GET", "POST"}
            or (method.upper() == "POST" and scope != "verification:request")
            or (method.upper() == "GET" and scope != "verification:read")
        ):
            raise DirectorWorkloadDispatchError("director_workload_verification_target_invalid")

        requested = (scope,)
        token = self._access_token_for_scopes(requested)
        try:
            nonce = self._resource_nonce(token)
        except DirectorWorkloadDispatchError as exc:
            if not self._is_expired_session_error(exc):
                raise
            # A cached token can outlive its registry session. Renew the same
            # registered workload session, then acquire a new scoped token.
            with self._lock:
                self._scoped_tokens.pop(tuple(sorted(requested)), None)
                self._renew_session_for_fallback(trigger="verification_resource_nonce_expired")
            token = self._access_token_for_scopes(requested)
            nonce = self._resource_nonce(token)

        proof = self._proof(
            method=method,
            uri=self.origin + parsed.path,
            nonce=nonce,
            access_token=token,
        )
        return {"Authorization": "Bearer " + token, "DPoP": proof}

    def handoff_publish(self, *, mission_id: str, correlation_id: str) -> dict[str, Any]:
        """Attempt the autonomous handoff only with the separately granted publish scope."""
        mission = str(mission_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", mission):
            return {"status": "held", "reason": "mission_id_invalid", "external_actions_permitted": False}
        path = self._endpoint(f"/missions/{mission}/orchestration/publish/handoff")
        for attempt in range(2):
            try:
                return self._authorized_post(
                    path, {},
                    requested_scopes=("director:read", "director:dispatch", "director:swarm", "director:publish_handoff"),
                )
            except DirectorWorkloadDispatchError as exc:
                reason = _safe_outcome(exc)
                error_text = str(exc)
                retryable = bool(re.search(r":(?:500|502|503|504):", error_text)) or "director_workload_endpoint_unavailable" in error_text
                if attempt == 0 and retryable:
                    continue
                logger.warning(
                    "Director autonomous publish handoff held reason=%s detail=%s",
                    reason, error_text[:300],
                )
                return {"status": "held", "reason": reason, "external_actions_permitted": False}


    MAX_FOLLOW_UP_ASSESSMENTS = 2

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
        publish_handoff: bool = False,
        adaptive_roster: bool = False,
    ) -> dict[str, Any]:
        """Assess, execute bounded waves, then let Director reassess actual findings.

        Follow-up assessments receive the durable agent findings through the
        Director API. Only newly registered agent IDs are dispatched; an agent
        that was already attempted (including an uncertain outcome) is never
        submitted to a second worker wave by this client.

        Durable reconciliation is a precondition, not a retry: a persisted
        uncertain agent blocks any new wave, advisory finalization and publish
        handoff, and is reported through ``reconciliation`` plus an explicit
        ``publish_handoff`` receipt. This client never invokes the operator
        reconciliation route, never marks a task verified and never publishes
        without a confirmed finalization and a recognized handoff receipt.
        """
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
        if adaptive_roster:
            if candidate_assignments is not None:
                raise DirectorWorkloadDispatchError(
                    "director_workload_adaptive_roster_conflicts_with_persisted_roster"
                )
            # The Director composes the roster from the live mission and the
            # authorised capability catalogue, constrained to canonical
            # per-task allowed_specialists. No persisted roster is supplied.
            assess_body["adaptive_roster"] = True
        elif candidate_assignments is not None:
            roster = [dict(item) for item in candidate_assignments if isinstance(item, Mapping)]
            if not roster or len(roster) != len(candidate_assignments) or len(roster) > 24:
                raise DirectorWorkloadDispatchError("director_workload_persisted_roster_invalid")
            assess_body["candidate_assignments"] = roster
            if complexity_score is not None:
                if isinstance(complexity_score, bool) or not isinstance(complexity_score, (int, float)) or not 0 <= float(complexity_score) <= 1:
                    raise DirectorWorkloadDispatchError("director_workload_complexity_score_invalid")
                assess_body["complexity_score"] = float(complexity_score)

        assessment = self._authorized_post(
            self._endpoint(f"/missions/{mission}/orchestration/swarm/assess"),
            assess_body,
        )
        assessments = [assessment]
        waves: list[dict[str, Any]] = []
        dispatched_agent_ids: set[str] = set()
        stop_reason = "follow_up_limit_reached"
        blocked_task_ids: list[str] = []

        def request_follow_up_assessment(next_round_index: int) -> dict[str, Any]:
            """Ask the Director for a fresh, bounded roster using durable findings."""
            follow_up_body: dict[str, Any] = {
                "task_ids": ordered_tasks,
                "idempotency_prefix": f"swf_{digest[:8]}_f{next_round_index}",
                "correlation_id": correlation[:128],
            }
            if adaptive_roster:
                follow_up_body["adaptive_roster"] = True
            return self._authorized_post(
                self._endpoint(f"/missions/{mission}/orchestration/swarm/assess"),
                follow_up_body,
            )

        # Initial roster plus at most two model-led follow-up assessments.
        # The Director endpoint enforces the mission's persisted specialist
        # allowlist, total-agent/token caps, and the existing advisory boundary.
        for round_index in range(self.MAX_FOLLOW_UP_ASSESSMENTS + 1):
            agent_records = assessment.get("agents") or {}
            if not isinstance(agent_records, Mapping):
                raise DirectorWorkloadDispatchError("director_workload_agent_receipt_invalid")

            completed_task_ids: set[str] = set()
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

            # Reconcile from durable state before any new wave, retry or
            # finalization. A previously dispatched agent whose persisted
            # status is uncertain may already have invoked an adapter; it is
            # never resubmitted and it blocks finalization/publishing until an
            # operator reconciles the wave.
            persisted_uncertain_agents = sorted(
                str(agent_id)
                for agent_id, record in agent_records.items()
                if isinstance(record, Mapping)
                and str(record.get("status") or "").strip().lower()
                in UNCERTAIN_AGENT_STATUSES
            )
            if persisted_uncertain_agents:
                stop_reason = "uncertain_worker_wave_requires_reconciliation"
                blocked_task_ids = [
                    task for task in ordered_tasks if task not in completed_task_ids
                ]
                break

            reported_agents = [
                str(item).strip()
                for item in (assessment.get("spawned_agents") or [])
                if isinstance(item, str) and item.strip()
            ]
            # A follow-up assessment may omit an already-persisted agent from
            # its "newly spawned" list even though that agent is still only
            # spawned and has never entered a worker wave. Recover those
            # durable, unclaimed agents from the mission snapshot so dependent
            # tasks can run after their prerequisites complete.
            persisted_unstarted_agents = [
                str(agent_id).strip()
                for agent_id, record in agent_records.items()
                if isinstance(record, Mapping)
                and str(record.get("status") or "").strip().lower() == "spawned"
                and str(record.get("task_id") or "").strip() in ordered_tasks
            ]
            reported_agents = list(dict.fromkeys(
                reported_agents + persisted_unstarted_agents
            ))
            # Never replay an agent that has already been submitted to a wave.
            # This includes uncertain outcomes; reconciliation is a separate,
            # explicit operation and is not performed by scheduled dispatch.
            agents = [
                item for item in reported_agents
                if (
                    item not in dispatched_agent_ids
                    and isinstance(agent_records.get(item), Mapping)
                    and str(agent_records[item].get("status") or "").strip().lower() == "spawned"
                )
            ]
            if not agents:
                incomplete_tasks = [
                    task for task in ordered_tasks if task not in completed_task_ids
                ]
                # A prior wave may have completed or failed an agent. Never
                # submit that same reserved identity again. Re-enter Director
                # once per bounded follow-up round so it can assess the
                # durable findings and, where justified, create a fresh agent.
                if incomplete_tasks and agent_records and round_index < self.MAX_FOLLOW_UP_ASSESSMENTS:
                    assessment = request_follow_up_assessment(round_index + 1)
                    assessments.append(assessment)
                    continue
                if round_index == 0 and incomplete_tasks:
                    blocked_reason = "director_workload_assessment_spawned_no_specialists"
                    blocked_reconciliation = _worker_wave_reconciliation(
                        mission_id=mission, waves=waves, agent_records=agent_records,
                    )
                    return {
                        "mission_id": mission,
                        "assessment": assessments[0],
                        "follow_up_assessments": [],
                        "follow_up_rounds": 0,
                        "worker_waves": [],
                        "status": "blocked_no_active_specialist",
                        "stop_reason": blocked_reason,
                        "blocked_reason": blocked_reason,
                        "blocked_task_ids": incomplete_tasks,
                        "reconciliation": blocked_reconciliation,
                        "publish_handoff": _publish_handoff_receipt(
                            requested=publish_handoff,
                            mission_id=mission,
                            stop_reason=blocked_reason,
                            finalization=None,
                            finalization_confirmed=False,
                            receipt=None,
                            reconciliation=blocked_reconciliation,
                        ),
                        "external_actions_permitted": False,
                        "canonical_task_state_changed": False,
                    }
                if incomplete_tasks:
                    blocked_task_ids = incomplete_tasks
                    stop_reason = "no_additional_specialists_recommended"
                else:
                    stop_reason = (
                        "already_completed" if round_index == 0
                        else "no_additional_specialists_recommended"
                    )
                break

            agents_by_task: dict[str, list[str]] = {task: [] for task in ordered_tasks}
            for agent_id in agents:
                record = agent_records.get(agent_id)
                task_id = str(record.get("task_id") or "").strip() if isinstance(record, Mapping) else ""
                if task_id not in agents_by_task:
                    raise DirectorWorkloadDispatchError(
                        "director_workload_spawned_agent_task_out_of_scope"
                    )
                agents_by_task[task_id].append(agent_id)

            incomplete_tasks_without_specialists = [
                task_id for task_id in ordered_tasks
                if not agents_by_task[task_id]
                and task_id not in completed_task_ids
            ]
            if round_index == 0 and incomplete_tasks_without_specialists:
                blocked_reason = "director_workload_task_without_active_specialist"
                blocked_reconciliation = _worker_wave_reconciliation(
                    mission_id=mission, waves=waves, agent_records=agent_records,
                )
                return {
                    "mission_id": mission,
                    "assessment": assessments[0],
                    "follow_up_assessments": [],
                    "follow_up_rounds": 0,
                    "worker_waves": [],
                    "status": "blocked_no_active_specialist",
                    "stop_reason": blocked_reason,
                    "blocked_reason": blocked_reason,
                    "blocked_task_ids": incomplete_tasks_without_specialists,
                    "reconciliation": blocked_reconciliation,
                    "publish_handoff": _publish_handoff_receipt(
                        requested=publish_handoff,
                        mission_id=mission,
                        stop_reason=blocked_reason,
                        finalization=None,
                        finalization_confirmed=False,
                        receipt=None,
                        reconciliation=blocked_reconciliation,
                    ),
                    "external_actions_permitted": False,
                    "canonical_task_state_changed": False,
                }

            round_wave_start = len(waves)
            for task_id in ordered_tasks:
                task_agents = agents_by_task[task_id]
                if not task_agents:
                    continue
                for offset in range(0, len(task_agents), self.MAX_WAVE_AGENTS):
                    batch = task_agents[offset:offset + self.MAX_WAVE_AGENTS]
                    batch_identity = hashlib.sha256(
                        f"{task_id}|{'|'.join(batch)}".encode("utf-8")
                    ).hexdigest()[:12]
                    wave = self._authorized_post(
                        self._endpoint(f"/missions/{mission}/orchestration/worker-wave"),
                        {
                            "agent_ids": batch,
                            "idempotency_prefix": (
                                f"wvw_{digest[:10]}_{round_index}_{batch_identity}"
                            ),
                            "correlation_id": correlation[:128],
                            "timeout_seconds": 120,
                        },
                    )
                    waves.append(wave)
                    dispatched_agent_ids.update(batch)

            round_waves = waves[round_wave_start:]
            uncertain_wave = any(
                str(wave.get("status") or "").strip().lower() in UNCERTAIN_WAVE_STATUSES
                or any(
                    isinstance(item, Mapping)
                    and str(item.get("status") or "").strip().lower()
                    in UNCERTAIN_AGENT_STATUSES
                    for item in (wave.get("results") or [])
                )
                for wave in round_waves
                if isinstance(wave, Mapping)
            )
            if uncertain_wave:
                stop_reason = "uncertain_worker_wave_requires_reconciliation"
                blocked_task_ids = [
                    task for task in ordered_tasks if task not in completed_task_ids
                ]
                break

            # Do not ask the model for another roster after every canonical
            # task already has a completed contribution in the just-finished
            # durable worker wave. This avoids redundant follow-up assignments
            # (and prevents a model from inventing a different engine/capability
            # after the exact task allowlist has already been satisfied).
            completed_wave_task_ids: set[str] = set()
            for wave in round_waves:
                if not isinstance(wave, Mapping):
                    continue
                for result in wave.get("results") or ():
                    if not isinstance(result, Mapping):
                        continue
                    if str(result.get("status") or "").strip().lower() != "completed":
                        continue
                    agent_id = str(result.get("agent_id") or "").strip()
                    record = agent_records.get(agent_id) if agent_id else None
                    task_id = (
                        str(record.get("task_id") or "").strip()
                        if isinstance(record, Mapping) else ""
                    )
                    if task_id in ordered_tasks:
                        completed_wave_task_ids.add(task_id)
            if len(completed_task_ids | completed_wave_task_ids) == len(ordered_tasks):
                stop_reason = "all_canonical_tasks_completed"
                break

            if round_index >= self.MAX_FOLLOW_UP_ASSESSMENTS:
                stop_reason = "follow_up_limit_reached"
                break

            # Re-enter Director with the durable findings from the just-finished
            # wave. Omitting candidate_assignments invokes model assessment over
            # the persisted mission, adapter catalogue and existing agent results.
            assessment = request_follow_up_assessment(round_index + 1)
            assessments.append(assessment)

        reconciliation = _worker_wave_reconciliation(
            mission_id=mission,
            waves=waves,
            agent_records=assessment.get("agents") if isinstance(assessment, Mapping) else None,
        )
        if reconciliation["required"]:
            stop_reason = "uncertain_worker_wave_requires_reconciliation"

        finalization = None
        finalization_confirmed = False
        if not reconciliation["required"]:
            # Close only after all bounded Director follow-up assessments.
            # This records an advisory partial outcome; it never approves tasks.
            try:
                finalization = self._authorized_post(
                    self._endpoint(f"/missions/{mission}/orchestration/advisory/finalize"),
                    {},
                )
            except DirectorWorkloadDispatchError as exc:
                if _safe_reason(exc) != "advisory_mission_has_active_agents":
                    raise
                # Finalization is intentionally refused while any worker is
                # spawned/running. Keep the mission advisory-only and let a
                # later reconciliation pass observe terminal agent state.
                stop_reason = "active_agents_pending_completion"
                finalization = None
            # A publish handoff requires an explicitly confirmed advisory
            # finalization receipt. Anything else stays blocked.
            finalization_confirmed = (
                isinstance(finalization, Mapping)
                and str(finalization.get("status") or "").strip().lower()
                in CONFIRMED_FINALIZATION_STATUSES
                and finalization.get("publishing_authority_granted", False) is False
                and finalization.get("external_actions_permitted", False) is False
            )

        handoff_result = None
        if publish_handoff and finalization_confirmed:
            handoff_result = self.handoff_publish(
                mission_id=mission, correlation_id=correlation,
            )
        publish_handoff_receipt = _publish_handoff_receipt(
            requested=publish_handoff,
            mission_id=mission,
            stop_reason=stop_reason,
            finalization=finalization,
            finalization_confirmed=finalization_confirmed,
            receipt=handoff_result,
            reconciliation=reconciliation,
        )

        if stop_reason == "uncertain_worker_wave_requires_reconciliation":
            dispatch_status = "reconciliation_required"
        elif stop_reason == "active_agents_pending_completion":
            dispatch_status = "blocked_active_agents"
        elif blocked_task_ids and not waves:
            dispatch_status = "blocked_no_active_specialist"
        elif waves:
            dispatch_status = "dispatched"
        else:
            dispatch_status = "already_completed"

        return {
            "mission_id": mission,
            "assessment": assessments[0],
            "follow_up_assessments": assessments[1:],
            "follow_up_rounds": len(assessments) - 1,
            "worker_waves": waves,
            "status": dispatch_status,
            "stop_reason": stop_reason,
            "blocked_reason": (
                stop_reason
                if stop_reason in {
                    "active_agents_pending_completion",
                    "no_additional_specialists_recommended",
                }
                else reconciliation["blocked_reason"]
            ),
            "blocked_task_ids": blocked_task_ids,
            "reconciliation": reconciliation,
            "mission_finalization": finalization,
            "publish_handoff": publish_handoff_receipt,
            "external_actions_permitted": False,
            "canonical_task_state_changed": False,
        }


def _iso_utc(value: float | None) -> str | None:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class DirectorWorkloadSessionManager:
    """Proactively refresh the Director workload session before it expires.

    The manager renews only when the registry session enters a bounded renewal
    window (default 30 minutes, scaled down for short sessions) with jitter.
    In-process renewals are serialized by a lock; cross-instance renewals are
    race-safe because the server locks the identity/key rows and reuses any
    live session instead of creating a duplicate. Transient failures back off
    exponentially with jitter and never spin. The existing bounded one-time
    recovery path in ``DirectorWorkloadClient`` remains for an already-expired
    session.
    """

    def __init__(
        self,
        client: Any,
        *,
        renewal_window_seconds: float = 1800.0,
        min_backoff_seconds: float = 30.0,
        max_backoff_seconds: float = 900.0,
        min_renewal_interval_seconds: float = 60.0,
        jitter_ratio: float = 0.2,
        idle_poll_seconds: float = 300.0,
        max_sleep_seconds: float = 300.0,
        clock: Callable[[], float] = time.time,
        random_source: Any = None,
        log: logging.Logger | None = None,
        bootstrap: Callable[[], Any] | None = None,
    ) -> None:
        self.client = client
        self.renewal_window_seconds = max(60.0, float(renewal_window_seconds))
        self.min_backoff_seconds = max(1.0, float(min_backoff_seconds))
        self.max_backoff_seconds = max(self.min_backoff_seconds, float(max_backoff_seconds))
        self.min_renewal_interval_seconds = max(0.0, float(min_renewal_interval_seconds))
        self.jitter_ratio = max(0.0, min(float(jitter_ratio), 1.0))
        self.idle_poll_seconds = max(1.0, float(idle_poll_seconds))
        self.max_sleep_seconds = max(1.0, float(max_sleep_seconds))
        self.clock = clock
        import random as _random

        self.random = random_source or _random.Random()
        self.log = log or logger
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._scheduled_expiry: float | None = None
        self._renew_at: float | None = None
        self._next_attempt_at = 0.0
        self._last_renewed_at: float | None = None
        self._consecutive_failures = 0
        self._last_outcome = "not_started"
        self.last_failure_context = "none"
        self._bootstrap = (
            bootstrap
            if bootstrap is not None
            else getattr(client, "bootstrap_session_expiry", None)
        )

    @property
    def session_expires_at(self) -> float | None:
        return getattr(self.client, "session_expires_at", None)

    def _compute_renew_at(self, expiry: float, now: float) -> float:
        remaining = expiry - now
        if remaining <= 0:
            return now
        # Never reserve a window longer than a quarter of the remaining
        # session, so short-lived sessions still get a sensible schedule and
        # cannot cause an immediate renew/expire loop.
        window = min(self.renewal_window_seconds, max(60.0, remaining * 0.25))
        window = min(window, remaining * 0.5)
        jitter = self.random.uniform(0.0, self.jitter_ratio) * window
        return expiry - window + jitter

    def _backoff_delay(self, failures: int) -> float:
        exponent = min(max(failures - 1, 0), 10)
        base = min(self.max_backoff_seconds, self.min_backoff_seconds * (2 ** exponent))
        return base + self.random.uniform(0.0, self.jitter_ratio) * base

    def _refresh_schedule_locked(self, now: float) -> float | None:
        expiry = self.session_expires_at
        if expiry is None:
            return None
        if expiry != self._scheduled_expiry:
            self._scheduled_expiry = expiry
            self._renew_at = self._compute_renew_at(expiry, now)
        return expiry

    def _should_renew_locked(self, now: float, expiry: float) -> bool:
        if now < self._next_attempt_at:
            return False
        if (
            self._last_renewed_at is not None
            and now < self._last_renewed_at + self.min_renewal_interval_seconds
        ):
            return False
        if expiry <= now:
            return True
        return self._renew_at is not None and now >= self._renew_at

    def _bootstrap_locked(self, current: float) -> bool:
        """Learn the current session expiry without admitting or dispatching work."""
        if self._bootstrap is None:
            return False
        if current < self._next_attempt_at:
            return False
        try:
            self._bootstrap()
        except Exception as exc:
            self._consecutive_failures += 1
            delay = self._backoff_delay(self._consecutive_failures)
            self._next_attempt_at = current + delay
            self._last_outcome = "bootstrap_failed:" + _safe_outcome(exc)
            self.log.warning(
                "%s outcome=%s trigger=startup consecutive_failures=%s retry_in_seconds=%s",
                SESSION_BOOTSTRAP_FAILED_EVENT,
                _safe_outcome(exc),
                self._consecutive_failures,
                int(delay),
            )
            return False
        expiry = self.session_expires_at
        if expiry is None:
            # The token route succeeded but reported no session expiry. Do not
            # spin: the idle poll interval gates the next cheap attempt.
            self._last_outcome = "bootstrap_no_expiry_reported"
            return False
        self._consecutive_failures = 0
        self._next_attempt_at = 0.0
        self._scheduled_expiry = expiry
        self._renew_at = self._compute_renew_at(expiry, current)
        self._last_outcome = "bootstrapped"
        self.log.info(
            "%s outcome=bootstrapped trigger=startup session_expires_at=%s",
            SESSION_BOOTSTRAP_SUCCEEDED_EVENT,
            _iso_utc(expiry),
        )
        return True

    def ensure_session(self, *, now: float | None = None) -> bool:
        """Bootstrap an unknown expiry, then renew only when due.

        Returns True only when a renewal was performed; a bootstrap alone
        returns False after hydrating the expiry.
        """
        current = float(self.clock() if now is None else now)
        with self._lock:
            expiry = self._refresh_schedule_locked(current)
            if expiry is None:
                if self._bootstrap is None:
                    self._last_outcome = "no_session_expiry_known"
                    return False
                if not self._bootstrap_locked(current):
                    return False
                expiry = self._refresh_schedule_locked(current)
                if expiry is None:
                    self._last_outcome = "no_session_expiry_known"
                    return False
            if not self._should_renew_locked(current, expiry):
                return False
            try:
                self.client.renew_session()
            except Exception as exc:
                self._consecutive_failures += 1
                delay = self._backoff_delay(self._consecutive_failures)
                self._next_attempt_at = current + delay
                self._last_outcome = "renewal_failed:" + _safe_outcome(exc)
                failure_text = str(exc).strip()
                failure_match = re.search(
                    r"director_workload_http_rejected:(/director/workload/session-renewal(?:-nonce)?):"
                    r"([1-5][0-9]{2}):([a-z][a-z0-9_]{1,79})$",
                    failure_text,
                )
                transport_match = re.search(
                    r"director_workload_endpoint_unavailable:(/director/workload/session-renewal(?:-nonce)?):"
                    r"([A-Za-z][A-Za-z0-9_]*)$",
                    failure_text,
                )
                if failure_match:
                    self.last_failure_context = (
                        f"path={failure_match.group(1)} status={failure_match.group(2)} "
                        f"code={failure_match.group(3)}"
                    )
                elif transport_match:
                    self.last_failure_context = (
                        f"path={transport_match.group(1)} transport_error={transport_match.group(2)}"
                    )
                else:
                    self.last_failure_context = "unclassified"
                self.log.warning(
                    "%s outcome=%s trigger=proactive "
                    "consecutive_failures=%s retry_in_seconds=%s failure_context=%s",
                    SESSION_RENEWAL_FAILED_EVENT,
                    _safe_outcome(exc),
                    self._consecutive_failures,
                    int(delay),
                    self.last_failure_context,
                )
                return False
            self._consecutive_failures = 0
            self._next_attempt_at = 0.0
            self._last_renewed_at = current
            new_expiry = self.session_expires_at
            if new_expiry is not None:
                self._scheduled_expiry = new_expiry
                self._renew_at = self._compute_renew_at(new_expiry, current)
            self._last_outcome = "renewed"
            self.log.info(
                "%s outcome=renewed trigger=proactive session_expires_at=%s",
                SESSION_RENEWED_EVENT,
                _iso_utc(new_expiry),
            )
            return True

    def next_wakeup_delay(self, *, now: float | None = None) -> float:
        current = float(self.clock() if now is None else now)
        with self._lock:
            expiry = self._refresh_schedule_locked(current)
            if expiry is None:
                # Until an expiry is known, poll on the idle interval or retry
                # at the bootstrap backoff gate, whichever is sooner.
                target = current + self.idle_poll_seconds
                if self._next_attempt_at > current:
                    target = min(target, self._next_attempt_at)
                return max(1.0, min(target - current, self.max_sleep_seconds))
            target = self._renew_at if self._renew_at is not None else expiry
            # Wake only when a renewal can actually happen: after the backoff
            # gate and after the minimum interval between successful renewals.
            if self._last_renewed_at is not None:
                target = max(
                    target,
                    self._last_renewed_at + self.min_renewal_interval_seconds,
                )
            target = max(target, self._next_attempt_at)
            return max(1.0, min(target - current, self.max_sleep_seconds))

    def run(self, stop_event: threading.Event | None = None) -> None:
        stop = stop_event or self._stop
        while not stop.is_set() and not self._stop.is_set():
            # Bootstrap or renew immediately on start, then sleep only until
            # the next scheduled action so a fresh process learns its expiry
            # without waiting for a mission dispatch.
            self.ensure_session()
            if stop.is_set() or self._stop.is_set():
                break
            delay = self.next_wakeup_delay()
            # Always wait on the internal event so stop() interrupts promptly.
            if self._stop.wait(delay):
                break

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self.run,
                name="director-workload-session-renewal",
                daemon=True,
            )
            self._thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(max(0.0, float(timeout)))

    def status(self) -> dict[str, Any]:
        """Return credential-free observability for expiry and renewal outcome."""
        with self._lock:
            return {
                "session_expires_at": _iso_utc(self.session_expires_at),
                "renew_at": _iso_utc(self._renew_at),
                "renewal_window_seconds": int(self.renewal_window_seconds),
                "consecutive_failures": self._consecutive_failures,
                "next_attempt_at": _iso_utc(self._next_attempt_at or None),
                "last_renewed_at": _iso_utc(self._last_renewed_at),
                "last_outcome": self._last_outcome,
                "running": bool(self._thread is not None and self._thread.is_alive()),
            }


_MANAGER_LOCK = threading.Lock()
_MANAGERS: dict[tuple[str, str, str, str], DirectorWorkloadSessionManager] = {}


def _proactive_renewal_enabled() -> bool:
    value = os.getenv("KDO_DIRECTOR_WORKLOAD_PROACTIVE_RENEWAL_ENABLED", "true")
    return str(value).strip().lower() not in {"0", "false", "no", "off"}


def get_director_workload_session_manager(
    *,
    workspace_id: str,
    client: DirectorWorkloadClient | None = None,
    start: bool = True,
) -> DirectorWorkloadSessionManager:
    """Return the process-level manager for one Director identity.

    The client (and therefore the cached token and known session expiry) is
    reused across dispatches so proactive renewal can be scheduled. Test
    doubles that lack the standard client attributes are never cached and
    never start a background thread.
    """
    from_env = client is None
    if from_env:
        # The environment-configured client is stable per process/workspace.
        # Check the cache before constructing a client so dispatches reuse the
        # same token and known session expiry.
        env_key = ("env", str(workspace_id), "", "")
        with _MANAGER_LOCK:
            manager = _MANAGERS.get(env_key)
        if manager is not None:
            if start and _proactive_renewal_enabled():
                manager.start()
            return manager
        client = DirectorWorkloadClient.from_environment(workspace_id=workspace_id)
    origin = getattr(client, "origin", None)
    agent_id = getattr(client, "agent_id", None)
    public_jwk = getattr(client, "public_jwk", None)
    key_x = public_jwk.get("x") if isinstance(public_jwk, Mapping) else None
    if not (origin and agent_id and key_x):
        return DirectorWorkloadSessionManager(client)
    cache_key = (str(origin), str(workspace_id), str(agent_id), str(key_x))
    with _MANAGER_LOCK:
        manager = _MANAGERS.get(cache_key)
        if manager is None:
            # Retire a stale manager for the same identity after a key rotation.
            for stale_key in [k for k in _MANAGERS if k[:3] == cache_key[:3] and k != cache_key]:
                _MANAGERS.pop(stale_key).stop()
            manager = DirectorWorkloadSessionManager(client)
            _MANAGERS[cache_key] = manager
            if from_env:
                _MANAGERS[("env", str(workspace_id), "", "")] = manager
    if start and _proactive_renewal_enabled():
        manager.start()
    return manager


def peek_director_workload_session_manager(
    *,
    workspace_id: str,
    client: DirectorWorkloadClient,
) -> DirectorWorkloadSessionManager | None:
    """Return the cached manager for one identity without creating or starting one."""
    origin = getattr(client, "origin", None)
    agent_id = getattr(client, "agent_id", None)
    public_jwk = getattr(client, "public_jwk", None)
    key_x = public_jwk.get("x") if isinstance(public_jwk, Mapping) else None
    if not (origin and agent_id and key_x):
        return None
    with _MANAGER_LOCK:
        return _MANAGERS.get(
            (str(origin), str(workspace_id), str(agent_id), str(key_x))
        )


def stop_director_workload_session_managers(*, timeout: float = 5.0) -> None:
    """Stop and clear all process-level managers (host shutdown hook)."""
    with _MANAGER_LOCK:
        managers = list(_MANAGERS.values())
        _MANAGERS.clear()
    for manager in managers:
        manager.stop(timeout=timeout)


def start_director_workload_session_supervisor(
    *,
    service_mode: str,
    default_workspace_id: str = "",
    log: logging.Logger | None = None,
) -> DirectorWorkloadSessionManager | None:
    """Start the process-level renewal supervisor during application boot.

    It runs only when the service mode supports the Director and the existing
    workload dispatch is explicitly enabled and fully configured. Any missing
    configuration fails closed: the reason is logged without values and boot
    continues. The canonical workspace is ``DEFAULT_WORKSPACE_ID``.
    """
    log = log or logger
    mode = str(service_mode or "").strip().lower()
    if mode not in DIRECTOR_SERVICE_MODES:
        log.info(
            "%s reason=service_mode_not_director mode=%s",
            SESSION_SUPERVISOR_SKIPPED_EVENT,
            mode or "unset",
        )
        return None
    if os.getenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "").strip().lower() != "true":
        log.info("%s reason=dispatch_not_enabled", SESSION_SUPERVISOR_SKIPPED_EVENT)
        return None
    if not _proactive_renewal_enabled():
        log.info("%s reason=proactive_renewal_disabled", SESSION_SUPERVISOR_SKIPPED_EVENT)
        return None
    workspace = str(default_workspace_id or os.getenv("DEFAULT_WORKSPACE_ID", "")).strip()
    required = {
        "DEFAULT_WORKSPACE_ID": workspace,
        "KDO_DIRECTOR_WORKLOAD_AGENT_ID": os.getenv("KDO_DIRECTOR_WORKLOAD_AGENT_ID", ""),
        "KDO_DIRECTOR_AGENT_PROOF_KEY_B64": os.getenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", ""),
        "KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN": os.getenv("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN", ""),
    }
    missing = [name for name, value in required.items() if not str(value).strip()]
    if missing:
        log.warning(
            "%s reason=configuration_missing missing=%s",
            SESSION_SUPERVISOR_SKIPPED_EVENT,
            ",".join(missing),
        )
        return None
    try:
        manager = get_director_workload_session_manager(workspace_id=workspace)
    except Exception as exc:
        log.warning(
            "%s reason=%s",
            SESSION_SUPERVISOR_FAILED_EVENT,
            _safe_reason(exc),
        )
        return None
    log.info(
        "%s workspace_id=%s running=%s",
        SESSION_SUPERVISOR_STARTED_EVENT,
        workspace,
        bool(manager.status().get("running")),
    )
    return manager


__all__ = [
    "DIRECTOR_SERVICE_MODES",
    "DirectorWorkloadClient",
    "DirectorWorkloadDispatchError",
    "DirectorWorkloadSessionManager",
    "SESSION_BOOTSTRAP_FAILED_EVENT",
    "SESSION_BOOTSTRAP_SUCCEEDED_EVENT",
    "SESSION_RENEWAL_FAILED_EVENT",
    "SESSION_RENEWED_EVENT",
    "SESSION_SUPERVISOR_FAILED_EVENT",
    "SESSION_SUPERVISOR_SKIPPED_EVENT",
    "SESSION_SUPERVISOR_STARTED_EVENT",
    "get_director_workload_session_manager",
    "peek_director_workload_session_manager",
    "start_director_workload_session_supervisor",
    "stop_director_workload_session_managers",
]
