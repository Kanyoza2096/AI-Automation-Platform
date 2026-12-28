"""Temporary, revocable Design/Preview-only access for workforce inference review.

The access path authorizes one read-only workforce preview for one fixed
workspace and one fixed mission. It adds no authority: it never admits a
mission, approves a task, executes a task, spawns an agent, dispatches work,
mutates mission state, or publishes anything.

Every decision is written to the canonical ``audit_logs`` table through
``core.audit_service.AuditService``. Access requires all of:

* the opt-in server flag ``KDO_DIRECTOR_WORKFORCE_PREVIEW_ACCESS_ENABLED``,
* a verified human principal whose canonical ``RequestContext`` is bound to
  ``PREVIEW_ACCESS_WORKSPACE_ID``,
* the dedicated permission ``PREVIEW_ACCESS_PERMISSION``,
* the mission in the URL equal to ``PREVIEW_ACCESS_MISSION_ID``.

The caller cannot supply a workspace: it is always read from the verified
request context. Machine credentials (master/service tokens, workload grants)
are rejected even when they authenticate successfully.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable

logger = logging.getLogger("kanyoza.director.workforce.preview_access")

PREVIEW_ACCESS_ENABLED_ENV = "KDO_DIRECTOR_WORKFORCE_PREVIEW_ACCESS_ENABLED"
PREVIEW_ACCESS_RATE_LIMIT_ENV = "KDO_DIRECTOR_WORKFORCE_PREVIEW_ACCESS_RATE_LIMIT_PER_MINUTE"
PREVIEW_ACCESS_MAX_BODY_BYTES_ENV = "KDO_DIRECTOR_WORKFORCE_PREVIEW_ACCESS_MAX_BODY_BYTES"

# Fixed target. Neither value is read from the request or the environment, so a
# deployment cannot widen the temporary scope by changing configuration.
PREVIEW_ACCESS_WORKSPACE_ID = "ws-e6eb6528d5b9"
PREVIEW_ACCESS_MISSION_ID = "mission_9d3eb02b590b51af5d65"

PREVIEW_ACCESS_PERMISSION = "director:workforce:preview"
PREVIEW_ACCESS_ROLES = frozenset({"operator", "admin", "owner"})
PREVIEW_ACCESS_ROUTE = (
    "POST /missions/{mission_id}/orchestration/workforce/preview-access"
)

DEFAULT_RATE_LIMIT_PER_MINUTE = 6
MAX_RATE_LIMIT_PER_MINUTE = 60
DEFAULT_MAX_BODY_BYTES = 64 * 1024
MIN_MAX_BODY_BYTES = 1024
MAX_MAX_BODY_BYTES = 1024 * 1024

AUDIT_ALLOWED_EVENT = "director_workforce_preview_access_allowed"
AUDIT_DENIED_EVENT = "director_workforce_preview_access_denied"
AUDIT_RESOURCE = "director_workforce_preview_access"

_IDENTIFIER_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


class PreviewAccessDenied(Exception):
    """A safe, bounded refusal with a machine-readable reason code."""

    def __init__(self, reason: str, status_code: int, detail: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code
        self.detail = detail


class PreviewRequestBodyTooLarge(PreviewAccessDenied):
    def __init__(self, limit: int) -> None:
        super().__init__(
            "request_too_large",
            413,
            "Workforce preview request body is too large",
        )
        self.limit = limit


@dataclass(frozen=True)
class PreviewAccessPrincipal:
    actor_id: str
    workspace_id: str
    role: str
    correlation_id: str


def preview_access_enabled() -> bool:
    """Return True only when an operator explicitly enabled the access path."""
    return (os.getenv(PREVIEW_ACCESS_ENABLED_ENV, "") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _bounded_env_int(name: str, *, default: int, minimum: int, maximum: int) -> int:
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, value))


def preview_access_rate_limit_per_minute() -> int:
    return _bounded_env_int(
        PREVIEW_ACCESS_RATE_LIMIT_ENV,
        default=DEFAULT_RATE_LIMIT_PER_MINUTE,
        minimum=1,
        maximum=MAX_RATE_LIMIT_PER_MINUTE,
    )


def preview_access_max_body_bytes() -> int:
    return _bounded_env_int(
        PREVIEW_ACCESS_MAX_BODY_BYTES_ENV,
        default=DEFAULT_MAX_BODY_BYTES,
        minimum=MIN_MAX_BODY_BYTES,
        maximum=MAX_MAX_BODY_BYTES,
    )


def _safe_identifier(value: Any) -> str | None:
    candidate = str(value or "").strip()
    return candidate if _IDENTIFIER_PATTERN.fullmatch(candidate) else None


def _audit_actor(value: Any) -> str:
    """Return a bounded actor label; never emit an unvalidated string."""
    candidate = str(value or "").strip()
    if not candidate:
        return "anonymous"
    safe = _safe_identifier(candidate)
    if safe:
        return safe
    digest = hashlib.sha256(candidate.encode("utf-8", "ignore")).hexdigest()[:12]
    return f"principal-{digest}"


def correlation_id_for(request: Any, context: Any) -> str:
    """Prefer the verified context correlation, then the request header."""
    candidate = str(getattr(context, "correlation_id", "") or "").strip()
    if not candidate and request is not None:
        headers = getattr(request, "headers", None) or {}
        candidate = str(
            headers.get("X-Correlation-ID") or headers.get("X-Request-ID") or ""
        ).strip()
    return _safe_identifier(candidate) or uuid.uuid4().hex[:16]


def authorize_preview_access(
    *, context: Any, identity: Any, mission_id: str, correlation_id: str
) -> PreviewAccessPrincipal:
    """Resolve the verified principal for the fixed workspace and mission.

    A directly authenticated Supabase JWT identity and a KCPG-signed human
    envelope are both accepted because the canonical middleware binds the same
    immutable ``RequestContext`` for either. No other credential type is
    accepted, and no caller-supplied workspace is read.
    """
    metadata = getattr(context, "metadata", None) if context is not None else None
    directly_verified = bool(getattr(identity, "valid", False))
    gateway_verified = (
        isinstance(metadata, Mapping)
        and metadata.get("authority_source") == "verified_kcpg_hmac"
    )
    if context is None or not (directly_verified or gateway_verified):
        raise PreviewAccessDenied(
            "authentication_required",
            401,
            "A verified human workspace identity is required",
        )

    principal_type = str(getattr(context, "principal_type", "") or "").strip().lower()
    auth_method = str(getattr(context, "auth_method", "") or "").strip().lower()
    if (
        principal_type != "human"
        or auth_method != "supabase_jwt"
        or bool(getattr(context, "species_privileges", False))
    ):
        raise PreviewAccessDenied(
            "human_workspace_identity_required",
            403,
            "A verified human workspace identity is required",
        )

    actor_id = str(getattr(context, "principal_id", "") or "").strip()[:128]
    workspace_id = str(getattr(context, "workspace_id", "") or "").strip()
    if not actor_id or not workspace_id:
        raise PreviewAccessDenied(
            "human_workspace_identity_required",
            403,
            "A verified human workspace identity is required",
        )

    if workspace_id != PREVIEW_ACCESS_WORKSPACE_ID:
        raise PreviewAccessDenied(
            "workspace_not_permitted",
            403,
            "Workforce preview access is limited to the configured workspace",
        )

    role = str(getattr(context, "role", "viewer") or "viewer").strip().lower()
    has_permission = getattr(context, "has_permission", None)
    if (
        role not in PREVIEW_ACCESS_ROLES
        or not callable(has_permission)
        or not bool(has_permission(PREVIEW_ACCESS_PERMISSION))
    ):
        raise PreviewAccessDenied(
            "permission_required",
            403,
            f"Workforce preview access requires the {PREVIEW_ACCESS_PERMISSION} permission",
        )

    if str(mission_id or "").strip() != PREVIEW_ACCESS_MISSION_ID:
        raise PreviewAccessDenied(
            "mission_not_permitted",
            403,
            "Workforce preview access is limited to the configured mission",
        )

    return PreviewAccessPrincipal(
        actor_id=actor_id,
        workspace_id=workspace_id,
        role=role,
        correlation_id=correlation_id,
    )


def build_audit_entry(
    *,
    allowed: bool,
    reason: str,
    actor_id: str | None,
    workspace_id: str | None,
    mission_id: str | None,
    correlation_id: str,
    role: str | None = None,
    http_status: int | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one bounded audit record without request payloads or secrets."""
    metadata: dict[str, Any] = {
        "route": PREVIEW_ACCESS_ROUTE,
        "reason": _safe_identifier(reason) or "unknown",
        "http_status": int(http_status) if http_status is not None else None,
        "role": _safe_identifier(role),
        "feature_flag": PREVIEW_ACCESS_ENABLED_ENV,
        "feature_enabled": preview_access_enabled(),
        "authority": "advisory_only",
        "execution_authority_granted": False,
        "mission_admission_allowed": False,
        "task_execution_allowed": False,
        "agent_spawn_allowed": False,
        "dispatch_allowed": False,
        "mutation_allowed": False,
        "publish_allowed": False,
    }
    if extra:
        for key, value in extra.items():
            if not isinstance(key, str) or not re.fullmatch(r"[a-z_]{1,64}", key):
                continue
            if isinstance(value, bool) or isinstance(value, int):
                metadata[key] = value
            elif isinstance(value, str) and _IDENTIFIER_PATTERN.fullmatch(value):
                metadata[key] = value
    return {
        "action": AUDIT_ALLOWED_EVENT if allowed else AUDIT_DENIED_EVENT,
        "resource": AUDIT_RESOURCE,
        "resource_id": _safe_identifier(mission_id),
        "actor": _audit_actor(actor_id),
        "workspace_id": _safe_identifier(workspace_id),
        "result": "success" if allowed else "denied",
        "correlation_id": correlation_id,
        "metadata": metadata,
    }


