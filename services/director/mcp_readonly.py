"""Read-only Director MCP bridge.

A narrow JSON-RPC 2.0 MCP surface (``initialize``, ``ping``, ``tools/list``,
``tools/call``) that lets an authenticated external client ask the real Director
about workspace missions, health, task status, evidence and review-only
proposals. It is deliberately not the System Testing MCP adapter: none of the
tools below call a testing engine or report test results as Director facts.

Design boundaries, all enforced here:

* Only five read tools, each mirroring one existing workspace-scoped Director
  GET route. Every tool delegates to the same store/runtime method the route
  calls, with ``workspace_id`` bound from the verified identity. There is no
  mutation, dispatch, admission, approval, execution, publishing, deployment or
  certification tool, and no global/platform status route.
* Identity is the KCPG-signed actor envelope (HMAC-SHA256 over timestamp,
  request id, workspace, actor, role and platform role) verified against
  ``KCPG_CONTEXT_SIGNING_SECRET``. The bearer token authenticates transport
  only. Caller-supplied headers never become authority: the workspace must be
  in the operator-owned ``KDO_DIRECTOR_MCP_WORKSPACES`` allowlist.
* Tenant scope follows KDO's single-level identity model: the workspace *is*
  the tenant (``models/workspace.py`` "Top-level tenant entity"; the engineering
  workload authorization and worker bootstrap reject any other pairing). The
  bridge therefore binds ``tenant_id`` to the verified signed workspace under
  ``TENANT_BINDING_CONVENTION``. The allowlist authorizes a workspace; it can
  never assert a *different* tenant, and every non-identity entry is rejected.
  No tenant is read from the request, from ``DEFAULT_WORKSPACE_ID``, from an
  engineering worker scope, or from any resource row.
* Fail closed on missing configuration, an unmapped workspace, an expired or
  replayed envelope, an unknown tool or any upstream error. Upstream exception
  text is never returned.
* Tool results carry the source route, workspace scope, tenant scope, a
  generated timestamp and the Director's authority posture (read-only, no
  execution/publish authority). Provider/model payloads and secret-shaped keys
  are stripped and all values are bounded.

Runtime activation is separate from this module: the route is gated by
``KDO_DIRECTOR_MCP_ENABLED`` (default off). Nothing here enables the feature,
mints identity, or changes Director authority.

Replay rejection and rate limiting use in-process state, so the bridge is
single-instance-only. When a multi-worker configuration is detected the adapter
fails closed; horizontal scaling requires a shared fail-closed store that this
bridge does not implement.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

logger = logging.getLogger("kdo.director.mcp_readonly")

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "kdo-director"
SERVER_VERSION = "1.0.0"
MAX_REQUEST_BYTES = 256_000
DEFAULT_RATE_LIMIT_PER_MINUTE = 60
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_LIMIT = 50
SIGNATURE_MAX_AGE_SECONDS = 300

ENABLED_ENV = "KDO_DIRECTOR_MCP_ENABLED"
TOKEN_ENV = "KDO_DIRECTOR_MCP_TOKEN"
WORKSPACES_ENV = "KDO_DIRECTOR_MCP_WORKSPACES"
RATE_LIMIT_ENV = "KDO_DIRECTOR_MCP_RATE_LIMIT_PER_MINUTE"
TIMEOUT_ENV = "KDO_DIRECTOR_MCP_TIMEOUT_SECONDS"
KCPG_SIGNING_SECRET_ENV = "KCPG_CONTEXT_SIGNING_SECRET"

# Replay rejection and rate limiting use in-process dictionaries. They are
# correct only while exactly one process serves the bridge, so the adapter
# refuses to serve when a multi-worker configuration is detected. Horizontal
# scaling needs a shared fail-closed store, which this bridge does not have.
REPLAY_RATE_LIMIT_SCOPE = "process_local"
WORKER_COUNT_ENV_VARS = ("WEB_CONCURRENCY", "GUNICORN_WORKERS", "UVICORN_WORKERS")

VALID_WORKSPACE_ROLES = frozenset({"viewer", "operator", "admin", "owner"})
VALID_PLATFORM_ROLES = frozenset({"", "super_admin"})

# KDO identity model: a workspace is the tenant root, so the tenant identifier
# of a workspace is the workspace identifier. This is encoded in the platform's
# live identity paths (engineering workload authorization, worker bootstrap,
# console provider, system-testing scope) and is what this bridge binds to.
TENANT_BINDING_CONVENTION = "workspace_identity"
# Scopes that exist in the Director for platform-wide or unbound work. They are
# not tenant workspaces and are never serveable through this bridge.
RESERVED_NON_WORKSPACE_SCOPES = frozenset({"platform", "unbound", "legacy_unclassified"})

# Codes that are transport/authorization/argument failures and therefore stay
# JSON-RPC errors. Everything else raised while serving a tool becomes an
# ``isError`` tool result so the caller keeps the tool context.
_PROTOCOL_ERROR_CODES = frozenset({-32600, -32601, -32602, -32001, -32002, -32029})

# Secret-shaped keys are never returned. ``signature`` is included because the
# verification record carries Ed25519 signatures that are evidence, not a
# public contract, and the MCP surface does not need them.
_SECRET_KEY = re.compile(
    r"(?i)(secret|token|password|passwd|authorization|api[_-]?key|private[_-]?key|"
    r"credential|dsn|connection[_-]?string|signature|signer[_-]?key)"
)
# Raw model/provider transport payloads are not Director evidence.
_PROVIDER_PAYLOAD_KEYS = frozenset(
    {
        "raw_response",
        "raw_completion",
        "provider_payload",
        "model_payload",
        "prompt",
        "messages",
        "completion",
        "choices",
        "logprobs",
    }
)


class McpError(Exception):
    """JSON-RPC error raised inside the bridge."""

    def __init__(self, code: int, message: str, data: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = dict(data or {})


class DirectorReadUnavailable(Exception):
    """The Director read path cannot serve the request (no runtime/storage)."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


