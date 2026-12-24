"""Authenticated MCP adapter for the KDO System Testing Engine.

The adapter implements a JSON-RPC 2.0 MCP surface (``initialize``, ``ping``,
``tools/list``, ``tools/call``) over an in-process handler. Authentication is a
service bearer token plus an explicit tenant/workspace/actor identity envelope.
A dedicated ``KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET`` is mandatory. Every
identity envelope must carry a short-lived HMAC signature and a one-time nonce.

Authorization is never inferred from the MCP client. The adapter builds a
TestingPrincipal and delegates every scope, tenancy and environment decision to
the engine. Every tool call that reaches the engine is appended to the immutable
evidence ledger.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
from typing import Any, Callable, Iterable, Mapping

from core.authorization import normalize_role, role_level
from services.kdo_system_testing_engine import (
    CERTIFY_SCOPE,
    ENGINE_VERSION,
    MODE_READ_ONLY,
    MODE_STAGING_MUTATION,
    MUTATE_SCOPE,
    READ_SCOPE,
    SystemTestingAuthorizationError,
    SystemTestingConflict,
    SystemTestingEnvironmentError,
    SystemTestingError,
    SystemTestingNotFound,
    SystemTestingSandboxError,
    SystemTestingUnavailableError,
    SystemTestingValidationError,
    TestingPrincipal,
    replay_protection_posture,
    role_scopes,
)
from services.kdo_system_testing_director import safe_build_advisory
from services.kdo_system_testing_registry import discover as discover_components
from services.kdo_system_testing_verifier import EvidenceVerifier

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "kdo-system-testing"
SERVER_VERSION = ENGINE_VERSION
MAX_REQUEST_BYTES = 256_000
DEFAULT_RATE_LIMIT_PER_MINUTE = 60
SIGNATURE_MAX_AGE_SECONDS = 300
ACTOR_ROLES_ENV = "KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES"
GATEWAY_WORKSPACES_ENV = "KDO_SYSTEM_TESTING_MCP_GATEWAY_WORKSPACES"
ASSIGNABLE_ROLES = frozenset({"viewer", "operator", "admin", "owner"})


class McpError(Exception):
    """JSON-RPC error raised by the adapter."""

    def __init__(self, code: int, message: str, data: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = dict(data or {})


def _schema(properties: Mapping[str, Any], required: Iterable[str] = ()) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": dict(properties),
        "required": list(required),
        "additionalProperties": False,
    }


MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "kdo_testing_catalog",
        "description": "Return the KDO System Testing Engine test catalog and safety boundaries.",
        "inputSchema": _schema({}),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_diagnostics",
        "description": "Run safe read-only diagnostics. Performs no writes and no external provider calls.",
        "inputSchema": _schema({}),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_health",
        "description": (
            "Return engine health, persistence readiness, queue depth and "
            "evidence-chain integrity for the caller workspace."
        ),
        "inputSchema": _schema({}),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_integration_probes",
        "description": (
            "Run bounded read-only HTTP probes against operator-configured KDO "
            "subsystem targets. No caller-supplied URLs, hosts or headers. "
            "Missing configuration is reported as NOT_CONFIGURED, never as a pass."
        ),
        "inputSchema": _schema({}),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    },
    {
        "name": "kdo_testing_enqueue_run",
        "description": (
            "Enqueue a bounded test run. Requires explicit durable storage; "
            "ephemeral and multi-instance modes fail closed. Staging mutation runs "
            "require a staging/sandbox "
            "environment and the mutation flag."
        ),
        "inputSchema": _schema(
            {
                "mode": {
                    "type": "string",
                    "enum": [MODE_READ_ONLY, MODE_STAGING_MUTATION],
                    "default": MODE_READ_ONLY,
                },
                "test_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 100},
                "idempotency_key": {"type": "string", "maxLength": 200},
                "max_attempts": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
                "suite": {
                    "type": "string",
                    "enum": ["local_contract", "whole_kdo"],
                    "default": "local_contract",
                },
            }
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_execute_run",
        "description": "Claim and execute an enqueued run, writing immutable per-test evidence.",
        "inputSchema": _schema(
            {
                "run_id": {"type": "string", "minLength": 1},
                "worker_id": {"type": "string", "minLength": 1, "default": "mcp-worker"},
                "lease_seconds": {"type": "integer", "minimum": 1, "maximum": 3600, "default": 60},
            },
            required=("run_id",),
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_run_status",
        "description": "Read one workspace-scoped run and its terminal result.",
        "inputSchema": _schema(
            {"run_id": {"type": "string", "minLength": 1}}, required=("run_id",)
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_list_runs",
        "description": "List workspace-scoped runs, optionally filtered by status.",
        "inputSchema": _schema(
            {
                "status": {
                    "type": "string",
                    "enum": ["pending", "running", "retry_due", "succeeded", "failed", "cancelled"],
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100},
            }
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_evidence",
        "description": "Read immutable evidence records for the caller workspace.",
        "inputSchema": _schema(
            {
                "run_id": {"type": "string", "minLength": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100},
            }
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_recover",
        "description": "Recover expired run leases in the caller workspace.",
        "inputSchema": _schema({}),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_certify",
        "description": (
            "Generate a deterministic certification manifest. Requires explicit "
            "durable storage; ephemeral and multi-instance modes fail closed. "
            "Staging mutation inclusion "
            "requires explicit authorization."
        ),
        "inputSchema": _schema(
            {
                "include_staging_mutation": {"type": "boolean", "default": False},
                "whole_kdo": {"type": "boolean", "default": False},
            }
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_registry",
        "description": (
            "Return the whole-KDO component, capability and dependency registry "
            "with the test-adapter contract. Missing adapters are explicit."
        ),
        "inputSchema": _schema({}),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_verify_run",
        "description": (
            "Independently verify persisted run evidence: chain integrity, "
            "binding, freshness, coverage and runner/verifier agreement."
        ),
        "inputSchema": _schema(
            {
                "run_id": {"type": "string", "minLength": 1},
                "max_age_seconds": {"type": "integer", "minimum": 1},
            },
            required=("run_id",),
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_certification_gate",
        "description": (
            "Fail-closed independent verification of a certification manifest. "
            "Returns allowed=false unless the outcome is PASS."
        ),
        "inputSchema": _schema(
            {"manifest": {"type": "object"}}, required=("manifest",)
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_director_advisory",
        "description": (
            "Return verified findings and recommendations for the Director. "
            "Advisory only: authority is none and no repair or mutation is possible."
        ),
        "inputSchema": _schema(
            {
                "run_id": {"type": "string", "minLength": 1},
                "manifest": {"type": "object"},
            }
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_worker_state",
        "description": (
            "Read the durable worker pause state, queue depth, schedules and "
            "persistence posture for the caller workspace."
        ),
        "inputSchema": _schema({}),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "kdo_testing_schedules",
        "description": "List durable recurring test schedules for the caller workspace.",
        "inputSchema": _schema({}),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]

TOOL_BY_NAME: dict[str, dict[str, Any]] = {tool["name"]: tool for tool in MCP_TOOLS}


def _headers_lower(headers: Mapping[str, Any] | None) -> dict[str, str]:
    return {str(key).lower(): str(value) for key, value in dict(headers or {}).items()}


def _load_actor_roles(raw: Any) -> tuple[dict[str, dict[str, str]], str | None]:
    """Load the operator-owned actor -> tenant/workspace/role registry.

    The HMAC proves envelope integrity from a trusted signer; it does not make
    the client-asserted tenant, workspace, role or scope authoritative. Every
    actor must be bound to one tenant, one workspace and one role. An empty,
    invalid or role-only registry fails closed.
    """
    if raw is None:
        return {}, "mcp_actor_registry_not_configured"
    if isinstance(raw, str):
        if not raw.strip():
            return {}, "mcp_actor_registry_not_configured"
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return {}, "mcp_actor_registry_invalid"
    if not isinstance(raw, Mapping):
        return {}, "mcp_actor_registry_invalid"
    registry: dict[str, dict[str, str]] = {}
    for actor, binding in raw.items():
        actor_id = str(actor or "").strip()
        if not actor_id or not isinstance(binding, Mapping):
            return {}, "mcp_actor_registry_binding_required"
        if set(binding) - {"role", "tenant_id", "workspace_id"}:
            return {}, "mcp_actor_registry_invalid"
        role_name = str(binding.get("role") or "").strip().lower()
        tenant_id = str(binding.get("tenant_id") or "").strip()
        workspace_id = str(binding.get("workspace_id") or "").strip()
        if not tenant_id or not workspace_id:
            return {}, "mcp_actor_registry_binding_required"
        if role_name not in ASSIGNABLE_ROLES:
            return {}, "mcp_actor_registry_invalid"
        if normalize_role(role_name) != role_name:
            return {}, "mcp_actor_registry_invalid"
        registry[actor_id] = {
            "role": role_name,
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
        }
    if not registry:
        return {}, "mcp_actor_registry_not_configured"
    return registry, None


def _load_gateway_workspaces(raw: Any) -> tuple[dict[str, str], str | None]:
    """Load exact workspace -> tenant bindings for the trusted KCPG signer.

    The gateway independently authenticates a human session, resolves the
    active workspace and requires control.read before it signs an envelope.
    This mapping lets the backend trust that signer for read-only viewer
    access in explicitly configured workspaces without a per-human env-var
    allowlist. It never grants operator, mutation or certification authority.
    """
    if raw is None:
        return {}, "mcp_gateway_workspace_bindings_not_configured"
    if isinstance(raw, str):
        if not raw.strip():
            return {}, "mcp_gateway_workspace_bindings_not_configured"
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return {}, "mcp_gateway_workspace_bindings_invalid"
    if not isinstance(raw, Mapping):
        return {}, "mcp_gateway_workspace_bindings_invalid"
    bindings: dict[str, str] = {}
    for workspace, tenant in raw.items():
        workspace_id = str(workspace or "").strip()
        tenant_id = str(tenant or "").strip()
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", workspace_id)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}", tenant_id)
        ):
            return {}, "mcp_gateway_workspace_bindings_invalid"
        bindings[workspace_id] = tenant_id
    if not bindings:
        return {}, "mcp_gateway_workspace_bindings_not_configured"
    return bindings, None


def _json_text(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def _args_digest(arguments: Mapping[str, Any]) -> str:
    return hashlib.sha256(_json_text(dict(arguments)).encode("utf-8")).hexdigest()


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def _validate_arguments(tool: dict[str, Any], arguments: Any) -> dict[str, Any]:
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise McpError(-32602, "arguments_must_be_object")
    schema = tool.get("inputSchema") or {}
    properties = schema.get("properties") or {}
    required = schema.get("required") or []
    missing = [name for name in required if name not in arguments]
    if missing:
        raise McpError(-32602, "missing_required_argument", {"missing": missing})
    if schema.get("additionalProperties") is False:
        unknown = [name for name in arguments if name not in properties]
        if unknown:
            raise McpError(-32602, "unknown_argument", {"unknown": unknown})
    for name, value in arguments.items():
        rule = properties.get(name) or {}
        expected = rule.get("type")
        if expected and not _type_matches(value, expected):
            raise McpError(
                -32602, "argument_type_mismatch", {"argument": name, "expected": expected}
            )
        if "enum" in rule and value not in rule["enum"]:
            raise McpError(-32602, "argument_enum_mismatch", {"argument": name})
        if expected == "array" and isinstance(value, list):
            item_type = (rule.get("items") or {}).get("type")
            if item_type and any(not _type_matches(item, item_type) for item in value):
                raise McpError(-32602, "argument_item_type_mismatch", {"argument": name})
        if expected == "integer" and isinstance(value, int):
            minimum = rule.get("minimum")
            maximum = rule.get("maximum")
            if minimum is not None and value < minimum:
                raise McpError(-32602, "argument_below_minimum", {"argument": name})
            if maximum is not None and value > maximum:
                raise McpError(-32602, "argument_above_maximum", {"argument": name})
        if expected == "string" and isinstance(value, str):
            min_length = rule.get("minLength")
            max_length = rule.get("maxLength")
            if min_length is not None and len(value) < min_length:
                raise McpError(-32602, "argument_too_short", {"argument": name})
            if max_length is not None and len(value) > max_length:
                raise McpError(-32602, "argument_too_long", {"argument": name})
    return arguments


class KdoSystemTestingMcpAdapter:
    """JSON-RPC MCP handler with bearer authentication and audited dispatch."""

    def __init__(
        self,
        *,
        engine: Any,
        token: str | None = None,
        signing_secret: str | None = None,
        rate_limit_per_minute: int = DEFAULT_RATE_LIMIT_PER_MINUTE,
        actor_roles: Mapping[str, Any] | str | None = None,
    ) -> None:
        self.engine = engine
        self.token = (
            token if token is not None else os.getenv("KDO_SYSTEM_TESTING_MCP_TOKEN", "")
        ).strip()
        self.signing_secret = (
            signing_secret
            if signing_secret is not None
            else os.getenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", "")
        ).strip()
        self.rate_limit_per_minute = max(1, int(rate_limit_per_minute))
        self._rate_lock = threading.RLock()
        self._rate_windows: dict[str, list[float]] = {}
        self._used_nonces: dict[str, float] = {}
        registry = actor_roles if actor_roles is not None else os.getenv(ACTOR_ROLES_ENV, "")
        self.actor_roles, self.actor_registry_error = _load_actor_roles(registry)
        gateway_workspaces = os.getenv(GATEWAY_WORKSPACES_ENV, "")
        self.gateway_workspaces, self.gateway_workspace_error = _load_gateway_workspaces(
            gateway_workspaces
        )
        self.replay_posture = replay_protection_posture()

    @property
    def configured(self) -> bool:
        return bool(self.token)

    def security_posture(self) -> dict[str, Any]:
        """Describe trust and replay boundaries without exposing secrets."""
        return {
            "identity_trust_model": "server_actor_registry_or_trusted_gateway_workspace_binding",
            "client_asserted_role_is_authoritative": False,
            "actor_registry_configured": bool(self.actor_roles) and not self.actor_registry_error,
            "actor_registry_error": (None if self.gateway_workspaces and self.actor_registry_error == "mcp_actor_registry_not_configured" else self.actor_registry_error),
            "gateway_workspace_bindings_configured": bool(self.gateway_workspaces) and not self.gateway_workspace_error,
            "gateway_workspace_binding_count": len(self.gateway_workspaces),
            "gateway_workspace_binding_error": self.gateway_workspace_error,
            "registered_actors": len(self.actor_roles),
            "bearer_token_configured": bool(self.token),
            "signing_secret_configured": len(self.signing_secret.encode("utf-8")) >= 32,
            "rate_limit_per_minute": self.rate_limit_per_minute,
            **self.replay_posture,
        }

    def _check_deployment_guards(self) -> None:
        if self.actor_registry_error and self.actor_registry_error != "mcp_actor_registry_not_configured":
            raise McpError(-32001, self.actor_registry_error)
        if not self.actor_roles and not self.gateway_workspaces:
            error = self.gateway_workspace_error
            if error and error != "mcp_gateway_workspace_bindings_not_configured":
                raise McpError(-32001, error)
            raise McpError(-32001, self.actor_registry_error or error or "mcp_actor_registry_not_configured")
        if not self.replay_posture.get("multi_instance_safe", False):
            raise McpError(-32001, "mcp_in_process_replay_state_not_multi_instance_safe")

    def _authenticate(self, headers: Mapping[str, Any]) -> TestingPrincipal:
        if not self.configured:
            raise McpError(-32001, "mcp_not_configured")
        if len(self.signing_secret.encode("utf-8")) < 32:
            raise McpError(-32001, "mcp_identity_signing_unconfigured")
        self._check_deployment_guards()
        lowered = _headers_lower(headers)
        authorization = lowered.get("authorization", "")
        scheme, _, presented = authorization.partition(" ")
        if scheme.lower() != "bearer" or not presented.strip():
            raise McpError(-32001, "bearer_token_required")
        if not hmac.compare_digest(presented.strip(), self.token):
            raise McpError(-32001, "invalid_bearer_token")

        tenant_id = lowered.get("x-kdo-mcp-tenant-id", "").strip()
        workspace_id = lowered.get("x-kdo-mcp-workspace-id", "").strip()
        actor_id = lowered.get("x-kdo-mcp-actor-id", "").strip()
        if not tenant_id or not workspace_id or not actor_id:
            raise McpError(-32001, "identity_envelope_required")
        role = lowered.get("x-kdo-mcp-role", "viewer").strip() or "viewer"
        scopes = tuple(
            scope.strip()
            for scope in lowered.get("x-kdo-mcp-scopes", "").split(",")
            if scope.strip()
        )

        timestamp = lowered.get("x-kdo-mcp-timestamp", "").strip()
        nonce = lowered.get("x-kdo-mcp-nonce", "").strip()
        signature = lowered.get("x-kdo-mcp-signature", "").strip()
        if not timestamp or not nonce or not signature:
            raise McpError(-32001, "signed_identity_required")
        if len(nonce) < 16 or len(nonce) > 128:
            raise McpError(-32001, "invalid_identity_nonce")
        try:
            timestamp_value = int(timestamp)
        except ValueError as exc:
            raise McpError(-32001, "invalid_identity_timestamp") from exc
        now_ms = int(time.time() * 1000)
        if abs(now_ms - timestamp_value) > SIGNATURE_MAX_AGE_SECONDS * 1000:
            raise McpError(-32001, "expired_identity_envelope")
        scopes_csv = ",".join(scopes)
        canonical = "|".join((tenant_id, workspace_id, actor_id, role, scopes_csv, timestamp, nonce))
        expected = hmac.new(
            self.signing_secret.encode("utf-8"),
            canonical.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise McpError(-32001, "invalid_identity_signature")

        self._check_nonce(actor_id, nonce, now_ms / 1000.0)
        self._check_rate_limit(actor_id)

        binding = self.actor_roles.get(actor_id)
        if binding is None:
            # KCPG is the only holder of the signing key and has already
            # authenticated the human session, checked control.read, and
            # resolved the active workspace server-side. Trust it only for
            # this exact configured workspace/tenant pair and read-only viewer.
            gateway_tenant = self.gateway_workspaces.get(workspace_id)
            if gateway_tenant is None:
                raise McpError(-32001, "actor_not_registered")
            if tenant_id != gateway_tenant:
                raise McpError(-32002, "identity_scope_mismatch")
            requested_role = normalize_role(role)
            if requested_role != "viewer":
                raise McpError(-32002, "gateway_identity_read_only_viewer_required")
            if len(scopes) != 1 or set(scopes) != {"kdo.testing.read"}:
                raise McpError(-32002, "gateway_identity_read_scope_required")
            return TestingPrincipal(
                tenant_id=gateway_tenant,
                workspace_id=workspace_id,
                actor_id=actor_id,
                role="viewer",
                scopes=("kdo.testing.read",),
            )
        if tenant_id != binding["tenant_id"] or workspace_id != binding["workspace_id"]:
            raise McpError(-32002, "identity_scope_mismatch")
        bound_role = binding["role"]
        requested_role = normalize_role(role)
        if role_level(requested_role) > role_level(bound_role):
            raise McpError(-32002, "requested_role_exceeds_registered_authority")
        granted = role_scopes(requested_role)
        unknown = set(scopes) - set(granted)
        if unknown:
            raise McpError(-32002, "scope_exceeds_role_authority")
        return TestingPrincipal(
            tenant_id=binding["tenant_id"],
            workspace_id=binding["workspace_id"],
            actor_id=actor_id,
            role=requested_role,
            scopes=tuple(sorted(granted)),
        )

    def _check_nonce(self, actor_id: str, nonce: str, now: float) -> None:
        key = f"{actor_id}:{nonce}"
        with self._rate_lock:
            self._used_nonces = {item: expiry for item, expiry in self._used_nonces.items() if expiry >= now}
            if key in self._used_nonces:
                raise McpError(-32001, "replayed_identity_envelope")
            self._used_nonces[key] = now + SIGNATURE_MAX_AGE_SECONDS

    def _check_rate_limit(self, actor_id: str) -> None:
        now = time.time()
        cutoff = now - 60.0
        with self._rate_lock:
            window = [stamp for stamp in self._rate_windows.get(actor_id, []) if stamp >= cutoff]
            if len(window) >= self.rate_limit_per_minute:
                self._rate_windows[actor_id] = window
                raise McpError(-32029, "rate_limited")
            window.append(now)
            self._rate_windows[actor_id] = window

    def _audit(
        self,
        principal: TestingPrincipal,
        tool: str,
        outcome: str,
        arguments: Mapping[str, Any],
        code: int | None = None,
    ) -> None:
        payload = {
            "tool": tool,
            "actor_id": principal.actor_id,
            "role": principal.role,
            "outcome": outcome,
            "arguments_sha256": _args_digest(arguments),
            "argument_keys": sorted(str(key) for key in arguments),
        }
        if code is not None:
            payload["error_code"] = code
        self.engine.evidence.append(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            run_id="mcp-session",
            event_type="mcp_tool_call",
            payload=payload,
        )

    def _call_tool(self, params: Mapping[str, Any], principal: TestingPrincipal) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise McpError(-32602, "tool_name_required")
        tool = TOOL_BY_NAME.get(name)
        if tool is None:
            raise McpError(-32601, "unknown_tool", {"tool": name})
        arguments = _validate_arguments(tool, params.get("arguments"))
        handler = self._handlers().get(name)
        if handler is None:
            raise McpError(-32601, "unknown_tool", {"tool": name})
        try:
            payload = handler(principal, arguments)
        except McpError as exc:
            self._audit(principal, name, "error", arguments, exc.code)
            raise
        except SystemTestingAuthorizationError as exc:
            self._audit(principal, name, "error", arguments, -32002)
            return self._tool_error(-32002, str(exc))
        except SystemTestingUnavailableError as exc:
            self._audit(principal, name, "error", arguments, -32006)
            return self._tool_error(-32006, str(exc))
        except SystemTestingEnvironmentError as exc:
            self._audit(principal, name, "error", arguments, -32005)
            return self._tool_error(-32005, str(exc))
        except SystemTestingNotFound as exc:
            self._audit(principal, name, "error", arguments, -32003)
            return self._tool_error(-32003, str(exc))
        except SystemTestingConflict as exc:
            self._audit(principal, name, "error", arguments, -32004)
            return self._tool_error(-32004, str(exc))
        except (SystemTestingValidationError, SystemTestingSandboxError) as exc:
            self._audit(principal, name, "error", arguments, -32602)
            return self._tool_error(-32602, str(exc))
        except SystemTestingError as exc:
            self._audit(principal, name, "error", arguments, -32603)
            return self._tool_error(-32603, str(exc))
        self._audit(principal, name, "ok", arguments)
        return {
            "content": [{"type": "text", "text": _json_text(payload)}],
            "structuredContent": payload,
            "isError": False,
        }

    @staticmethod
    def _tool_error(code: int, message: str) -> dict[str, Any]:
        error = {"code": code, "message": message[:500]}
        return {
            "content": [{"type": "text", "text": _json_text({"error": error})}],
            "structuredContent": {"error": error},
            "isError": True,
        }

    def _handlers(self) -> dict[str, Callable[[TestingPrincipal, dict[str, Any]], Any]]:
        return {
            "kdo_testing_catalog": lambda principal, args: self.engine.catalog(principal),
            "kdo_testing_diagnostics": lambda principal, args: self.engine.run_diagnostics(principal),
            "kdo_testing_health": lambda principal, args: self.engine.health(principal),
            "kdo_testing_integration_probes": lambda principal, args: self.engine.run_integration_probes(
                principal
            ),
            "kdo_testing_enqueue_run": lambda principal, args: self.engine.enqueue_run(
                principal,
                test_ids=args.get("test_ids"),
                mode=args.get("mode", MODE_READ_ONLY),
                idempotency_key=args.get("idempotency_key"),
                max_attempts=args.get("max_attempts", 3),
                suite=args.get("suite", "local_contract"),
            ),
            "kdo_testing_execute_run": lambda principal, args: self.engine.execute_run(
                principal,
                args["run_id"],
                worker_id=args.get("worker_id", "mcp-worker"),
                lease_seconds=args.get("lease_seconds", 60),
            ),
            "kdo_testing_run_status": lambda principal, args: self.engine.get_run(
                principal, args["run_id"]
            ),
            "kdo_testing_list_runs": lambda principal, args: self.engine.list_runs(
                principal,
                status=args.get("status"),
                limit=args.get("limit", 100),
            ),
            "kdo_testing_evidence": lambda principal, args: self.engine.list_evidence(
                principal,
                run_id=args.get("run_id"),
                limit=args.get("limit", 100),
            ),
            "kdo_testing_recover": lambda principal, args: self.engine.recover(principal),
            "kdo_testing_certify": lambda principal, args: self.engine.certify(
                principal,
                include_staging_mutation=bool(args.get("include_staging_mutation", False)),
                whole_kdo=bool(args.get("whole_kdo", False)),
            ),
            "kdo_testing_registry": lambda principal, args: discover_components(),
            "kdo_testing_verify_run": lambda principal, args: EvidenceVerifier(
                self.engine
            ).verify_run(
                principal,
                args["run_id"],
                max_age_seconds=args.get("max_age_seconds"),
            ),
            "kdo_testing_certification_gate": lambda principal, args: EvidenceVerifier(
                self.engine
            ).certification_gate(principal, args["manifest"]),
            "kdo_testing_director_advisory": lambda principal, args: safe_build_advisory(
                self.engine,
                principal,
                run_id=args.get("run_id"),
                manifest=args.get("manifest"),
            ),
            "kdo_testing_worker_state": lambda principal, args: self.engine.worker_state(
                principal
            ),
            "kdo_testing_schedules": lambda principal, args: self.engine.list_schedules(
                principal
            ),
        }

    def handle(self, payload: Any, headers: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        """Handle one JSON-RPC request. Returns None for notifications."""
        if not isinstance(payload, dict):
            return self._error_response(None, -32600, "invalid_request")
        request_id = payload.get("id")
        if payload.get("jsonrpc") != "2.0":
            return self._error_response(request_id, -32600, "invalid_jsonrpc_version")
        method = payload.get("method")
        if not isinstance(method, str) or not method:
            return self._error_response(request_id, -32600, "invalid_method")
        try:
            principal = self._authenticate(headers or {})
            if method.startswith("notifications/"):
                return None
            if method == "initialize":
                result = {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": (
                        "KDO System Testing Engine. Read-only diagnostics are safe in production. "
                        "Staging mutation runs require a non-production environment, the mutation "
                        "flag, and the kdo.testing.mutate scope."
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
                result = self._call_tool(params, principal)
            else:
                raise McpError(-32601, "method_not_found", {"method": method})
        except McpError as exc:
            return self._error_response(request_id, exc.code, exc.message, exc.data)
        except Exception:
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


__all__ = [
    "ACTOR_ROLES_ENV",
    "GATEWAY_WORKSPACES_ENV",
    "ASSIGNABLE_ROLES",
    "MCP_PROTOCOL_VERSION",
    "MCP_TOOLS",
    "KdoSystemTestingMcpAdapter",
    "McpError",
    "READ_SCOPE",
    "MUTATE_SCOPE",
    "CERTIFY_SCOPE",
]