def _default_audit_sink(entry: dict[str, Any]) -> None:
    from core.audit_service import audit_service

    audit_service.log(**entry)


async def record_preview_access(
    *,
    allowed: bool,
    reason: str,
    actor_id: str | None,
    workspace_id: str | None,
    mission_id: str | None,
    correlation_id: str,
    role: str | None = None,
    http_status: int | None = None,
    extra: Mapping[str, Any] | None = None,
    sink: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    """Persist one access decision through the canonical audit convention."""
    entry = build_audit_entry(
        allowed=allowed,
        reason=reason,
        actor_id=actor_id,
        workspace_id=workspace_id,
        mission_id=mission_id,
        correlation_id=correlation_id,
        role=role,
        http_status=http_status,
        extra=extra,
    )
    writer = sink or _default_audit_sink
    try:
        await asyncio.to_thread(writer, entry)
    except Exception:
        logger.warning(
            "director_workforce_preview_access_audit_failed reason=%s correlation_id=%s",
            entry["metadata"]["reason"],
            correlation_id,
        )
    log = logger.info if allowed else logger.warning
    log(
        "director_workforce_preview_access outcome=%s reason=%s actor=%s "
        "workspace=%s mission=%s correlation_id=%s http_status=%s",
        "allowed" if allowed else "denied",
        entry["metadata"]["reason"],
        entry["actor"],
        entry["workspace_id"],
        entry["resource_id"],
        correlation_id,
        entry["metadata"]["http_status"],
    )


async def read_bounded_json_body(request: Any, limit: int) -> dict[str, Any]:
    """Read the request body with a hard streaming size bound."""
    declared = getattr(request, "headers", {}).get("content-length")
    if declared:
        try:
            if int(declared) > limit:
                raise PreviewRequestBodyTooLarge(limit)
        except ValueError as exc:
            raise PreviewAccessDenied(
                "invalid_content_length", 400, "Invalid Content-Length header"
            ) from exc

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise PreviewRequestBodyTooLarge(limit)
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise PreviewAccessDenied(
            "invalid_json_body", 400, "Request body must be valid JSON"
        ) from exc
    if not isinstance(payload, dict):
        raise PreviewAccessDenied(
            "invalid_json_body", 400, "Request body must be a JSON object"
        )
    return payload


def rate_limit_key(principal: PreviewAccessPrincipal) -> str:
    return (
        "director:workforce_preview_access:"
        f"{principal.workspace_id}:{principal.actor_id}"
    )


__all__ = [
    "AUDIT_ALLOWED_EVENT",
    "AUDIT_DENIED_EVENT",
    "PREVIEW_ACCESS_ENABLED_ENV",
    "PREVIEW_ACCESS_MAX_BODY_BYTES_ENV",
    "PREVIEW_ACCESS_MISSION_ID",
    "PREVIEW_ACCESS_PERMISSION",
    "PREVIEW_ACCESS_RATE_LIMIT_ENV",
    "PREVIEW_ACCESS_ROLES",
    "PREVIEW_ACCESS_ROUTE",
    "PREVIEW_ACCESS_WORKSPACE_ID",
    "PreviewAccessDenied",
    "PreviewAccessPrincipal",
    "PreviewRequestBodyTooLarge",
    "authorize_preview_access",
    "build_audit_entry",
    "correlation_id_for",
    "preview_access_enabled",
    "preview_access_max_body_bytes",
    "preview_access_rate_limit_per_minute",
    "rate_limit_key",
    "read_bounded_json_body",
    "record_preview_access",
]