@dataclass(frozen=True)
class DirectorMcpPrincipal:
    tenant_id: str
    workspace_id: str
    actor_id: str
    role: str
    request_id: str


def director_mcp_enabled() -> bool:
    return str(os.getenv(ENABLED_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}


def _schema(properties: Mapping[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": dict(properties),
        "required": list(required),
        "additionalProperties": False,
    }


_READ_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "director_list_missions",
        "description": (
            "List durable Director missions in the caller workspace, newest activity "
            "first. Metadata only; no task bodies or provider payloads."
        ),
        "inputSchema": _schema(
            {
                "limit": {"type": "integer", "minimum": 1, "maximum": DEFAULT_MAX_LIMIT, "default": 25},
                "offset": {"type": "integer", "minimum": 0, "maximum": 100000, "default": 0},
            }
        ),
        "annotations": dict(_READ_ANNOTATIONS),
    },
    {
        "name": "director_mission_health",
        "description": (
            "Return the version-bound, read-only health projection for one workspace "
            "mission. Never retries or dispatches."
        ),
        "inputSchema": _schema(
            {
                "mission_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "expected_version": {"type": "integer", "minimum": 0},
                "stale_after_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 86400},
            },
            required=("mission_id",),
        ),
        "annotations": dict(_READ_ANNOTATIONS),
    },
    {
        "name": "director_task_status",
        "description": (
            "Return the canonical status of one mission task in the caller workspace. "
            "Status only; this is not a verified business outcome."
        ),
        "inputSchema": _schema(
            {
                "mission_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "task_id": {"type": "string", "minLength": 1, "maxLength": 128},
            },
            required=("mission_id", "task_id"),
        ),
        "annotations": dict(_READ_ANNOTATIONS),
    },
    {
        "name": "director_task_evidence",
        "description": (
            "Return canonical task evidence plus indexed advisory swarm contributions "
            "for one mission task. Read-only; no execution authority is granted."
        ),
        "inputSchema": _schema(
            {
                "mission_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "task_id": {"type": "string", "minLength": 1, "maxLength": 128},
            },
            required=("mission_id", "task_id"),
        ),
        "annotations": dict(_READ_ANNOTATIONS),
    },
    {
        "name": "director_list_proposals",
        "description": (
            "List review-only scheduled mission proposals for the caller workspace. "
            "Admission is still required and no external action authority is granted."
        ),
        "inputSchema": _schema(
            {
                "limit": {"type": "integer", "minimum": 1, "maximum": DEFAULT_MAX_LIMIT, "default": 25},
                "offset": {"type": "integer", "minimum": 0, "maximum": 100000, "default": 0},
            }
        ),
        "annotations": dict(_READ_ANNOTATIONS),
    },
]

TOOL_BY_NAME: dict[str, dict[str, Any]] = {tool["name"]: tool for tool in MCP_TOOLS}


def _args_digest(arguments: Mapping[str, Any]) -> str:
    encoded = json.dumps(dict(arguments), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _sanitize(
    value: Any,
    *,
    depth: int = 0,
    max_depth: int = 6,
    max_items: int = 50,
    max_str: int = 2000,
) -> Any:
    """Bound a value and strip secret-shaped and provider-payload keys."""
    if depth >= max_depth:
        return "<truncated>"
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for index, (raw_key, item) in enumerate(value.items()):
            if index >= max_items:
                result["_truncated_keys"] = True
                break
            key = str(raw_key)
            if _SECRET_KEY.search(key) or key.lower() in _PROVIDER_PAYLOAD_KEYS:
                continue
            result[key[:128]] = _sanitize(
                item, depth=depth + 1, max_depth=max_depth, max_items=max_items, max_str=max_str
            )
        return result
    if isinstance(value, (list, tuple)):
        items = list(value)
        bounded = [
            _sanitize(item, depth=depth + 1, max_depth=max_depth, max_items=max_items, max_str=max_str)
            for item in items[:max_items]
        ]
        if len(items) > max_items:
            bounded.append(f"<truncated:{len(items) - max_items}>")
        return bounded
    if isinstance(value, str):
        return value if len(value) <= max_str else value[:max_str] + "…"
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    return str(value)[:max_str]


def _int_arg(
    arguments: Mapping[str, Any], name: str, *, default: int, minimum: int, maximum: int
) -> int:
    raw = arguments.get(name, default)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise McpError(-32602, f"{name}_must_be_integer")
    if raw < minimum or raw > maximum:
        raise McpError(-32602, f"{name}_out_of_range", {"minimum": minimum, "maximum": maximum})
    return raw


def _str_arg(arguments: Mapping[str, Any], name: str, *, max_length: int = 128) -> str:
    raw = arguments.get(name)
    if not isinstance(raw, str) or not raw.strip():
        raise McpError(-32602, f"{name}_required")
    value = raw.strip()
    if len(value) > max_length:
        raise McpError(-32602, f"{name}_too_long", {"max_length": max_length})
    return value


def _optional_int_arg(arguments: Mapping[str, Any], name: str, *, minimum: int) -> int | None:
    if name not in arguments or arguments[name] is None:
        return None
    raw = arguments[name]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < minimum:
        raise McpError(-32602, f"{name}_must_be_integer_at_least_{minimum}")
    return raw


def _optional_float_arg(
    arguments: Mapping[str, Any], name: str, *, minimum_exclusive: float, maximum: float
) -> float | None:
    if name not in arguments or arguments[name] is None:
        return None
    raw = arguments[name]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise McpError(-32602, f"{name}_must_be_number")
    value = float(raw)
    if value <= minimum_exclusive or value > maximum:
        raise McpError(-32602, f"{name}_out_of_range")
    return value


class DirectorReadGateway:
    """Read-only gateway over the live Director mission runtime.

    Each method mirrors one existing workspace-scoped Director GET route and
    calls the same runtime/store method with ``workspace_id`` supplied by the
    caller (which the adapter derives from verified identity). It never writes,
    dispatches, retries or publishes.
    """

    def __init__(
        self,
        *,
        get_runtime: Callable[[], Any],
        director: Any,
        max_limit: int = DEFAULT_MAX_LIMIT,
    ) -> None:
        self._get_runtime = get_runtime
        self._director = director
        self._max_limit = int(max_limit)

    async def _runtime(self) -> Any:
        try:
            runtime = await asyncio.to_thread(self._get_runtime)
        except Exception as exc:  # includes FastAPI 404 when runtime is disabled
            raise DirectorReadUnavailable("director_mission_runtime_unavailable") from exc
        if runtime is None:
            raise DirectorReadUnavailable("director_mission_runtime_unavailable")
        return runtime

    async def list_missions(self, *, workspace_id: str, limit: int, offset: int) -> dict[str, Any]:
        runtime = await self._runtime()
        result = await runtime.store.list_workspace_missions(
            workspace_id=workspace_id, limit=limit, offset=offset
        )
        return {
            "missions": _sanitize(result.get("missions") or []),
            "limit": result.get("limit"),
            "offset": result.get("offset"),
            "has_more": bool(result.get("has_more")),
            "next_offset": result.get("next_offset"),
        }

    async def mission_health(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        expected_version: int | None,
        stale_after_seconds: float | None,
    ) -> dict[str, Any]:
        from .orchestration.runtime import MissionRuntimeConflict, MissionRuntimeNotFound

        runtime = await self._runtime()
        try:
            assessment = await runtime.assess_mission_health(
                mission_id=mission_id,
                workspace_id=workspace_id,
                expected_version=expected_version,
                stale_after_seconds=(
                    float(stale_after_seconds) if stale_after_seconds is not None else 300.0
                ),
            )
        except MissionRuntimeNotFound as exc:
            raise McpError(-32003, "mission_not_found") from exc
        except MissionRuntimeConflict as exc:
            raise McpError(-32004, "mission_version_conflict") from exc
        except ValueError as exc:
            raise McpError(-32602, "invalid_mission_health_arguments") from exc
        return _sanitize(assessment.to_dict())

    async def _scoped_snapshot(self, *, workspace_id: str, mission_id: str) -> Any:
        from .orchestration.runtime import MissionRuntimeNotFound

        runtime = await self._runtime()
        try:
            return runtime, await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
        except MissionRuntimeNotFound as exc:
            raise McpError(-32003, "mission_not_found") from exc

    async def task_status(
        self, *, workspace_id: str, mission_id: str, task_id: str
    ) -> dict[str, Any]:
        runtime, snapshot = await self._scoped_snapshot(
            workspace_id=workspace_id, mission_id=mission_id
        )
        if task_id not in set(snapshot.task_ids):
            raise McpError(-32003, "task_not_found")
        task = await runtime.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not isinstance(task, Mapping):
            raise McpError(-32003, "task_not_found")
        payload = task.get("payload") if isinstance(task.get("payload"), Mapping) else {}
        return {
            "mission_id": mission_id,
            "mission_version": snapshot.version,
            "mission_status": snapshot.status,
            "task_id": task_id,
            "task_status": task.get("status"),
            "task_capability": payload.get("capability"),
            "note": "Task status is not proof of a verified business outcome.",
        }

    async def task_evidence(
        self, *, workspace_id: str, mission_id: str, task_id: str
    ) -> dict[str, Any]:
        runtime, snapshot = await self._scoped_snapshot(
            workspace_id=workspace_id, mission_id=mission_id
        )
        if task_id not in set(snapshot.task_ids):
            raise McpError(-32003, "task_not_found")
        task = await runtime.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not isinstance(task, Mapping):
            raise McpError(-32003, "task_not_found")
        payload = task.get("payload") if isinstance(task.get("payload"), Mapping) else {}
        state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, Mapping) else {}
        task_results = state.get("task_results")
        task_result = (
            task_results.get(task_id)
            if isinstance(task_results, Mapping) and isinstance(task_results.get(task_id), Mapping)
            else {}
        )
        return {
            "mission_id": mission_id,
            "mission_version": snapshot.version,
            "task_id": task_id,
            "task_status": task.get("status"),
            "task_capability": payload.get("capability"),
            "task_result": _sanitize(task_result),
            "agent_contributions": _sanitize(list(task_result.get("agent_contributions") or [])),
        }

    async def list_proposals(self, *, workspace_id: str, limit: int, offset: int) -> dict[str, Any]:
        store = getattr(self._director, "store", None)
        supabase = getattr(store, "supabase", None) if store is not None else None
        if supabase is None:
            raise DirectorReadUnavailable("scheduled_proposal_storage_unavailable")
        query = (
            supabase.table("director_scheduled_mission_proposals")
            .select("proposal_id,request_id,brand_id,status,payload,created_at,updated_at")
            .eq("workspace_id", workspace_id)
            .order("created_at", desc=True)
            .range(offset, offset + limit - 1)
        )
        result = await asyncio.to_thread(lambda: query.execute())
        return {
            "proposals": _sanitize(list(getattr(result, "data", None) or [])),
            "limit": limit,
            "offset": offset,
            "admission_required": True,
            "external_action_authority_granted": False,
        }


class DirectorMcpAdapter:
    """JSON-RPC MCP adapter for the read-only Director bridge."""

    def __init__(
        self,
        *,
        gateway: DirectorReadGateway,
        token: str,
        signing_secret: str,
        workspace_tenants: Mapping[str, str],
        rate_limit_per_minute: int = DEFAULT_RATE_LIMIT_PER_MINUTE,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_limit: int = DEFAULT_MAX_LIMIT,
        worker_count: int = 1,
    ) -> None:
        self.gateway = gateway
        self.token = str(token or "").strip()
        self.signing_secret = str(signing_secret or "")
        allowed, rejected = _validated_identity_bindings(workspace_tenants)
        self.workspace_tenants = allowed
        self.rejected_workspace_bindings = rejected
        self.tenant_binding_convention = TENANT_BINDING_CONVENTION
        self.tenant_binding_source = "signed_kcpg_workspace"
        self.rate_limit_per_minute = max(1, int(rate_limit_per_minute))
        self.timeout_seconds = max(0.5, float(timeout_seconds))
        self.max_limit = max(1, int(max_limit))
        self.worker_count = max(1, int(worker_count))
        self.replay_rate_limit_scope = REPLAY_RATE_LIMIT_SCOPE
        self.single_instance_only = True
        self._lock = asyncio.Lock()
        self._used_nonces: dict[str, float] = {}
        self._rate_windows: dict[str, list[float]] = {}
        if rejected:
            logger.warning(
                "director_mcp_tenant_binding_rejected convention=%s bindings=%s",
                TENANT_BINDING_CONVENTION,
                ",".join(f"{workspace}:{reason}" for workspace, reason in sorted(rejected.items())),
            )
        if self.worker_count > 1:
            logger.warning(
                "director_mcp_process_local_state unsupported worker_count=%s "
                "replay_rate_limit_scope=%s single_instance_only=true",
                self.worker_count,
                self.replay_rate_limit_scope,
            )

    # -- authentication -----------------------------------------------------
    def _verify_identity(self, headers: Mapping[str, Any] | None) -> DirectorMcpPrincipal:
        lowered = {str(key).lower(): str(value) for key, value in dict(headers or {}).items()}

        if not self.token:
            raise McpError(-32001, "mcp_not_configured")
        scheme, _, presented = str(lowered.get("authorization", "")).partition(" ")
        if scheme.lower() != "bearer" or not presented.strip():
            raise McpError(-32001, "bearer_token_required")
        if not hmac.compare_digest(presented.strip(), self.token):
            raise McpError(-32001, "invalid_bearer_token")

        if len(self.signing_secret) < 32:
            raise McpError(-32001, "kcpg_signing_not_configured")

        names = {
            "timestamp": "x-kcpg-context-timestamp",
            "request_id": "x-kcpg-context-request-id",
            "workspace_id": "x-kcpg-context-workspace-id",
            "actor_id": "x-kcpg-context-actor-id",
            "actor_role": "x-kcpg-context-actor-role",
            "platform_role": "x-kcpg-context-platform-role",
            "workload_htu": "x-kcpg-context-workload-htu",
            "signature": "x-kcpg-context-signature",
        }
        values = {key: lowered.get(header) for key, header in names.items()}
        required = ("timestamp", "request_id", "workspace_id", "actor_id", "actor_role", "signature")
        present = [values[key] is not None for key in required]
        if not any(present):
            raise McpError(-32001, "signed_kcpg_identity_required")
        if not all(present):
            raise McpError(-32001, "incomplete_signed_kcpg_identity")

        # A workload dispatch target has no meaning for a read-only bridge and is
        # signed under a different canonical form; refuse it explicitly.
        if values["workload_htu"] is not None:
            raise McpError(-32002, "workload_target_not_permitted")

        try:
            timestamp = int(str(values["timestamp"]))
        except (TypeError, ValueError) as exc:
            raise McpError(-32001, "invalid_identity_timestamp") from exc
        now_ms = int(time.time() * 1000)
        if abs(now_ms - timestamp) > SIGNATURE_MAX_AGE_SECONDS * 1000:
            raise McpError(-32001, "expired_identity_envelope")

        workspace_id = str(values["workspace_id"] or "").strip()
        actor_id = str(values["actor_id"] or "").strip()
        request_id = str(values["request_id"] or "").strip()
        actor_role = str(values["actor_role"] or "").strip().lower()
        platform_role = values["platform_role"]
        if not workspace_id or not actor_id or not request_id:
            raise McpError(-32001, "invalid_identity_claims")
        if len(workspace_id) > 256 or len(actor_id) > 256 or len(request_id) > 256:
            raise McpError(-32001, "identity_claim_too_long")
        if actor_role not in VALID_WORKSPACE_ROLES:
            raise McpError(-32002, "invalid_workspace_role")
        if platform_role is not None and str(platform_role).strip().lower() not in VALID_PLATFORM_ROLES:
            raise McpError(-32002, "invalid_platform_role")

        if _workspace_binding_rejection(workspace_id) is not None:
            # "platform", "unbound" and "legacy_unclassified" are Director
            # scopes, not tenant workspaces, and must never be served here.
            raise McpError(-32002, "workspace_scope_not_permitted")
        tenant_id = self.workspace_tenants.get(workspace_id)
        if not tenant_id:
            raise McpError(-32002, "workspace_not_authorized_for_mcp")
        if tenant_id != workspace_id:
            # Defense in depth: the binding is derived from the workspace, so a
            # mutated map must not let the bridge assert a foreign tenant.
            raise McpError(-32002, "workspace_tenant_identity_mismatch")

        canonical_parts = (
            str(values["timestamp"]),
            request_id,
            workspace_id,
            actor_id,
            actor_role,
        )
        canonical = (
            "|".join(canonical_parts + (str(platform_role),))
            if platform_role is not None
            else "|".join(canonical_parts)
        )
        expected = hmac.new(
            self.signing_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, str(values["signature"] or "")):
            raise McpError(-32001, "invalid_identity_signature")

        return DirectorMcpPrincipal(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            role=actor_role,
            request_id=request_id,
        )

    async def _admit(self, principal: DirectorMcpPrincipal) -> None:
        now = time.time()
        key = f"{principal.actor_id}:{principal.request_id}"
        async with self._lock:
            self._used_nonces = {item: expiry for item, expiry in self._used_nonces.items() if expiry >= now}
            if key in self._used_nonces:
                raise McpError(-32001, "replayed_identity_envelope")
            self._used_nonces[key] = now + SIGNATURE_MAX_AGE_SECONDS

            cutoff = now - 60.0
            window = [stamp for stamp in self._rate_windows.get(principal.actor_id, []) if stamp >= cutoff]
            if len(window) >= self.rate_limit_per_minute:
                self._rate_windows[principal.actor_id] = window
                raise McpError(-32029, "rate_limited")
            window.append(now)
            self._rate_windows[principal.actor_id] = window

    # -- tool dispatch ------------------------------------------------------
    async def _call_tool(
        self, params: Mapping[str, Any], principal: DirectorMcpPrincipal
    ) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise McpError(-32602, "tool_name_required")
        tool = TOOL_BY_NAME.get(name)
        if tool is None:
            raise McpError(-32601, "unknown_tool", {"tool": name})
        raw_arguments = params.get("arguments")
        if raw_arguments is None:
            raw_arguments = {}
        if not isinstance(raw_arguments, Mapping):
            raise McpError(-32602, "arguments_must_be_object")
        allowed = set(tool["inputSchema"]["properties"])
        unknown = set(raw_arguments) - allowed
        if unknown:
            raise McpError(-32602, "unknown_arguments", {"arguments": sorted(unknown)})
        arguments = dict(raw_arguments)

        handler = self._handlers().get(name)
        if handler is None:
            raise McpError(-32601, "unknown_tool", {"tool": name})
        try:
            data = await asyncio.wait_for(handler(principal, arguments), timeout=self.timeout_seconds)
        except McpError as exc:
            self._audit(principal, name, "error", arguments, exc.code)
            # Argument/protocol errors stay JSON-RPC errors. A failure while
            # serving the tool is reported as a tool result so the caller sees
            # the tool name and a bounded reason.
            if exc.code in _PROTOCOL_ERROR_CODES:
                raise
            return self._tool_error(exc.code, exc.message)
        except asyncio.TimeoutError:
            self._audit(principal, name, "error", arguments, -32006)
            return self._tool_error(-32006, "upstream_timeout")
        except DirectorReadUnavailable as exc:
            self._audit(principal, name, "error", arguments, -32006)
            return self._tool_error(-32006, exc.reason_code)
        except Exception:
            # Never surface store/driver text: it can embed DSNs and payloads.
            self._audit(principal, name, "error", arguments, -32603)
            return self._tool_error(-32603, "upstream_unavailable")

        self._audit(principal, name, "ok", arguments)
        return self._result_envelope(principal, name, data)

    @staticmethod
    def _tool_error(code: int, message: str) -> dict[str, Any]:
        error = {"code": code, "message": str(message)[:200]}
        return {
            "content": [{"type": "text", "text": json.dumps({"error": error}, sort_keys=True)}],
            "structuredContent": {"error": error},
            "isError": True,
        }

    def _result_envelope(
        self, principal: DirectorMcpPrincipal, tool: str, data: Mapping[str, Any]
    ) -> dict[str, Any]:
        payload = {
            "tool": tool,
            "source_route": _SOURCE_ROUTES[tool],
            "workspace_id": principal.workspace_id,
            "tenant_id": principal.tenant_id,
            "tenant_binding": self.tenant_binding_convention,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "read_only": True,
            "execution_authority_granted": False,
            "publish_authority_granted": False,
            "data": data,
        }
        return {
            "content": [{"type": "text", "text": json.dumps(payload, sort_keys=True, default=str)}],
            "structuredContent": payload,
            "isError": False,
        }

    def _handlers(
        self,
    ) -> dict[str, Callable[[DirectorMcpPrincipal, dict[str, Any]], Awaitable[dict[str, Any]]]]:
        async def list_missions(principal, args):
            return await self.gateway.list_missions(
                workspace_id=principal.workspace_id,
                limit=_int_arg(args, "limit", default=25, minimum=1, maximum=self.max_limit),
                offset=_int_arg(args, "offset", default=0, minimum=0, maximum=100_000),
            )

        async def mission_health(principal, args):
            return await self.gateway.mission_health(
                workspace_id=principal.workspace_id,
                mission_id=_str_arg(args, "mission_id"),
                expected_version=_optional_int_arg(args, "expected_version", minimum=0),
                stale_after_seconds=_optional_float_arg(
                    args, "stale_after_seconds", minimum_exclusive=0.0, maximum=86400.0
                ),
            )

        async def task_status(principal, args):
            return await self.gateway.task_status(
                workspace_id=principal.workspace_id,
                mission_id=_str_arg(args, "mission_id"),
                task_id=_str_arg(args, "task_id"),
            )

        async def task_evidence(principal, args):
            return await self.gateway.task_evidence(
                workspace_id=principal.workspace_id,
                mission_id=_str_arg(args, "mission_id"),
                task_id=_str_arg(args, "task_id"),
            )

        async def list_proposals(principal, args):
            return await self.gateway.list_proposals(
                workspace_id=principal.workspace_id,
                limit=_int_arg(args, "limit", default=25, minimum=1, maximum=self.max_limit),
                offset=_int_arg(args, "offset", default=0, minimum=0, maximum=100_000),
            )

        return {
            "director_list_missions": list_missions,
            "director_mission_health": mission_health,
            "director_task_status": task_status,
            "director_task_evidence": task_evidence,
            "director_list_proposals": list_proposals,
        }

    # -- audit --------------------------------------------------------------
    def _audit(
        self,
        principal: DirectorMcpPrincipal,
        tool: str,
        outcome: str,
        arguments: Mapping[str, Any],
        code: int | None = None,
    ) -> None:
        # Structured, payload-free. Never log header values, tokens or bodies.
        logger.info(
            "director_mcp_tool_call tool=%s actor=%s workspace=%s tenant=%s "
            "tenant_binding=%s outcome=%s arguments_sha256=%s argument_keys=%s "
            "error_code=%s",
            tool,
            principal.actor_id,
            principal.workspace_id,
            principal.tenant_id,
            self.tenant_binding_convention,
            outcome,
            _args_digest(arguments),
            ",".join(sorted(str(key) for key in arguments))[:200],
            code if code is not None else "",
        )

    def _audit_auth_failure(self, reason: str) -> None:
        logger.warning("director_mcp_auth_rejected reason_code=%s", reason)

    # -- JSON-RPC -----------------------------------------------------------
    async def handle(
        self, payload: Any, headers: Mapping[str, Any] | None = None
    ) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return self._error_response(None, -32600, "invalid_request")
        request_id = payload.get("id")
        if payload.get("jsonrpc") != "2.0":
            return self._error_response(request_id, -32600, "invalid_jsonrpc_version")
        method = payload.get("method")
        if not isinstance(method, str) or not method:
            return self._error_response(request_id, -32600, "invalid_method")

        try:
            principal = self._verify_identity(headers or {})
            if self.worker_count > 1:
                # Process-local replay/rate-limit state is unsafe across workers.
                raise McpError(-32001, "multi_worker_not_supported_process_local_state")
            await self._admit(principal)
            if method.startswith("notifications/"):
                return None
            if method == "initialize":
                result: Any = {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": (
                        "Read-only KDO Director bridge. Every tool is a workspace-scoped "
                        "GET projection. No dispatch, mutation, approval, execution or "
                        "publishing tool exists, and no tool grants authority."
                    ),
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": MCP_TOOLS}
            elif method == "tools/call":
                params = payload.get("params")
                if not isinstance(params, dict):
                    raise McpError(-32602, "params_must_be_object")
                result = await self._call_tool(params, principal)
            else:
                raise McpError(-32601, "method_not_found", {"method": method})
        except McpError as exc:
            if exc.code in {-32001, -32002, -32029}:
                self._audit_auth_failure(exc.message)
            return self._error_response(request_id, exc.code, exc.message, exc.data)
        except Exception:
            logger.warning("director_mcp_internal_error method=%s", method)
            return self._error_response(request_id, -32603, "internal_error")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _error_response(
        request_id: Any,
        code: int,
        message: str,
        data: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        error: dict[str, Any] = {"code": code, "message": message}
        if data:
            error["data"] = dict(data)
        return {"jsonrpc": "2.0", "id": request_id, "error": error}


_SOURCE_ROUTES = {
    "director_list_missions": "GET /director/missions",
    "director_mission_health": "GET /director/missions/{mission_id}/health",
    "director_task_status": "GET /director/missions/{mission_id}/orchestration/tasks/{task_id}/evidence",
    "director_task_evidence": "GET /director/missions/{mission_id}/orchestration/tasks/{task_id}/evidence",
    "director_list_proposals": "GET /director/scheduled-mission-proposals",
}


def _load_workspace_tenants(raw: str) -> dict[str, str]:
    """Parse the operator-owned workspace -> tenant allowlist. Fail closed."""
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, Mapping):
        return {}
    result: dict[str, str] = {}
    for workspace, tenant in parsed.items():
        workspace_id = str(workspace or "").strip()
        tenant_id = str(tenant or "").strip()
        if workspace_id and tenant_id:
            result[workspace_id] = tenant_id
    return result


def _workspace_binding_rejection(workspace_id: str) -> str | None:
    """Return a reason code when a scope may not carry a tenant binding."""
    if not workspace_id:
        return "workspace_id_required"
    if len(workspace_id) > 256:
        return "workspace_id_too_long"
    if workspace_id.lower() in RESERVED_NON_WORKSPACE_SCOPES:
        return "reserved_non_workspace_scope"
    return None


def _validated_identity_bindings(
    allowlist: Mapping[str, str] | None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Reduce an operator allowlist to identity tenant bindings.

    An entry authorizes its workspace only when the configured tenant is that
    same workspace, per ``TENANT_BINDING_CONVENTION``. The retained value is
    derived from the workspace, never copied from the configuration, so a
    configuration mistake cannot make the bridge assert a tenant that is not
    the KDO identity of the workspace.
    """
    allowed: dict[str, str] = {}
    rejected: dict[str, str] = {}
    for raw_workspace, raw_tenant in dict(allowlist or {}).items():
        workspace_id = str(raw_workspace or "").strip()
        configured_tenant = str(raw_tenant or "").strip()
        reason = _workspace_binding_rejection(workspace_id)
        if reason is None and not configured_tenant:
            reason = "tenant_id_required"
        if reason is None and configured_tenant != workspace_id:
            reason = "workspace_tenant_identity_mismatch"
        if reason is not None:
            rejected[workspace_id or "<empty>"] = reason
            continue
        allowed[workspace_id] = workspace_id
    return allowed, rejected


def _detected_worker_count() -> int:
    """Best-effort worker count from standard server env. Defaults to 1.

    This cannot see horizontal replicas. It catches the common in-process
    multi-worker case so a bridge that relies on process-local replay state
    fails closed instead of silently allowing replay across workers.
    """
    counts: list[int] = []
    for name in WORKER_COUNT_ENV_VARS:
        raw = str(os.getenv(name, "")).strip()
        if not raw:
            continue
        try:
            counts.append(int(raw))
        except ValueError:
            continue
    return max(counts) if counts else 1


def build_director_mcp_adapter(*, get_runtime: Callable[[], Any], director: Any) -> DirectorMcpAdapter:
    """Build the adapter from environment. Missing config fails closed per call."""
    try:
        rate_limit = int(str(os.getenv(RATE_LIMIT_ENV, "")).strip() or DEFAULT_RATE_LIMIT_PER_MINUTE)
    except ValueError:
        rate_limit = DEFAULT_RATE_LIMIT_PER_MINUTE
    try:
        timeout_seconds = float(str(os.getenv(TIMEOUT_ENV, "")).strip() or DEFAULT_TIMEOUT_SECONDS)
    except ValueError:
        timeout_seconds = DEFAULT_TIMEOUT_SECONDS
    worker_count = _detected_worker_count()
    logger.info(
        "director_mcp_adapter_built replay_rate_limit_scope=%s single_instance_only=true worker_count=%s",
        REPLAY_RATE_LIMIT_SCOPE,
        worker_count,
    )
    gateway = DirectorReadGateway(get_runtime=get_runtime, director=director)
    return DirectorMcpAdapter(
        gateway=gateway,
        token=os.getenv(TOKEN_ENV, ""),
        signing_secret=os.getenv(KCPG_SIGNING_SECRET_ENV, ""),
        workspace_tenants=_load_workspace_tenants(os.getenv(WORKSPACES_ENV, "")),
        rate_limit_per_minute=rate_limit,
        timeout_seconds=timeout_seconds,
        worker_count=worker_count,
    )


__all__ = [
    "DirectorMcpAdapter",
    "DirectorMcpPrincipal",
    "DirectorReadGateway",
    "DirectorReadUnavailable",
    "ENABLED_ENV",
    "KCPG_SIGNING_SECRET_ENV",
    "MCP_PROTOCOL_VERSION",
    "MCP_TOOLS",
    "McpError",
    "REPLAY_RATE_LIMIT_SCOPE",
    "RESERVED_NON_WORKSPACE_SCOPES",
    "SERVER_NAME",
    "TENANT_BINDING_CONVENTION",
    "TOKEN_ENV",
    "TOOL_BY_NAME",
    "WORKSPACES_ENV",
    "build_director_mcp_adapter",
    "director_mcp_enabled",
]
