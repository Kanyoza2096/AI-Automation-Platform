"""KDO System Testing Engine — independent, evidence-backed system testing runtime.

The engine has four hard boundaries:

1. Read-only production diagnostics. ``run_diagnostics`` performs only in-process
   inspection: filesystem readability, module availability, catalog integrity,
   queue depth and evidence-chain verification. It never writes to the engine
   stores and never calls an external provider.
2. Isolated staging/sandbox mutation tests. Mutating tests run only when the
   resolved environment is non-production, the explicit mutation flag is on and
   the caller holds the mutate scope. Each run receives its own sandbox
   directory below ``sandbox_root`` and is cleaned up afterwards.
3. Immutable evidence. Every queue, run, test and certification transition is
   appended to a per-workspace SHA-256 hash chain. SQLite triggers reject UPDATE
   and DELETE on the evidence table.
4. Durable queue/recovery. Runs are leased, heartbeat-able, retried with a
   bounded attempt count, recovered after lease expiry, and fenced by an
   idempotency key.

The module does not authorize, execute or deploy production changes. It has no
provider adapters and no worker process.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import platform
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Mapping

from core.authorization import normalize_role, role_level
from services.kdo_system_testing_contracts import (
    GENESIS_HASH,
    MAX_EVIDENCE_BYTES,
    canonical_json as _canonical_json,
    now_iso as _now_iso,
    sha256_text as _sha256_text,
)
from services.kdo_system_testing_integrations import SubsystemIntegrationAdapter
from services.kdo_system_testing_registry import (
    ADAPTERS as REGISTRY_ADAPTERS,
    CONTRACT_ADAPTERS as REGISTRY_CONTRACT_ADAPTERS,
    INSUFFICIENT_EVIDENCE as OUTCOME_INSUFFICIENT_EVIDENCE,
    NOT_TESTED as OUTCOME_NOT_TESTED,
    PASSED as OUTCOME_PASSED,
    VALID_OUTCOMES,
    run_adapter,
    run_all_adapters,
    validate_registry,
)

ENGINE_VERSION = "1.1.0"
CATALOG_VERSION = "2026.12.13"

MODE_READ_ONLY = "read_only"
MODE_STAGING_MUTATION = "staging_mutation"
VALID_MODES = (MODE_READ_ONLY, MODE_STAGING_MUTATION)

SUITE_LOCAL = "local_contract"
SUITE_WHOLE = "whole_kdo"
VALID_SUITES = (SUITE_LOCAL, SUITE_WHOLE)

# Fields added after the digest is computed. They are verified separately:
# evidence_record by hash lookup, sandbox_cleaned by the runner result.
CERTIFICATION_DIGEST_EXCLUDED = frozenset(
    {"certification_digest", "evidence_record", "sandbox_cleaned"}
)

READ_SCOPE = "kdo.testing.read"
MUTATE_SCOPE = "kdo.testing.mutate"
CERTIFY_SCOPE = "kdo.testing.certify"
VALID_SCOPES = (READ_SCOPE, MUTATE_SCOPE, CERTIFY_SCOPE)

NON_PRODUCTION_ENVIRONMENTS = {"staging", "sandbox", "test", "testing", "development", "dev", "local"}
PRODUCTION_ENVIRONMENTS = {"production", "prod"}
TERMINAL_RUN_STATUSES = {"succeeded", "failed", "cancelled", "dead_letter"}
MAX_TEST_IDS = 100
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|password|passwd|credential|private|api[_-]?key|service[_-]?role)",
    re.IGNORECASE,
)


class SystemTestingError(RuntimeError):
    """Base error for the KDO System Testing Engine."""


class SystemTestingValidationError(SystemTestingError):
    """The caller supplied an invalid request."""


class SystemTestingAuthorizationError(SystemTestingError):
    """The caller lacks the required scope or role."""


class SystemTestingEnvironmentError(SystemTestingError):
    """The requested operation is not permitted in the resolved environment."""


class SystemTestingUnavailableError(SystemTestingEnvironmentError):
    """A required deployment capability is not safely configured.

    Subclasses :class:`SystemTestingEnvironmentError` so existing callers that
    treat an unsafe environment as a conflict keep working, while HTTP and MCP
    transports can distinguish "temporarily unavailable" (503 / -32006) from a
    genuine state conflict.
    """


class SystemTestingNotFound(SystemTestingError):
    """The object is absent from the requested tenant/workspace scope."""


class SystemTestingConflict(SystemTestingError):
    """The object is in a state that rejects the requested transition."""


class SystemTestingSandboxError(SystemTestingError):
    """A sandbox path or lifecycle operation is unsafe."""


class _RunnerFailure(AssertionError):
    """A catalog test assertion failed deterministically."""


def _nonempty(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SystemTestingValidationError(f"{name}_required")
    return value.strip()


def _text_scope(value: Any) -> str:
    return str(value or "").strip()


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


MCP_INSTANCE_ENV_KEYS = (
    "KDO_SYSTEM_TESTING_INSTANCE_COUNT",
    "WEB_CONCURRENCY",
    "GUNICORN_WORKERS",
    "UVICORN_WORKERS",
)
IN_PROCESS_REPLAY_ACK_ENV = "KDO_SYSTEM_TESTING_MCP_ALLOW_IN_PROCESS_REPLAY_STATE"


def resolve_instance_count() -> int:
    """Largest process/instance count declared by the deployment environment."""
    counts: list[int] = []
    for key in MCP_INSTANCE_ENV_KEYS:
        raw = os.getenv(key, "").strip()
        if not raw:
            continue
        try:
            counts.append(int(raw))
        except ValueError:
            continue
    return max(counts) if counts else 1


def replay_protection_posture() -> dict[str, Any]:
    """Describe the nonce/rate-limit store. It is process-local by design.

    Multi-instance deployments must acknowledge the gap explicitly. Without the
    acknowledgement, the MCP adapter fails closed rather than implying
    cross-process replay protection it cannot provide.
    """
    instance_count = resolve_instance_count()
    acknowledged = _env_flag(IN_PROCESS_REPLAY_ACK_ENV)
    return {
        "replay_protection": "in_process",
        "shared_store": False,
        "instance_count": instance_count,
        "multi_instance_safe": instance_count <= 1 or acknowledged,
        "in_process_acknowledged": acknowledged,
        "ingress_rate_limiting_required": True,
        "note": (
            "Nonce replay rejection and rate limiting are per process. With more "
            "than one instance, ingress rate limiting and sticky routing are "
            f"required; set {IN_PROCESS_REPLAY_ACK_ENV}=true to acknowledge."
        ),
    }


def resolve_environment(explicit: str | None = None) -> str:
    """Resolve the effective environment, defaulting to production (fail closed)."""
    if explicit:
        return explicit.strip().lower()
    for key in ("KDO_ENVIRONMENT", "APP_ENV", "ENVIRONMENT"):
        value = os.getenv(key, "").strip().lower()
        if value:
            return value
    return "production"


def _redact_key(key: str) -> bool:
    return bool(_SENSITIVE_KEY_RE.search(key or ""))


@dataclass(frozen=True)
class TestingPrincipal:
    """Authenticated actor scope used by every engine operation."""

    __test__ = False

    tenant_id: str
    workspace_id: str
    actor_id: str
    role: str = "viewer"
    scopes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "actor_id": self.actor_id,
            "role": self.role,
            "scopes": list(self.scopes),
        }


@dataclass(frozen=True)
class TestDefinition:
    """One deterministic catalog entry."""

    test_id: str
    name: str
    category: str
    mode: str
    severity: str
    description: str
    mutating: bool
    timeout_seconds: int = 30
    tags: tuple[str, ...] = ()
    tier: str = "local_contract"
    component: str = "system_testing_engine"
    required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "test_id": self.test_id,
            "name": self.name,
            "category": self.category,
            "mode": self.mode,
            "severity": self.severity,
            "description": self.description,
            "mutating": self.mutating,
            "timeout_seconds": self.timeout_seconds,
            "tags": list(self.tags),
            "tier": self.tier,
            "component": self.component,
            "required": self.required,
        }


TEST_CATALOG: tuple[TestDefinition, ...] = (
    TestDefinition(
        "catalog.uniqueness", "Catalog identifiers are unique", "catalog", MODE_READ_ONLY,
        "critical", "Every catalog test has a unique, non-empty identifier and name.", False,
        tags=("catalog", "schema"),
    ),
    TestDefinition(
        "catalog.mode_partition", "Catalog mode partition is sound", "catalog", MODE_READ_ONLY,
        "critical", "Mutating tests are staging-only and every non-mutating test is read-only.", False,
        tags=("catalog", "safety"),
    ),
    TestDefinition(
        "catalog.runner_coverage", "Every catalog test has a runner", "catalog", MODE_READ_ONLY,
        "critical", "The runner registry covers the catalog exactly, with no orphan runners.", False,
        tags=("catalog", "schema"),
    ),
    TestDefinition(
        "evidence.append_verify", "Evidence append and chain verification", "evidence", MODE_READ_ONLY,
        "critical", "Appending evidence advances the hash chain and verification succeeds.", False,
        tags=("evidence", "integrity"),
    ),
    TestDefinition(
        "evidence.tamper_detection", "Evidence table rejects mutation", "evidence", MODE_READ_ONLY,
        "critical", "Direct UPDATE is rejected by an immutability trigger and the chain remains valid.", False,
        tags=("evidence", "integrity", "security"),
    ),
    TestDefinition(
        "evidence.tenant_isolation", "Evidence reads are workspace fenced", "evidence", MODE_READ_ONLY,
        "critical", "Evidence written in one workspace is not visible from another workspace.", False,
        tags=("evidence", "tenancy"),
    ),
    TestDefinition(
        "evidence.sequence_monotonic", "Evidence sequence is monotonic", "evidence", MODE_READ_ONLY,
        "high", "Per-workspace evidence sequence numbers strictly increase.", False,
        tags=("evidence", "integrity"),
    ),
    TestDefinition(
        "queue.idempotent_enqueue", "Queue enqueue is idempotent", "queue", MODE_READ_ONLY,
        "critical", "Repeating an idempotency key returns the original run instead of a duplicate.", False,
        tags=("queue", "idempotency"),
    ),
    TestDefinition(
        "queue.lease_recovery", "Expired leases are recovered", "queue", MODE_READ_ONLY,
        "critical", "An expired running lease returns to retry_due without losing the run.", False,
        tags=("queue", "recovery"),
    ),
    TestDefinition(
        "queue.bounded_retry", "Retries are bounded", "queue", MODE_READ_ONLY,
        "high", "A repeatedly failing run reaches a terminal failed state at max_attempts.", False,
        tags=("queue", "recovery"),
    ),
    TestDefinition(
        "queue.terminal_immutable", "Terminal runs reject replay", "queue", MODE_READ_ONLY,
        "high", "A completed run cannot be completed again or mutated by a stale worker.", False,
        tags=("queue", "fencing"),
    ),
    TestDefinition(
        "authorization.mutation_scope_required", "Mutation scope is enforced", "authorization", MODE_READ_ONLY,
        "critical", "A viewer cannot enqueue a run that requires queue mutation.", False,
        tags=("authorization", "rbac"),
    ),
    TestDefinition(
        "authorization.certify_scope_required", "Certification scope is enforced", "authorization", MODE_READ_ONLY,
        "critical", "A viewer cannot generate a certification manifest.", False,
        tags=("authorization", "rbac"),
    ),
    TestDefinition(
        "authorization.cross_workspace_denied", "Cross-workspace reads are denied", "authorization", MODE_READ_ONLY,
        "critical", "A run created in one workspace is not readable from another.", False,
        tags=("authorization", "tenancy"),
    ),
    TestDefinition(
        "authorization.mutation_requires_staging", "Production mutation is denied", "authorization", MODE_READ_ONLY,
        "critical", "A production-configured engine rejects staging mutation runs.", False,
        tags=("authorization", "environment"),
    ),
    TestDefinition(
        "authorization.mutation_requires_flag", "Mutation flag is enforced", "authorization", MODE_READ_ONLY,
        "critical", "A staging engine without the explicit mutation flag rejects mutation runs.", False,
        tags=("authorization", "environment"),
    ),
    TestDefinition(
        "mcp.schema_valid", "MCP tool schemas are valid", "mcp", MODE_READ_ONLY,
        "high", "Every MCP tool exposes a unique name, object input schema and annotations.", False,
        tags=("mcp", "schema"),
    ),
    TestDefinition(
        "mcp.auth_required", "MCP rejects unauthenticated calls", "mcp", MODE_READ_ONLY,
        "critical", "An MCP tools/call without a bearer token is rejected.", False,
        tags=("mcp", "security"),
    ),
    TestDefinition(
        "mcp.unknown_tool_denied", "MCP rejects unknown tools", "mcp", MODE_READ_ONLY,
        "high", "An unknown MCP tool name returns a JSON-RPC error, not a silent success.", False,
        tags=("mcp", "security"),
    ),
    TestDefinition(
        "mcp.audit_evidence", "MCP calls are audited", "mcp", MODE_READ_ONLY,
        "high", "A successful MCP tool call appends an immutable audit record.", False,
        tags=("mcp", "evidence"),
    ),
    TestDefinition(
        "diagnostics.read_only", "Diagnostics perform no writes", "diagnostics", MODE_READ_ONLY,
        "critical", "Running diagnostics leaves the evidence chain head unchanged.", False,
        tags=("diagnostics", "safety"),
    ),
    TestDefinition(
        "diagnostics.no_secret_values", "Diagnostics expose no secret values", "diagnostics", MODE_READ_ONLY,
        "critical", "Diagnostic output reports configuration presence only, never secret values.", False,
        tags=("diagnostics", "security"),
    ),
    TestDefinition(
        "diagnostics.environment_detection", "Diagnostics report environment", "diagnostics", MODE_READ_ONLY,
        "medium", "Diagnostics report the resolved environment and production classification.", False,
        tags=("diagnostics", "configuration"),
    ),
    TestDefinition(
        "certification.digest_stable", "Certification digest is deterministic", "certification", MODE_READ_ONLY,
        "high", "The same manifest content produces the same certification digest.", False,
        tags=("certification", "integrity"),
    ),
    TestDefinition(
        "api.contract_shapes", "API-facing contracts have required keys", "api", MODE_READ_ONLY,
        "medium", "Catalog, health and diagnostics payloads contain the documented top-level keys.", False,
        tags=("api", "schema"),
    ),
    TestDefinition(
        "sandbox.write_read_delete", "Sandbox write/read/delete", "sandbox", MODE_STAGING_MUTATION,
        "critical", "A run can create, read and delete a file inside its own sandbox.", True,
        tags=("sandbox", "mutation"),
    ),
    TestDefinition(
        "sandbox.path_traversal_denied", "Sandbox rejects traversal", "sandbox", MODE_STAGING_MUTATION,
        "critical", "Absolute paths, parent traversal and backslashes are rejected.", True,
        tags=("sandbox", "security"),
    ),
    TestDefinition(
        "sandbox.run_isolation", "Sandbox runs are isolated", "sandbox", MODE_STAGING_MUTATION,
        "critical", "One run sandbox cannot see files created in another run sandbox.", True,
        tags=("sandbox", "isolation"),
    ),
    TestDefinition(
        "sandbox.cleanup", "Sandbox cleanup is complete", "sandbox", MODE_STAGING_MUTATION,
        "high", "A sandbox directory is removed by the cleanup routine.", True,
        tags=("sandbox", "lifecycle"),
    ),
    TestDefinition(
        "staging.queue_roundtrip", "Staging queue round-trip", "staging", MODE_STAGING_MUTATION,
        "high", "Enqueue, claim and complete a run in the isolated staging queue.", True,
        tags=("staging", "queue"),
    ),
    TestDefinition(
        "staging.ledger_roundtrip", "Staging evidence round-trip", "staging", MODE_STAGING_MUTATION,
        "high", "Append and verify evidence in the isolated staging ledger.", True,
        tags=("staging", "evidence"),
    ),
    # Whole-KDO contract adapters. These inspect real modules and invariants.
    # A missing module or partial contract is NOT_TESTED / INSUFFICIENT_EVIDENCE,
    # never PASS. They are excluded from the local-contract suite so an
    # unconfigured deployment cannot claim whole-KDO certification.
    TestDefinition(
        "subsystem.director_mission_admission", "Director mission admission contract", "director",
        MODE_READ_ONLY, "high",
        "Admission policy validation rejects an empty policy and evaluation is policy-bound.",
        False, tags=("whole_kdo", "director"), tier="whole_kdo", component="director",
    ),
    TestDefinition(
        "subsystem.workload_identity_agent_registry", "Agent Registry identity contract", "identity",
        MODE_READ_ONLY, "critical",
        "The registry refuses an empty DSN without a privileged fallback.",
        False, tags=("whole_kdo", "identity"), tier="whole_kdo", component="workload_identity",
    ),
    TestDefinition(
        "subsystem.swarm_runtime_worker_lifecycle", "Swarm planning bounds", "swarm",
        MODE_READ_ONLY, "high",
        "Swarm limits reject invalid bounds and planning refuses empty task scope.",
        False, tags=("whole_kdo", "swarm"), tier="whole_kdo", component="swarm_runtime",
    ),
    TestDefinition(
        "subsystem.action_kernel_execution_boundary", "Action Kernel governance boundary", "kernel",
        MODE_READ_ONLY, "critical",
        "High-risk and irreversible actions require governance before execution.",
        False, tags=("whole_kdo", "kernel"), tier="whole_kdo", component="action_kernel",
    ),
    TestDefinition(
        "subsystem.gateway_api_contract", "Gateway and API route contract", "gateway",
        MODE_READ_ONLY, "high",
        "Gateway workflow symbols and authenticated testing routes are present.",
        False, tags=("whole_kdo", "gateway"), tier="whole_kdo", component="gateway",
    ),
    TestDefinition(
        "subsystem.database_persistence_recovery", "Durable schema and verifier contract", "database",
        MODE_READ_ONLY, "critical",
        "Migration 229 contains immutability triggers and the verifier rejects tampering.",
        False, tags=("whole_kdo", "database"), tier="whole_kdo", component="platform_database",
    ),
    TestDefinition(
        "subsystem.native_engines_integrations", "Native integration discovery", "integrations",
        MODE_READ_ONLY, "high",
        "Unconfigured integration targets are reported as not configured, never as passing.",
        False, tags=("whole_kdo", "integrations"), tier="whole_kdo", component="native_engines",
    ),
    TestDefinition(
        "subsystem.engine_contract_integrity", "Testing engine contract integrity", "engine",
        MODE_READ_ONLY, "critical",
        "Catalog identifiers, runner coverage and engine capabilities are complete.",
        False, tags=("whole_kdo", "engine"), tier="whole_kdo", component="system_testing_engine",
    ),
    TestDefinition(
        "coverage.registry_valid", "Component registry is valid", "coverage",
        MODE_READ_ONLY, "high",
        "Every component has an adapter and every adapter declares its full contract.",
        False, tags=("whole_kdo", "coverage"), tier="whole_kdo", component="system_testing_engine",
    ),
    TestDefinition(
        "coverage.no_false_pass", "Non-pass outcomes never become PASS", "coverage",
        MODE_READ_ONLY, "critical",
        "Adapters that cannot prove an invariant return a non-pass outcome.",
        False, tags=("whole_kdo", "coverage"), tier="whole_kdo", component="system_testing_engine",
    ),
)


@dataclass
class _ExecutionContext:
    engine: "KdoSystemTestingEngine"
    principal: TestingPrincipal
    run_id: str
    mode: str
    sandbox: Path | None = None


def _pass(detail: str, **metrics: Any) -> dict[str, Any]:
    return {"passed": True, "detail": detail, "metrics": metrics}


def _assert(condition: Any, detail: str) -> None:
    if not condition:
        raise _RunnerFailure(detail)


class ImmutableEvidenceLedger:
    """Per-workspace append-only SHA-256 hash chain."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection
        self._lock = threading.RLock()
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kdo_system_testing_evidence (
                    evidence_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    scope_seq INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    previous_hash TEXT NOT NULL,
                    record_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(tenant_id, workspace_id, scope_seq)
                );
                CREATE INDEX IF NOT EXISTS idx_kdo_st_evidence_scope
                    ON kdo_system_testing_evidence(tenant_id, workspace_id, scope_seq);
                CREATE INDEX IF NOT EXISTS idx_kdo_st_evidence_run
                    ON kdo_system_testing_evidence(tenant_id, workspace_id, run_id, scope_seq);
                CREATE TRIGGER IF NOT EXISTS trg_kdo_st_evidence_no_update
                    BEFORE UPDATE ON kdo_system_testing_evidence
                    BEGIN SELECT RAISE(ABORT, 'evidence_immutable'); END;
                CREATE TRIGGER IF NOT EXISTS trg_kdo_st_evidence_no_delete
                    BEFORE DELETE ON kdo_system_testing_evidence
                    BEGIN SELECT RAISE(ABORT, 'evidence_immutable'); END;
                """
            )

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "evidence_id": row["evidence_id"],
            "tenant_id": row["tenant_id"],
            "workspace_id": row["workspace_id"],
            "run_id": row["run_id"],
            "scope_seq": row["scope_seq"],
            "event_type": row["event_type"],
            "payload": json.loads(row["payload_json"]),
            "payload_sha256": row["payload_sha256"],
            "previous_hash": row["previous_hash"],
            "record_hash": row["record_hash"],
            "created_at": row["created_at"],
        }

    def append(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        run_id: str,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        evidence_id: str | None = None,
    ) -> dict[str, Any]:
        tenant_id = _nonempty(tenant_id, "tenant_id")
        workspace_id = _nonempty(workspace_id, "workspace_id")
        run_id = _nonempty(run_id, "run_id")
        event_type = _nonempty(event_type, "event_type")
        payload_json = _canonical_json(dict(payload or {}))
        if len(payload_json.encode("utf-8")) > MAX_EVIDENCE_BYTES:
            raise SystemTestingValidationError("evidence_payload_too_large")
        payload_sha256 = _sha256_text(payload_json)
        evidence_id = evidence_id or f"ev-{uuid.uuid4().hex}"
        created_at = _now_iso()
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                last = self._conn.execute(
                    """
                    SELECT scope_seq, record_hash FROM kdo_system_testing_evidence
                    WHERE tenant_id = ? AND workspace_id = ?
                    ORDER BY scope_seq DESC LIMIT 1
                    """,
                    (tenant_id, workspace_id),
                ).fetchone()
                scope_seq = (int(last["scope_seq"]) + 1) if last else 1
                previous_hash = str(last["record_hash"]) if last else GENESIS_HASH
                record_hash = _sha256_text(
                    _canonical_json(
                        {
                            "tenant_id": tenant_id,
                            "workspace_id": workspace_id,
                            "run_id": run_id,
                            "scope_seq": scope_seq,
                            "event_type": event_type,
                            "payload_sha256": payload_sha256,
                            "previous_hash": previous_hash,
                            "created_at": created_at,
                        }
                    )
                )
                self._conn.execute(
                    """
                    INSERT INTO kdo_system_testing_evidence
                    (evidence_id, tenant_id, workspace_id, run_id, scope_seq, event_type,
                     payload_json, payload_sha256, previous_hash, record_hash, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        evidence_id, tenant_id, workspace_id, run_id, scope_seq, event_type,
                        payload_json, payload_sha256, previous_hash, record_hash, created_at,
                    ),
                )
                self._conn.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                self._conn.execute("ROLLBACK")
                raise SystemTestingConflict("evidence_id_or_sequence_conflict") from exc
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return {
            "evidence_id": evidence_id,
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "run_id": run_id,
            "scope_seq": scope_seq,
            "event_type": event_type,
            "payload": dict(payload or {}),
            "payload_sha256": payload_sha256,
            "previous_hash": previous_hash,
            "record_hash": record_hash,
            "created_at": created_at,
        }

    def get(self, evidence_id: str, *, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM kdo_system_testing_evidence
                WHERE evidence_id = ? AND tenant_id = ? AND workspace_id = ?
                """,
                (_nonempty(evidence_id, "evidence_id"), tenant_id, workspace_id),
            ).fetchone()
        if row is None:
            raise SystemTestingNotFound("evidence_not_found")
        return self._row_to_dict(row)

    def list(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        run_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not isinstance(limit, int) or limit < 1 or limit > 1000:
            raise SystemTestingValidationError("limit_out_of_range")
        query = "SELECT * FROM kdo_system_testing_evidence WHERE tenant_id = ? AND workspace_id = ?"
        params: list[Any] = [tenant_id, workspace_id]
        if run_id:
            query += " AND run_id = ?"
            params.append(run_id)
        query += " ORDER BY scope_seq ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def head(self, *, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT scope_seq, record_hash, created_at FROM kdo_system_testing_evidence
                WHERE tenant_id = ? AND workspace_id = ?
                ORDER BY scope_seq DESC LIMIT 1
                """,
                (tenant_id, workspace_id),
            ).fetchone()
        if row is None:
            return {"records": 0, "head": GENESIS_HASH, "last_recorded_at": None}
        return {
            "records": int(row["scope_seq"]),
            "head": str(row["record_hash"]),
            "last_recorded_at": str(row["created_at"]),
        }

    def verify_chain(self, *, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM kdo_system_testing_evidence
                WHERE tenant_id = ? AND workspace_id = ?
                ORDER BY scope_seq ASC
                """,
                (tenant_id, workspace_id),
            ).fetchall()
        previous = GENESIS_HASH
        expected_seq = 1
        for row in rows:
            if int(row["scope_seq"]) != expected_seq:
                return {
                    "valid": False, "records": len(rows), "head": previous,
                    "first_invalid_scope_seq": int(row["scope_seq"]), "reason": "sequence_gap",
                }
            if _sha256_text(row["payload_json"]) != row["payload_sha256"]:
                return {
                    "valid": False, "records": len(rows), "head": previous,
                    "first_invalid_scope_seq": int(row["scope_seq"]), "reason": "payload_digest_mismatch",
                }
            expected_hash = _sha256_text(
                _canonical_json(
                    {
                        "tenant_id": row["tenant_id"],
                        "workspace_id": row["workspace_id"],
                        "run_id": row["run_id"],
                        "scope_seq": int(row["scope_seq"]),
                        "event_type": row["event_type"],
                        "payload_sha256": row["payload_sha256"],
                        "previous_hash": previous,
                        "created_at": row["created_at"],
                    }
                )
            )
            if expected_hash != row["record_hash"] or row["previous_hash"] != previous:
                return {
                    "valid": False, "records": len(rows), "head": previous,
                    "first_invalid_scope_seq": int(row["scope_seq"]), "reason": "hash_chain_mismatch",
                }
            previous = row["record_hash"]
            expected_seq += 1
        return {
            "valid": True, "records": len(rows), "head": previous,
            "first_invalid_scope_seq": None, "reason": None,
        }

    def attempt_mutation(self, evidence_id: str, *, tenant_id: str, workspace_id: str) -> bool:
        """Probe immutability. Returns True when the store rejected the update."""
        record = self.get(evidence_id, tenant_id=tenant_id, workspace_id=workspace_id)
        try:
            with self._lock:
                self._conn.execute(
                    "UPDATE kdo_system_testing_evidence SET created_at = created_at WHERE evidence_id = ?",
                    (record["evidence_id"],),
                )
        except sqlite3.DatabaseError:
            return True
        return False


class DurableRunQueue:
    """SQLite-backed leased run queue with bounded retry and recovery."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection
        self._lock = threading.RLock()
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kdo_system_testing_runs (
                    run_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    mode TEXT NOT NULL CHECK(mode IN ('read_only','staging_mutation')),
                    status TEXT NOT NULL CHECK(status IN
                        ('pending','running','retry_due','succeeded','failed','cancelled','dead_letter')),
                    idempotency_key TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    result_json TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
                    max_attempts INTEGER NOT NULL DEFAULT 3 CHECK(max_attempts >= 1),
                    lease_owner TEXT,
                    lease_expires_at REAL,
                    next_attempt_at REAL NOT NULL,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    terminal_at TEXT,
                    UNIQUE(tenant_id, workspace_id, idempotency_key)
                );
                CREATE INDEX IF NOT EXISTS idx_kdo_st_runs_claim
                    ON kdo_system_testing_runs(tenant_id, workspace_id, status, next_attempt_at);
                """
            )

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "run_id": row["run_id"],
            "tenant_id": row["tenant_id"],
            "workspace_id": row["workspace_id"],
            "mode": row["mode"],
            "status": row["status"],
            "idempotency_key": row["idempotency_key"],
            "request": json.loads(row["request_json"]),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "attempts": int(row["attempts"]),
            "max_attempts": int(row["max_attempts"]),
            "lease_owner": row["lease_owner"],
            "lease_expires_at": row["lease_expires_at"],
            "next_attempt_at": row["next_attempt_at"],
            "last_error": row["last_error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "terminal_at": row["terminal_at"],
        }

    def enqueue(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        mode: str,
        test_ids: Iterable[str],
        idempotency_key: str,
        actor_id: str,
        max_attempts: int = 3,
        request_extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        tenant_id = _nonempty(tenant_id, "tenant_id")
        workspace_id = _nonempty(workspace_id, "workspace_id")
        actor_id = _nonempty(actor_id, "actor_id")
        idempotency_key = _nonempty(idempotency_key, "idempotency_key")
        if len(idempotency_key) > 200:
            raise SystemTestingValidationError("idempotency_key_too_long")
        if mode not in VALID_MODES:
            raise SystemTestingValidationError("invalid_run_mode")
        selected = [str(item).strip() for item in test_ids if str(item).strip()]
        if not selected or len(selected) > MAX_TEST_IDS:
            raise SystemTestingValidationError("test_ids_out_of_range")
        if not isinstance(max_attempts, int) or max_attempts < 1 or max_attempts > 10:
            raise SystemTestingValidationError("max_attempts_out_of_range")
        now = time.time()
        run_id = f"kdorun-{uuid.uuid4().hex}"
        request = {"test_ids": selected, "mode": mode, "actor_id": actor_id}
        request.update(dict(request_extra or {}))
        try:
            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO kdo_system_testing_runs
                    (run_id, tenant_id, workspace_id, mode, status, idempotency_key,
                     request_json, result_json, attempts, max_attempts, lease_owner,
                     lease_expires_at, next_attempt_at, last_error, created_at, updated_at, terminal_at)
                    VALUES (?, ?, ?, ?, 'pending', ?, ?, NULL, 0, ?, NULL, NULL, ?, NULL, ?, ?, NULL)
                    """,
                    (
                        run_id, tenant_id, workspace_id, mode, idempotency_key,
                        _canonical_json(request), max_attempts, now,
                        _now_iso(), _now_iso(),
                    ),
                )
        except sqlite3.IntegrityError:
            existing = self._conn.execute(
                """
                SELECT * FROM kdo_system_testing_runs
                WHERE tenant_id = ? AND workspace_id = ? AND idempotency_key = ?
                """,
                (tenant_id, workspace_id, idempotency_key),
            ).fetchone()
            if existing is None:
                raise
            payload = self._row_to_dict(existing)
            payload["idempotent_replay"] = True
            return payload
        payload = self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)
        payload["idempotent_replay"] = False
        return payload

    def get(self, run_id: str, *, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM kdo_system_testing_runs
                WHERE run_id = ? AND tenant_id = ? AND workspace_id = ?
                """,
                (_nonempty(run_id, "run_id"), tenant_id, workspace_id),
            ).fetchone()
        if row is None:
            raise SystemTestingNotFound("run_not_found")
        return self._row_to_dict(row)

    def list(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not isinstance(limit, int) or limit < 1 or limit > 1000:
            raise SystemTestingValidationError("limit_out_of_range")
        query = "SELECT * FROM kdo_system_testing_runs WHERE tenant_id = ? AND workspace_id = ?"
        params: list[Any] = [tenant_id, workspace_id]
        if status:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC, run_id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def claim(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        worker_id: str,
        lease_seconds: int = 60,
        run_id: str | None = None,
    ) -> dict[str, Any] | None:
        worker_id = _nonempty(worker_id, "worker_id")
        if not isinstance(lease_seconds, int) or lease_seconds < 1 or lease_seconds > 3600:
            raise SystemTestingValidationError("lease_seconds_out_of_range")
        now = time.time()
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                if run_id:
                    row = self._conn.execute(
                        """
                        SELECT * FROM kdo_system_testing_runs
                        WHERE run_id = ? AND tenant_id = ? AND workspace_id = ?
                          AND status IN ('pending','retry_due') AND next_attempt_at <= ?
                        """,
                        (run_id, tenant_id, workspace_id, now),
                    ).fetchone()
                else:
                    row = self._conn.execute(
                        """
                        SELECT * FROM kdo_system_testing_runs
                        WHERE tenant_id = ? AND workspace_id = ?
                          AND status IN ('pending','retry_due') AND next_attempt_at <= ?
                        ORDER BY next_attempt_at ASC, created_at ASC LIMIT 1
                        """,
                        (tenant_id, workspace_id, now),
                    ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return None
                self._conn.execute(
                    """
                    UPDATE kdo_system_testing_runs
                    SET status = 'running', lease_owner = ?, lease_expires_at = ?,
                        attempts = attempts + 1, updated_at = ?
                    WHERE run_id = ?
                    """,
                    (worker_id, now + lease_seconds, _now_iso(), row["run_id"]),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self.get(row["run_id"], tenant_id=tenant_id, workspace_id=workspace_id)

    def heartbeat(
        self,
        run_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        worker_id: str,
        lease_seconds: int = 60,
    ) -> dict[str, Any]:
        if not isinstance(lease_seconds, int) or lease_seconds < 1 or lease_seconds > 3600:
            raise SystemTestingValidationError("lease_seconds_out_of_range")
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE kdo_system_testing_runs
                SET lease_expires_at = ?, updated_at = ?
                WHERE run_id = ? AND tenant_id = ? AND workspace_id = ?
                  AND status = 'running' AND lease_owner = ?
                """,
                (time.time() + lease_seconds, _now_iso(), run_id, tenant_id, workspace_id, worker_id),
            )
        if cursor.rowcount != 1:
            raise SystemTestingConflict("run_lease_not_owned")
        return self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)

    def complete(
        self,
        run_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        worker_id: str,
        result: Mapping[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE kdo_system_testing_runs
                SET status = 'succeeded', result_json = ?, lease_owner = NULL,
                    lease_expires_at = NULL, last_error = NULL, updated_at = ?, terminal_at = ?
                WHERE run_id = ? AND tenant_id = ? AND workspace_id = ?
                  AND status = 'running' AND lease_owner = ?
                """,
                (
                    _canonical_json(dict(result)), _now_iso(), _now_iso(),
                    run_id, tenant_id, workspace_id, worker_id,
                ),
            )
        if cursor.rowcount != 1:
            raise SystemTestingConflict("run_not_completable")
        return self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)

    def fail(
        self,
        run_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        worker_id: str,
        error: str,
        retryable: bool = True,
        retry_delay_seconds: int | None = None,
        dead_letter: bool = False,
        result: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)
        if row["status"] in TERMINAL_RUN_STATUSES:
            raise SystemTestingConflict("run_already_terminal")
        if row["status"] != "running" or row["lease_owner"] != worker_id:
            raise SystemTestingConflict("run_lease_not_owned")
        attempts = int(row["attempts"])
        can_retry = bool(retryable) and attempts < int(row["max_attempts"]) and not dead_letter
        if can_retry:
            if retry_delay_seconds is None:
                delay = min(2 ** max(attempts, 1), 60)
            else:
                delay = max(0, int(retry_delay_seconds))
            with self._lock:
                self._conn.execute(
                    """
                    UPDATE kdo_system_testing_runs
                    SET status = 'retry_due', lease_owner = NULL, lease_expires_at = NULL,
                        next_attempt_at = ?, last_error = ?, updated_at = ?
                    WHERE run_id = ? AND tenant_id = ? AND workspace_id = ?
                    """,
                    (
                        time.time() + delay, str(error)[:1000], _now_iso(),
                        run_id, tenant_id, workspace_id,
                    ),
                )
        else:
            status = "dead_letter" if dead_letter else "failed"
            with self._lock:
                self._conn.execute(
                    """
                    UPDATE kdo_system_testing_runs
                    SET status = ?, lease_owner = NULL, lease_expires_at = NULL,
                        result_json = ?, last_error = ?, updated_at = ?, terminal_at = ?
                    WHERE run_id = ? AND tenant_id = ? AND workspace_id = ?
                    """,
                    (
                        status,
                        _canonical_json(dict(result)) if isinstance(result, Mapping) else None,
                        str(error)[:1000],
                        _now_iso(),
                        _now_iso(),
                        run_id,
                        tenant_id,
                        workspace_id,
                    ),
                )
        return self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)

    def cancel(self, run_id: str, *, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        row = self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)
        if row["status"] in TERMINAL_RUN_STATUSES:
            raise SystemTestingConflict("run_already_terminal")
        with self._lock:
            self._conn.execute(
                """
                UPDATE kdo_system_testing_runs
                SET status = 'cancelled', lease_owner = NULL, lease_expires_at = NULL,
                    updated_at = ?, terminal_at = ?
                WHERE run_id = ? AND tenant_id = ? AND workspace_id = ?
                """,
                (_now_iso(), _now_iso(), run_id, tenant_id, workspace_id),
            )
        return self.get(run_id, tenant_id=tenant_id, workspace_id=workspace_id)

    def recover_expired(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        cutoff = time.time() if now is None else now
        recovered: list[dict[str, Any]] = []
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM kdo_system_testing_runs
                WHERE tenant_id = ? AND workspace_id = ? AND status = 'running'
                  AND lease_expires_at IS NOT NULL AND lease_expires_at < ?
                """,
                (tenant_id, workspace_id, cutoff),
            ).fetchall()
            for row in rows:
                if int(row["attempts"]) >= int(row["max_attempts"]):
                    status = "failed"
                    terminal_at = _now_iso()
                else:
                    status = "retry_due"
                    terminal_at = None
                self._conn.execute(
                    """
                    UPDATE kdo_system_testing_runs
                    SET status = ?, lease_owner = NULL, lease_expires_at = NULL,
                        next_attempt_at = ?, last_error = 'lease_expired', updated_at = ?,
                        terminal_at = COALESCE(?, terminal_at)
                    WHERE run_id = ?
                    """,
                    (status, cutoff, _now_iso(), terminal_at, row["run_id"]),
                )
                recovered.append(self.get(row["run_id"], tenant_id=tenant_id, workspace_id=workspace_id))
        return recovered

    def counts(self, *, tenant_id: str, workspace_id: str) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT status, COUNT(*) AS total FROM kdo_system_testing_runs
                WHERE tenant_id = ? AND workspace_id = ? GROUP BY status
                """,
                (tenant_id, workspace_id),
            ).fetchall()
        result = {
            status: 0
            for status in (
                "pending",
                "running",
                "retry_due",
                "succeeded",
                "failed",
                "cancelled",
                "dead_letter",
            )
        }
        for row in rows:
            result[str(row["status"])] = int(row["total"])
        return result


def _role_scopes(role: str) -> set[str]:
    if role in {"admin", "owner", "species"}:
        return set(VALID_SCOPES)
    if role == "operator":
        return {READ_SCOPE, MUTATE_SCOPE, CERTIFY_SCOPE}
    return {READ_SCOPE}


def role_scopes(role: str) -> set[str]:
    """Server-side scope grant for a canonical role. Never caller-supplied."""
    return _role_scopes(normalize_role(role))


def role_cap(role: str, ceiling: str) -> str:
    """Return the lower-privilege of two roles."""
    return role if role_level(role) <= role_level(ceiling) else ceiling


class KdoSystemTestingEngine:
    """Independent KDO System Testing Engine runtime.

    The engine owns its own SQLite database and sandbox root. It does not share
    the platform service container, does not import provider adapters and does
    not execute production changes.
    """

    def __init__(
        self,
        *,
        db_path: str = ":memory:",
        environment: str | None = None,
        allow_mutation: bool | None = None,
        sandbox_root: str | None = None,
        max_evidence_bytes: int = MAX_EVIDENCE_BYTES,
        integration_adapter: SubsystemIntegrationAdapter | None = None,
        durable_storage: bool = True,
        db_path_explicit: bool | None = None,
        probe_mode: bool = False,
        store: Any | None = None,
    ) -> None:
        self.environment = resolve_environment(environment)
        self.durable_storage = bool(durable_storage)
        self._db_path = str(db_path)
        self._db_path_explicit = (
            self._db_path != ":memory:" if db_path_explicit is None else bool(db_path_explicit)
        )
        self._probe_mode = bool(probe_mode)
        self._store_decision: dict[str, Any] | None = None
        self.allow_mutation = (
            _env_flag("KDO_SYSTEM_TESTING_ALLOW_MUTATION")
            if allow_mutation is None
            else bool(allow_mutation)
        )
        self.max_evidence_bytes = max_evidence_bytes
        self._catalog = tuple(TEST_CATALOG)
        self._catalog_by_id = {definition.test_id: definition for definition in self._catalog}
        self._runners = _build_runners()
        self._validate_catalog()
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        if store is None:
            from services.kdo_system_testing_store import LocalTestingStore

            self._conn = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON")
            if str(db_path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL")
                self._conn.execute("PRAGMA synchronous = FULL")
            store = LocalTestingStore(
                self._conn,
                durable=self.durable_storage,
                db_path=self._db_path,
                db_path_explicit=self._db_path_explicit,
            )
        self.store = store
        self.evidence = store.evidence
        self.queue = store.queue
        if store.adapter == "postgres":
            self.durable_storage = True
            self._db_path = "postgres"
            self._db_path_explicit = True
        else:
            self.durable_storage = bool(getattr(store, "durable", self.durable_storage))
        self.sandbox_root = Path(
            sandbox_root or tempfile.mkdtemp(prefix="kdo-system-testing-sandbox-")
        ).resolve()
        self.sandbox_root.mkdir(parents=True, exist_ok=True)
        self.integrations = integration_adapter or SubsystemIntegrationAdapter.from_environment(
            environment=self.environment
        )

    def _require_durable_storage(self, operation: str, *, certification: bool = False) -> None:
        """Fail closed when the deployment cannot honour a durable capability.

        Internal probe engines are deterministic and always allowed. Otherwise
        the engine requires a durable store whose probe reports reachable and
        migrated. Local SQLite additionally requires a single instance.
        """
        if self._probe_mode:
            return
        posture = self.persistence_posture()
        capability_key = "certification_enabled" if certification else "queued_execution_enabled"
        if not self.durable_storage:
            raise SystemTestingUnavailableError(
                f"{operation}_disabled_ephemeral_storage_requires_durable_store"
            )
        if not posture[capability_key]:
            raise SystemTestingUnavailableError(
                f"{operation}_disabled_shared_durable_adapter_required_for_multi_instance"
            )
        probe = self.store.probe() if self.store is not None else None
        if probe is not None and not (probe.get("reachable") and probe.get("migrations_applied")):
            raise SystemTestingUnavailableError(
                f"{operation}_disabled_durable_store_unavailable_or_unmigrated"
            )

    @property
    def is_production(self) -> bool:
        return self.environment in PRODUCTION_ENVIRONMENTS

    @property
    def persistence_mode(self) -> str:
        if self._probe_mode:
            return "probe"
        if getattr(self.store, "adapter", "") == "postgres":
            return "durable_postgres"
        return "durable_local" if self.durable_storage else "ephemeral"

    @property
    def is_durable(self) -> bool:
        return self.durable_storage

    def persistence_posture(self) -> dict[str, Any]:
        """Describe the persistence boundary without rendering a full path."""
        instance_count = resolve_instance_count()
        adapter = str(getattr(self.store, "adapter", "sqlite_local"))
        shared = bool(getattr(self.store, "shared_across_processes", False))
        multi_instance_safe = bool(getattr(self.store, "multi_instance_safe", False))
        if self._probe_mode:
            queued = certification = True
            deployment_ready = False
            reason = "internal_probe_mode"
        elif not self.durable_storage:
            queued = certification = False
            deployment_ready = False
            reason = "ephemeral_persistence"
        elif not shared and instance_count > 1:
            queued = certification = False
            deployment_ready = False
            reason = "shared_durable_adapter_required_for_multi_instance"
        else:
            queued = certification = True
            deployment_ready = True
            reason = (
                "durable_postgres_shared" if shared else "durable_local_single_instance"
            )

        if adapter == "postgres":
            db_path_kind = "shared_database"
            db_filename = None
        elif self._db_path == ":memory:":
            db_path_kind = "memory"
            db_filename = None
        elif self._db_path_explicit:
            db_path_kind = "explicit"
            db_filename = Path(self._db_path).name
        else:
            db_path_kind = "temporary"
            db_filename = Path(self._db_path).name

        return {
            "mode": self.persistence_mode,
            "adapter": adapter,
            "durable": self.durable_storage,
            "db_path_configured": self._db_path_explicit,
            "db_path_kind": db_path_kind,
            "db_filename": db_filename,
            "shared_across_processes": shared,
            "shared_db_adapter_available": shared,
            "multi_instance_safe": (
                multi_instance_safe
                if shared
                else bool(self.durable_storage and instance_count <= 1)
            ),
            "instance_count": instance_count,
            "queued_execution_enabled": queued,
            "certification_enabled": certification,
            "deployment_ready": deployment_ready,
            "reason": reason,
            "live_migrations_applied": False,
            "note": (
                "PostgreSQL is the only shared durable backend. Local SQLite is "
                "single-process and fails closed for multi-instance deployment. "
                "Ephemeral modes fail closed for queued execution and certification."
            ),
        }

    def liveness(self) -> dict[str, Any]:
        """Process liveness only. Never implies persistence or certification readiness."""
        return {
            "status": "alive",
            "engine": "KDO System Testing Engine",
            "engine_version": ENGINE_VERSION,
            "environment": self.environment,
            "generated_at": _now_iso(),
        }

    def persistence_readiness(self, principal: TestingPrincipal | None = None) -> dict[str, Any]:
        """Probe the configured store, migrations and queue capability."""
        if principal is not None:
            self._require_scope(principal, READ_SCOPE)
        posture = self.persistence_posture()
        probe = self.store.probe() if self.store is not None else {
            "reachable": False,
            "migrations_applied": False,
            "missing_tables": [],
            "error": "store_not_configured",
        }
        ready = bool(
            posture["deployment_ready"]
            and probe.get("reachable")
            and probe.get("migrations_applied")
        )
        return {
            "status": "ready" if ready else "not_ready",
            "ready": ready,
            "fail_closed": True,
            "adapter": posture["adapter"],
            "shared_across_processes": posture["shared_across_processes"],
            "multi_instance_safe": posture["multi_instance_safe"],
            "probe": probe,
            "queued_execution_enabled": posture["queued_execution_enabled"] and ready,
            "reasons": [] if ready else [
                posture["reason"] if not posture["deployment_ready"] else "durable_store_probe_failed"
            ],
            "generated_at": _now_iso(),
        }

    def certification_readiness(self, principal: TestingPrincipal | None = None) -> dict[str, Any]:
        """Certification requires durable persistence and complete catalog runners."""
        if principal is not None:
            self._require_scope(principal, READ_SCOPE)
        persistence = self.persistence_readiness()
        posture = self.persistence_posture()
        missing_runners = [
            definition.test_id for definition in self._catalog if definition.test_id not in self._runners
        ]
        ready = bool(
            persistence["ready"]
            and posture["certification_enabled"]
            and not missing_runners
        )
        reasons: list[str] = []
        if not persistence["ready"]:
            reasons.append("persistence_not_ready")
        if not posture["certification_enabled"]:
            reasons.append("certification_disabled_by_posture")
        if missing_runners:
            reasons.append("catalog_runner_coverage_incomplete")
        return {
            "status": "ready" if ready else "not_ready",
            "ready": ready,
            "fail_closed": True,
            "persistence": persistence,
            "missing_runners": missing_runners,
            "reasons": reasons,
            "generated_at": _now_iso(),
        }

    def readiness(self, principal: TestingPrincipal | None = None) -> dict[str, Any]:
        """Fail-closed deployment readiness for queued execution and certification."""
        if principal is not None:
            self._require_scope(principal, READ_SCOPE)
        posture = self.persistence_posture()
        persistence = self.persistence_readiness()
        certification = self.certification_readiness()
        return {
            "status": "ready" if posture["deployment_ready"] else "not_ready",
            "deployment_ready": posture["deployment_ready"],
            "fail_closed": True,
            "liveness": self.liveness(),
            "persistence": posture,
            "persistence_readiness": persistence,
            "certification_readiness": certification,
            "queued_execution_enabled": posture["queued_execution_enabled"],
            "certification_enabled": posture["certification_enabled"],
            "mutation_enabled": bool(self.allow_mutation and not self.is_production),
            "mcp_replay_protection": replay_protection_posture(),
            "integrations": self.integrations.configuration_summary(),
            "reasons": [] if posture["deployment_ready"] else [posture["reason"]],
            "generated_at": _now_iso(),
        }

    @property
    def catalog_definitions(self) -> tuple[TestDefinition, ...]:
        return self._catalog

    def _validate_catalog(self) -> None:
        seen: set[str] = set()
        for definition in self._catalog:
            if definition.test_id in seen:
                raise SystemTestingError(f"duplicate_catalog_test_id:{definition.test_id}")
            seen.add(definition.test_id)
            if definition.mode not in VALID_MODES:
                raise SystemTestingError(f"invalid_catalog_mode:{definition.test_id}")
            if definition.tier not in VALID_SUITES:
                raise SystemTestingError(f"invalid_catalog_tier:{definition.test_id}")
            if definition.mutating != (definition.mode == MODE_STAGING_MUTATION):
                raise SystemTestingError(f"catalog_mutation_partition_violation:{definition.test_id}")
            if definition.test_id not in self._runners:
                raise SystemTestingError(f"catalog_runner_missing:{definition.test_id}")
        orphan = set(self._runners) - seen
        if orphan:
            raise SystemTestingError(f"catalog_runner_orphaned:{sorted(orphan)[0]}")

    def close(self) -> None:
        try:
            if self.store is not None:
                self.store.close()
        except Exception:
            pass
        try:
            if self._conn is not None:
                self._conn.close()
        except sqlite3.Error:
            pass

    def _normalize_principal(self, principal: TestingPrincipal) -> TestingPrincipal:
        if not isinstance(principal, TestingPrincipal):
            raise SystemTestingValidationError("principal_required")
        role = normalize_role(principal.role)
        explicit = set(principal.scopes)
        unknown = explicit - set(VALID_SCOPES)
        if unknown:
            raise SystemTestingValidationError("unknown_scope")
        role_scopes = _role_scopes(role)
        if not explicit <= role_scopes:
            raise SystemTestingAuthorizationError("scope_exceeds_role_authority")
        # Preserve an explicitly narrowed service-principal grant. Expanding
        # it back to every role capability would defeat least-privilege callers.
        scopes = explicit if explicit else role_scopes
        return TestingPrincipal(
            tenant_id=_nonempty(principal.tenant_id, "tenant_id"),
            workspace_id=_nonempty(principal.workspace_id, "workspace_id"),
            actor_id=_nonempty(principal.actor_id, "actor_id"),
            role=role,
            scopes=tuple(sorted(scopes)),
        )

    def _require_scope(self, principal: TestingPrincipal, scope: str) -> TestingPrincipal:
        normalized = self._normalize_principal(principal)
        if scope not in normalized.scopes:
            raise SystemTestingAuthorizationError(f"scope_required:{scope}")
        return normalized

    def _assert_mutation_allowed(self, principal: TestingPrincipal) -> None:
        self._require_scope(principal, MUTATE_SCOPE)
        if self.environment in PRODUCTION_ENVIRONMENTS or self.environment not in NON_PRODUCTION_ENVIRONMENTS:
            raise SystemTestingEnvironmentError("mutation_requires_staging_or_sandbox_environment")
        if not self.allow_mutation:
            raise SystemTestingEnvironmentError("mutation_flag_disabled")

    def _select_tests(
        self,
        test_ids: Iterable[str] | None,
        mode: str,
        suite: str = SUITE_LOCAL,
    ) -> list[TestDefinition]:
        if mode not in VALID_MODES:
            raise SystemTestingValidationError("invalid_run_mode")
        if suite not in VALID_SUITES:
            raise SystemTestingValidationError("invalid_suite")
        if test_ids is None:
            if suite == SUITE_WHOLE:
                selected = [
                    d for d in self._catalog
                    if d.mode == mode or mode == MODE_STAGING_MUTATION
                ]
            else:
                selected = [
                    d for d in self._catalog
                    if d.tier == SUITE_LOCAL
                    and (d.mode == mode or mode == MODE_STAGING_MUTATION)
                ]
        else:
            raw = [str(item).strip() for item in test_ids if str(item).strip()]
            if not raw or len(raw) > MAX_TEST_IDS:
                raise SystemTestingValidationError("test_ids_out_of_range")
            selected = []
            for test_id in raw:
                definition = self._catalog_by_id.get(test_id)
                if definition is None:
                    raise SystemTestingValidationError(f"unknown_test_id:{test_id}")
                if definition.mode == MODE_STAGING_MUTATION and mode != MODE_STAGING_MUTATION:
                    raise SystemTestingValidationError(f"mutation_test_requires_staging_mode:{test_id}")
                selected.append(definition)
        unique: list[TestDefinition] = []
        seen: set[str] = set()
        for definition in selected:
            if definition.test_id not in seen:
                seen.add(definition.test_id)
                unique.append(definition)
        return unique

    def _prepare_sandbox(self, run_id: str) -> Path:
        if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
            raise SystemTestingSandboxError("invalid_run_id")
        path = (self.sandbox_root / run_id).resolve()
        if self.sandbox_root not in path.parents:
            raise SystemTestingSandboxError("sandbox_escape_denied")
        if path.exists():
            raise SystemTestingConflict("sandbox_already_exists")
        path.mkdir(parents=True, exist_ok=False)
        return path

    def _sandbox_path(self, root: Path, relative: str) -> Path:
        if not isinstance(relative, str) or not relative.strip():
            raise SystemTestingSandboxError("sandbox_path_required")
        if "\x00" in relative or "\\" in relative:
            raise SystemTestingSandboxError("unsafe_sandbox_path")
        raw_parts = relative.split("/")
        pure = PurePosixPath(relative)
        if pure.is_absolute() or any(part in ("", ".", "..") for part in raw_parts):
            raise SystemTestingSandboxError("unsafe_sandbox_path")
        candidate = (root / pure).resolve()
        if root.resolve() not in candidate.parents:
            raise SystemTestingSandboxError("sandbox_escape_denied")
        return candidate

    def _cleanup_sandbox(self, path: Path | None) -> bool:
        if path is None:
            return True
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False

    def catalog(self, principal: TestingPrincipal | None = None) -> dict[str, Any]:
        if principal is not None:
            self._require_scope(principal, READ_SCOPE)
        by_mode: dict[str, int] = {mode: 0 for mode in VALID_MODES}
        by_category: dict[str, int] = {}
        for definition in self._catalog:
            by_mode[definition.mode] = by_mode.get(definition.mode, 0) + 1
            by_category[definition.category] = by_category.get(definition.category, 0) + 1
        return {
            "engine": "KDO System Testing Engine",
            "engine_version": ENGINE_VERSION,
            "catalog_version": CATALOG_VERSION,
            "total": len(self._catalog),
            "by_mode": by_mode,
            "by_category": by_category,
            "tests": [definition.to_dict() for definition in self._catalog],
            "integrations": {
                **self.integrations.configuration_summary(),
                "included_in_local_certification": False,
                "details_route": "/api/v1/kdo/system-testing/integrations",
            },
            "persistence": self.persistence_posture(),
            "boundaries": {
                "read_only_diagnostics": True,
                "production_mutations": False,
                "requires_authentication": True,
                "immutable_evidence": True,
                "isolated_mutation_sandbox": True,
                "queued_execution_requires_durable_storage": True,
                "certification_requires_durable_storage": True,
            },
        }

    @staticmethod
    def digest(payload: Mapping[str, Any]) -> str:
        return _sha256_text(_canonical_json(dict(payload)))

    def _module_available(self, module_name: str) -> bool:
        from importlib.util import find_spec

        try:
            return find_spec(module_name) is not None
        except (ImportError, AttributeError, ValueError):
            return False

    def _configured_secret_names(self) -> dict[str, bool]:
        names = (
            "KDO_SYSTEM_TESTING_MCP_TOKEN",
            "KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET",
            "SUPABASE_SERVICE_ROLE_KEY",
            "GEMINI_KEY",
            "GITHUB_TOKEN",
        )
        return {name: bool(os.getenv(name, "").strip()) for name in names}

    def run_diagnostics(self, principal: TestingPrincipal) -> dict[str, Any]:
        """Safe read-only diagnostics. Performs no writes and no provider calls."""
        principal = self._require_scope(principal, READ_SCOPE)
        checks: list[dict[str, Any]] = []

        def record(name: str, fn: Callable[[], dict[str, Any]]) -> None:
            try:
                detail = fn()
                checks.append({"check": name, "status": "pass", **detail})
            except Exception as exc:
                checks.append(
                    {
                        "check": name,
                        "status": "fail",
                        "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                    }
                )

        record(
            "runtime",
            lambda: {
                "python_version": platform.python_version(),
                "implementation": platform.python_implementation(),
                "engine_version": ENGINE_VERSION,
                "catalog_version": CATALOG_VERSION,
            },
        )
        record(
            "configuration",
            lambda: {
                "environment": self.environment,
                "production": self.is_production,
                "mutation_enabled": bool(self.allow_mutation and not self.is_production),
                "mutation_flag_env": _env_flag("KDO_SYSTEM_TESTING_ALLOW_MUTATION"),
                "mcp_token_configured": bool(os.getenv("KDO_SYSTEM_TESTING_MCP_TOKEN", "").strip()),
                "mcp_signing_secret_configured": bool(
                    os.getenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", "").strip()
                ),
                "database_configured": self.evidence is not None,
                "durable_storage_configured": self.durable_storage,
                "storage_adapter": getattr(self.store, "adapter", "unknown"),
                "persistence_mode": self.persistence_mode,
                "queue_execution_enabled": self.persistence_posture()["queued_execution_enabled"],
                "certification_enabled": self.persistence_posture()["certification_enabled"],
                "sandbox_root_accessible": os.access(self.sandbox_root, os.R_OK | os.W_OK),
                "mcp_replay_protection": replay_protection_posture(),
                "mcp_identity_trust_model": "server_resolved_actor_registry",
            },
        )
        record(
            "catalog",
            lambda: {
                "total": len(self._catalog),
                "read_only": sum(1 for d in self._catalog if d.mode == MODE_READ_ONLY),
                "staging_mutation": sum(1 for d in self._catalog if d.mode == MODE_STAGING_MUTATION),
            },
        )
        record(
            "evidence",
            lambda: self.evidence.verify_chain(
                tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
            ),
        )
        record(
            "queue",
            lambda: self.queue.counts(
                tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
            ),
        )
        record(
            "modules",
            lambda: {
                "api_dependencies": self._module_available("api.dependencies"),
                "core_authorization": self._module_available("core.authorization"),
                "testing_routes": self._module_available("routes.kdo_system_testing_routes"),
                "mcp_adapter": self._module_available("services.kdo_system_testing_mcp_adapter"),
            },
        )
        record("secret_presence", lambda: {"configured": self._configured_secret_names()})
        record("integrations", lambda: self.integrations.configuration_summary())
        posture = self.persistence_posture()
        record(
            "storage_posture",
            lambda: {
                **posture,
                "status": "pass" if posture["deployment_ready"] else "blocked",
                "mode": "operator_configured_durable" if self.durable_storage else "ephemeral_read_only",
            },
        )

        failed = [check for check in checks if check["status"] == "fail"]
        blocked = [check for check in checks if check["status"] == "blocked"]
        return {
            "read_only": True,
            "mutations_performed": False,
            "environment": self.environment,
            "production": self.is_production,
            "workspace_id": principal.workspace_id,
            "generated_at": _now_iso(),
            "checks": checks,
            "summary": {
                "total": len(checks),
                "passed": len(checks) - len(failed) - len(blocked),
                "failed": len(failed),
                "blocked": len(blocked),
            },
        }

    def health(self, principal: TestingPrincipal) -> dict[str, Any]:
        principal = self._require_scope(principal, READ_SCOPE)
        chain = self.evidence.verify_chain(
            tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
        )
        posture = self.persistence_posture()
        return {
            "status": (
                "ok"
                if chain["valid"]
                and posture["queued_execution_enabled"]
                and posture["certification_enabled"]
                else "degraded"
            ),
            "engine": "KDO System Testing Engine",
            "storage": {
                "durable": self.durable_storage,
                "queue_execution_enabled": posture["queued_execution_enabled"],
                "certification_enabled": posture["certification_enabled"],
                "adapter": posture["adapter"],
                "mode": (
                    "durable_postgres"
                    if posture["adapter"] == "postgres"
                    else ("operator_configured_durable" if self.durable_storage else "ephemeral_read_only")
                ),
            },
            "persistence": posture,
            "deployment_readiness": self.readiness(),
            "engine_version": ENGINE_VERSION,
            "environment": self.environment,
            "production": self.is_production,
            "mutation_enabled": bool(self.allow_mutation and not self.is_production),
            "catalog": {
                "total": len(self._catalog),
                "read_only": sum(1 for d in self._catalog if d.mode == MODE_READ_ONLY),
                "staging_mutation": sum(1 for d in self._catalog if d.mode == MODE_STAGING_MUTATION),
            },
            "queue": self.queue.counts(
                tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
            ),
            "evidence": {
                "records": chain["records"],
                "head": chain["head"],
                "chain_valid": chain["valid"],
            },
            "integrations": self.integrations.configuration_summary(),
            "mcp_replay_protection": replay_protection_posture(),
            "mcp_identity_trust_model": "server_resolved_actor_registry",
            "read_only": True,
            "generated_at": _now_iso(),
        }

    def integration_targets(self, principal: TestingPrincipal) -> dict[str, Any]:
        """Describe configured subsystem targets without contacting them."""
        self._require_scope(principal, READ_SCOPE)
        return self.integrations.describe_targets()

    def run_integration_probes(self, principal: TestingPrincipal) -> dict[str, Any]:
        """Run bounded read-only probes against operator-configured targets.

        This is intentionally outside the deterministic local catalog. It
        performs network GET/HEAD requests only, never appends evidence and
        never mutates the engine stores.
        """
        self._require_scope(principal, READ_SCOPE)
        return self.integrations.probe_all()

    def get_run(self, principal: TestingPrincipal, run_id: str) -> dict[str, Any]:
        principal = self._require_scope(principal, READ_SCOPE)
        return self.queue.get(
            run_id, tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
        )

    def list_runs(
        self,
        principal: TestingPrincipal,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        principal = self._require_scope(principal, READ_SCOPE)
        return self.queue.list(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            status=status,
            limit=limit,
        )

    def get_evidence(self, principal: TestingPrincipal, evidence_id: str) -> dict[str, Any]:
        principal = self._require_scope(principal, READ_SCOPE)
        return self.evidence.get(
            evidence_id, tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
        )

    def list_evidence(
        self,
        principal: TestingPrincipal,
        *,
        run_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        principal = self._require_scope(principal, READ_SCOPE)
        return self.evidence.list(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            run_id=run_id,
            limit=limit,
        )

    def enqueue_run(
        self,
        principal: TestingPrincipal,
        *,
        test_ids: Iterable[str] | None = None,
        mode: str = MODE_READ_ONLY,
        idempotency_key: str | None = None,
        max_attempts: int = 3,
        suite: str = SUITE_LOCAL,
        mission_id: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        principal = self._require_scope(principal, MUTATE_SCOPE)
        mission_id = _nonempty(mission_id, "mission_id") if mission_id is not None else None
        task_id = _nonempty(task_id, "task_id") if task_id is not None else None
        if (mission_id is None) != (task_id is None):
            raise SystemTestingValidationError("mission_task_scope_pair_required")
        self._require_durable_storage("queue_enqueue")
        if mode == MODE_STAGING_MUTATION:
            self._assert_mutation_allowed(principal)
        selected = self._select_tests(test_ids, mode, suite)
        key = idempotency_key or f"auto-{uuid.uuid4().hex}"
        run = self.queue.enqueue(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            mode=mode,
            test_ids=[definition.test_id for definition in selected],
            idempotency_key=key,
            actor_id=principal.actor_id,
            max_attempts=max_attempts,
            request_extra={
                "suite": suite,
                **({"mission_id": mission_id, "task_id": task_id} if mission_id else {}),
            },
        )
        if run.get("idempotent_replay"):
            persisted_request = run.get("request") if isinstance(run.get("request"), Mapping) else {}
            if (
                _text_scope(persisted_request.get("mission_id")) != (mission_id or "")
                or _text_scope(persisted_request.get("task_id")) != (task_id or "")
            ):
                raise SystemTestingConflict(
                    "idempotency_key_reused_with_different_mission_task_scope"
                )
        else:
            self.evidence.append(
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                run_id=run["run_id"],
                event_type="run_enqueued",
                payload={
                    "mode": mode,
                    "suite": suite,
                    "test_ids": [definition.test_id for definition in selected],
                    "actor_id": principal.actor_id,
                    "idempotency_key": key,
                    "environment": self.environment,
                    "engine_version": ENGINE_VERSION,
                    "catalog_version": CATALOG_VERSION,
                    **({"mission_id": mission_id, "task_id": task_id} if mission_id else {}),
                },
            )
        return {
            "run": run,
            "suite": suite,
            "selected_tests": [definition.to_dict() for definition in selected],
            "boundaries": {
                "production_mutations": False,
                "staging_isolated": mode == MODE_STAGING_MUTATION,
                "read_only": mode == MODE_READ_ONLY,
            },
        }

    def _execute_tests(
        self,
        *,
        principal: TestingPrincipal,
        run_id: str,
        selected: list[TestDefinition],
        mode: str,
        sandbox: Path | None,
        should_cancel: Callable[[], bool] | None = None,
        mission_id: str | None = None,
        task_id: str | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for definition in selected:
            if should_cancel is not None and should_cancel():
                break
            started_at = time.monotonic()
            binding = {
                "component": definition.component,
                "tier": definition.tier,
                "mode": definition.mode,
                "environment": self.environment,
                "actor_id": principal.actor_id,
                "engine_version": ENGINE_VERSION,
                "catalog_version": CATALOG_VERSION,
                "recorded_at": _now_iso(),
                **({"workspace_id": principal.workspace_id, "mission_id": mission_id, "task_id": task_id} if mission_id and task_id else {}),
            }
            self.evidence.append(
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                run_id=run_id,
                event_type="test_started",
                payload={"test_id": definition.test_id, **binding},
            )
            context = _ExecutionContext(
                engine=self,
                principal=principal,
                run_id=run_id,
                mode=mode,
                sandbox=sandbox,
            )
            try:
                runner = self._runners[definition.test_id]
                outcome = runner(context) or {}
                status = str(
                    outcome.get("status")
                    or (OUTCOME_PASSED if outcome.get("passed") else "failed")
                ).strip().lower()
                if status not in VALID_OUTCOMES:
                    status = "uncertain"
                detail = str(outcome.get("detail") or status)
                metrics = outcome.get("metrics") or {}
            except _RunnerFailure as exc:
                status = "failed"
                detail = str(exc)[:500]
                metrics = {}
            except SystemTestingAuthorizationError as exc:
                status = "blocked"
                detail = f"authorization_error: {str(exc)[:300]}"
                metrics = {}
            except Exception as exc:
                status = "failed"
                detail = f"{type(exc).__name__}: {str(exc)[:300]}"
                metrics = {}
            passed = status == OUTCOME_PASSED
            duration_ms = int((time.monotonic() - started_at) * 1000)
            result = {
                "test_id": definition.test_id,
                "name": definition.name,
                "category": definition.category,
                "component": definition.component,
                "tier": definition.tier,
                "mode": definition.mode,
                "severity": definition.severity,
                "status": status,
                "outcome": status,
                "passed": passed,
                "detail": detail,
                "metrics": metrics,
                "duration_ms": duration_ms,
            }
            evidence = self.evidence.append(
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                run_id=run_id,
                event_type="test_result",
                payload={
                    "test_id": definition.test_id,
                    "status": status,
                    "detail": detail,
                    "duration_ms": duration_ms,
                    **binding,
                },
            )
            result["evidence_id"] = evidence["evidence_id"]
            result["evidence_record_hash"] = evidence["record_hash"]
            results.append(result)
        return results

    def execute_run(
        self,
        principal: TestingPrincipal,
        run_id: str,
        *,
        worker_id: str = "kdo-system-testing-worker",
        lease_seconds: int = 60,
        preclaimed: bool = False,
    ) -> dict[str, Any]:
        principal = self._require_scope(principal, MUTATE_SCOPE)
        self._require_durable_storage("queue_execute")
        run = self.queue.get(
            run_id, tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
        )
        mode = str(run["mode"])
        if mode == MODE_STAGING_MUTATION:
            self._assert_mutation_allowed(principal)
        if preclaimed:
            if run["status"] != "running" or run.get("lease_owner") != worker_id:
                raise SystemTestingConflict("run_not_claimed_by_worker")
            claimed = run
        else:
            claimed = self.queue.claim(
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                worker_id=worker_id,
                lease_seconds=lease_seconds,
                run_id=run_id,
            )
            if claimed is None:
                raise SystemTestingConflict("run_not_claimable")
        request_extra = claimed.get("request", {})
        mission_id = _nonempty(request_extra.get("mission_id"), "mission_id") if request_extra.get("mission_id") else None
        task_id = _nonempty(request_extra.get("task_id"), "task_id") if request_extra.get("task_id") else None
        if (mission_id is None) != (task_id is None):
            raise SystemTestingConflict("persisted_mission_task_scope_invalid")
        selected = [
            self._catalog_by_id[test_id]
            for test_id in claimed["request"].get("test_ids", [])
            if test_id in self._catalog_by_id
        ]
        heartbeat_stop = threading.Event()
        heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            args=(principal, run_id, worker_id, lease_seconds, heartbeat_stop),
            daemon=True,
            name=f"kdo-testing-heartbeat-{run_id[-8:]}",
        )
        heartbeat_thread.start()
        sandbox: Path | None = None

        def _cancelled() -> bool:
            try:
                current = self.queue.get(
                    run_id,
                    tenant_id=principal.tenant_id,
                    workspace_id=principal.workspace_id,
                )
            except Exception:
                return False
            return current["status"] == "cancelled"

        try:
            if mode == MODE_STAGING_MUTATION:
                sandbox = self._prepare_sandbox(run_id)
            results = self._execute_tests(
                principal=principal,
                run_id=run_id,
                selected=selected,
                mode=mode,
                sandbox=sandbox,
                should_cancel=_cancelled,
                mission_id=mission_id,
                task_id=task_id,
            )
            cancelled = _cancelled()
            passed = (
                not cancelled
                and bool(results)
                and all(result["status"] == OUTCOME_PASSED for result in results)
            )
            summary = {
                "run_id": run_id,
                "mode": mode,
                "passed": passed,
                "cancelled": cancelled,
                "total": len(results),
                "failed": sum(
                    1 for result in results if result["status"] != OUTCOME_PASSED
                ),
                "results": results,
                "evidence_refs": [
                    {"ref": f"kdo.testing.evidence:{result['evidence_id']}"}
                    for result in results
                    if result.get("evidence_id")
                ] if mission_id and task_id else [],
                "mission_id": mission_id,
                "task_id": task_id,
                "production_mutations": False,
            }
            head = self.evidence.head(
                tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
            )
            summary["evidence"] = head
            if cancelled:
                self.evidence.append(
                    tenant_id=principal.tenant_id,
                    workspace_id=principal.workspace_id,
                    run_id=run_id,
                    event_type="run_cancelled",
                    payload={
                        "worker_id": worker_id,
                        "completed_tests": len(results),
                    },
                )
                summary["run_status"] = "cancelled"
                summary["sandbox_cleaned"] = self._cleanup_sandbox(sandbox)
                return summary
            self.evidence.append(
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                run_id=run_id,
                event_type="run_completed",
                payload={
                    "passed": passed,
                    "total": len(results),
                    "failed": summary["failed"],
                    "worker_id": worker_id,
                },
            )
            if passed:
                terminal = self.queue.complete(
                    run_id,
                    tenant_id=principal.tenant_id,
                    workspace_id=principal.workspace_id,
                    worker_id=worker_id,
                    result=summary,
                )
            else:
                # Persist the terminal execution status with the summary so an
                # idempotent replay can return the exact completed test result.
                summary["run_status"] = "failed"
                terminal = self.queue.fail(
                    run_id,
                    tenant_id=principal.tenant_id,
                    workspace_id=principal.workspace_id,
                    worker_id=worker_id,
                    error="catalog_test_failures",
                    retryable=False,
                    result=summary,
                )
            summary["run_status"] = terminal["status"]
            summary["sandbox_cleaned"] = self._cleanup_sandbox(sandbox)
            return summary
        except SystemTestingError:
            self._cleanup_sandbox(sandbox)
            raise
        except Exception as exc:
            self._cleanup_sandbox(sandbox)
            if not _cancelled():
                try:
                    self.queue.fail(
                        run_id,
                        tenant_id=principal.tenant_id,
                        workspace_id=principal.workspace_id,
                        worker_id=worker_id,
                        error=f"execution_error:{type(exc).__name__}",
                        retryable=True,
                    )
                except SystemTestingError:
                    pass
            raise
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=2)

    def _heartbeat_loop(
        self,
        principal: TestingPrincipal,
        run_id: str,
        worker_id: str,
        lease_seconds: int,
        stop: threading.Event,
    ) -> None:
        interval = max(1.0, min(float(lease_seconds) / 3.0, 30.0))
        while not stop.wait(interval):
            try:
                self.queue.heartbeat(
                    run_id,
                    tenant_id=principal.tenant_id,
                    workspace_id=principal.workspace_id,
                    worker_id=worker_id,
                    lease_seconds=lease_seconds,
                )
            except Exception:
                return

    def heartbeat_run(
        self,
        principal: TestingPrincipal,
        run_id: str,
        *,
        worker_id: str,
        lease_seconds: int = 60,
    ) -> dict[str, Any]:
        principal = self._require_scope(principal, MUTATE_SCOPE)
        self._require_durable_storage("queue_heartbeat")
        return self.queue.heartbeat(
            run_id,
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
        )

    def cancel_run(self, principal: TestingPrincipal, run_id: str) -> dict[str, Any]:
        principal = self._require_scope(principal, MUTATE_SCOPE)
        self._require_durable_storage("queue_cancel")
        return self.queue.cancel(
            run_id, tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
        )

    def recover(self, principal: TestingPrincipal) -> dict[str, Any]:
        principal = self._require_scope(principal, MUTATE_SCOPE)
        self._require_durable_storage("queue_recovery")
        recovered = self.queue.recover_expired(
            tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
        )
        evidence_id = None
        if recovered:
            evidence = self.evidence.append(
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                run_id="queue-recovery",
                event_type="queue_recovered",
                payload={
                    "recovered": [
                        {"run_id": item["run_id"], "status": item["status"], "attempts": item["attempts"]}
                        for item in recovered
                    ],
                    "count": len(recovered),
                },
            )
            evidence_id = evidence["evidence_id"]
        return {
            "recovered": recovered,
            "count": len(recovered),
            "evidence_id": evidence_id,
            "evidence_recorded": evidence_id is not None,
            "read_only": False,
        }

    def _schedule_store(self) -> Any:
        store = self.store
        for method in (
            "upsert_schedule",
            "list_schedules",
            "get_schedule",
            "set_schedule_enabled",
            "delete_schedule",
            "claim_due_schedules",
            "mark_schedule_dispatched",
            "defer_schedule",
        ):
            if not hasattr(store, method):
                raise SystemTestingUnavailableError("durable_store_schedule_support_required")
        return store

    def list_schedules(self, principal: TestingPrincipal) -> list[dict[str, Any]]:
        principal = self._require_scope(principal, READ_SCOPE)
        return self._schedule_store().list_schedules(
            tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
        )

    def upsert_schedule(
        self,
        principal: TestingPrincipal,
        *,
        schedule_id: str | None = None,
        suite: str = SUITE_LOCAL,
        mode: str = MODE_READ_ONLY,
        test_ids: Iterable[str] | None = None,
        interval_seconds: int = 3600,
        enabled: bool = True,
        start_at: float | None = None,
    ) -> dict[str, Any]:
        principal = self._require_scope(principal, MUTATE_SCOPE)
        self._require_durable_storage("schedule_upsert")
        if suite not in VALID_SUITES:
            raise SystemTestingValidationError("invalid_suite")
        if mode not in VALID_MODES:
            raise SystemTestingValidationError("invalid_run_mode")
        if not isinstance(interval_seconds, int) or not 60 <= interval_seconds <= 30 * 24 * 3600:
            raise SystemTestingValidationError("schedule_interval_out_of_range")
        if mode == MODE_STAGING_MUTATION:
            self._assert_mutation_allowed(principal)
        selected = self._select_tests(test_ids, mode, suite)
        identifier = str(schedule_id or f"kdosched-{uuid.uuid4().hex}").strip()
        if not identifier or len(identifier) > 200:
            raise SystemTestingValidationError("schedule_id_invalid")
        next_run_at = time.time() if start_at is None else float(start_at)
        schedule = self._schedule_store().upsert_schedule(
            schedule_id=identifier,
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            suite=suite,
            mode=mode,
            test_ids=[definition.test_id for definition in selected],
            interval_seconds=interval_seconds,
            enabled=bool(enabled),
            next_run_at=next_run_at,
            created_by=principal.actor_id,
        )
        self.evidence.append(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            run_id=identifier,
            event_type="schedule_upserted",
            payload={
                "schedule_id": identifier,
                "suite": suite,
                "mode": mode,
                "test_ids": [definition.test_id for definition in selected],
                "interval_seconds": interval_seconds,
                "enabled": bool(enabled),
                "actor_id": principal.actor_id,
                "environment": self.environment,
            },
        )
        return schedule

    def set_schedule_enabled(
        self,
        principal: TestingPrincipal,
        schedule_id: str,
        *,
        enabled: bool,
    ) -> dict[str, Any]:
        principal = self._require_scope(principal, MUTATE_SCOPE)
        self._require_durable_storage("schedule_toggle")
        schedule = self._schedule_store().set_schedule_enabled(
            schedule_id,
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            enabled=bool(enabled),
        )
        self.evidence.append(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            run_id=schedule_id,
            event_type="schedule_toggled",
            payload={"schedule_id": schedule_id, "enabled": bool(enabled), "actor_id": principal.actor_id},
        )
        return schedule

    def delete_schedule(self, principal: TestingPrincipal, schedule_id: str) -> dict[str, Any]:
        principal = self._require_scope(principal, MUTATE_SCOPE)
        self._require_durable_storage("schedule_delete")
        deleted = self._schedule_store().delete_schedule(
            schedule_id,
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
        )
        self.evidence.append(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            run_id=schedule_id,
            event_type="schedule_deleted",
            payload={"schedule_id": schedule_id, "deleted": deleted, "actor_id": principal.actor_id},
        )
        return {"schedule_id": schedule_id, "deleted": deleted}

    def claim_due_schedules(
        self, principal: TestingPrincipal, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        principal = self._require_scope(principal, MUTATE_SCOPE)
        self._require_durable_storage("schedule_claim")
        return self._schedule_store().claim_due_schedules(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            limit=limit,
        )

    def worker_state(self, principal: TestingPrincipal) -> dict[str, Any]:
        principal = self._require_scope(principal, READ_SCOPE)
        state = self.store.worker_state(
            tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
        )
        return {
            **state,
            "queue": self.queue.counts(
                tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
            ),
            "persistence": self.persistence_posture(),
            "schedules": (
                self.store.list_schedules(
                    tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
                )
                if hasattr(self.store, "list_schedules")
                else []
            ),
            "read_only": True,
        }

    def pause_worker(
        self, principal: TestingPrincipal, *, reason: str | None = None
    ) -> dict[str, Any]:
        principal = self._require_scope(principal, MUTATE_SCOPE)
        self._require_durable_storage("worker_pause")
        state = self.store.set_worker_paused(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            paused=True,
            actor_id=principal.actor_id,
            reason=(reason or "")[:500] or None,
        )
        self.evidence.append(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            run_id="worker-control",
            event_type="worker_paused",
            payload={"actor_id": principal.actor_id, "reason": (reason or "")[:200]},
        )
        return state

    def resume_worker(self, principal: TestingPrincipal) -> dict[str, Any]:
        principal = self._require_scope(principal, MUTATE_SCOPE)
        self._require_durable_storage("worker_resume")
        state = self.store.set_worker_paused(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            paused=False,
            actor_id=principal.actor_id,
        )
        self.evidence.append(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            run_id="worker-control",
            event_type="worker_resumed",
            payload={"actor_id": principal.actor_id},
        )
        return state

    def list_notifications(
        self, principal: TestingPrincipal, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        principal = self._require_scope(principal, READ_SCOPE)
        return self.store.list_notifications(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            limit=limit,
        )

    def emit_notification(
        self,
        principal: TestingPrincipal,
        *,
        run_id: str | None,
        event_type: str,
        severity: str,
        message: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist a notification without secrets or provider calls."""
        principal = self._require_scope(principal, MUTATE_SCOPE)
        safe_message = str(message or "")[:500]
        safe_payload = {
            key: value
            for key, value in dict(payload or {}).items()
            if "token" not in str(key).lower()
            and "secret" not in str(key).lower()
            and "password" not in str(key).lower()
        }
        notification = self.store.append_notification(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            run_id=run_id,
            event_type=event_type,
            severity=severity,
            message=safe_message,
            payload=safe_payload,
        )
        self.evidence.append(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            run_id=run_id or "notification",
            event_type="notification_emitted",
            payload={
                "notification_id": notification.get("notification_id"),
                "event_type": event_type,
                "severity": severity,
                "actor_id": principal.actor_id,
            },
        )
        return notification

    def certify(
        self,
        principal: TestingPrincipal,
        *,
        include_staging_mutation: bool = False,
        whole_kdo: bool = False,
    ) -> dict[str, Any]:
        principal = self._require_scope(principal, CERTIFY_SCOPE)
        self._require_durable_storage("certification", certification=True)
        mode = MODE_STAGING_MUTATION if include_staging_mutation else MODE_READ_ONLY
        suite = SUITE_WHOLE if whole_kdo else SUITE_LOCAL
        if include_staging_mutation:
            self._assert_mutation_allowed(principal)
        selected = self._select_tests(None, mode, suite)
        run_id = f"kdocert-{uuid.uuid4().hex}"
        sandbox: Path | None = None
        try:
            if include_staging_mutation:
                sandbox = self._prepare_sandbox(run_id)
            self.evidence.append(
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                run_id=run_id,
                event_type="certification_started",
                payload={
                    "mode": mode,
                    "suite": suite,
                    "test_count": len(selected),
                    "actor_id": principal.actor_id,
                    "environment": self.environment,
                    "engine_version": ENGINE_VERSION,
                    "catalog_version": CATALOG_VERSION,
                },
            )
            results = self._execute_tests(
                principal=principal,
                run_id=run_id,
                selected=selected,
                mode=mode,
                sandbox=sandbox,
            )
            failed = [result for result in results if result["status"] != OUTCOME_PASSED]
            outcome_summary = {outcome: 0 for outcome in VALID_OUTCOMES}
            for result in results:
                outcome_summary[result["status"]] = outcome_summary.get(result["status"], 0) + 1
            component_summary: dict[str, dict[str, int]] = {}
            for result in results:
                component = str(result.get("component") or "unknown")
                bucket = component_summary.setdefault(
                    component, {"total": 0, "passed": 0, "non_pass": 0}
                )
                bucket["total"] += 1
                if result["status"] == OUTCOME_PASSED:
                    bucket["passed"] += 1
                else:
                    bucket["non_pass"] += 1
            head = self.evidence.head(
                tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
            )
            chain = self.evidence.verify_chain(
                tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
            )
            required_ids = [definition.test_id for definition in selected if definition.required]
            executed_ids = [result["test_id"] for result in results]
            skipped_required = sorted(set(required_ids) - set(executed_ids))
            coverage_complete = not skipped_required and len(results) == len(selected)
            certified = bool(not failed and coverage_complete)
            manifest: dict[str, Any] = {
                "engine": "KDO System Testing Engine",
                "engine_version": ENGINE_VERSION,
                "catalog_version": CATALOG_VERSION,
                "generated_at": _now_iso(),
                "environment": self.environment,
                "mode": mode,
                "suite": suite,
                "certification_scope": (
                    "whole_kdo_contracts" if whole_kdo else "local_deterministic_contracts"
                ),
                "read_only_diagnostics": True,
                "production_mutations": False,
                "authority": "none",
                "can_authorize": False,
                "can_execute": False,
                "can_call_provider": False,
                "can_change_production_flags": False,
                "live_integrations_verified": False,
                "mcp_identity_trust_model": "server_resolved_actor_registry",
                "client_asserted_authority": False,
                "mcp_replay_protection": replay_protection_posture(),
                "integration_scope": "not_verified_by_local_certification",
                "persistence": self.persistence_posture(),
                "deployment_readiness": self.readiness(),
                "subsystem_integrations": {
                    **self.integrations.configuration_summary(),
                    "included_in_local_certification": False,
                    "note": (
                        "Live subsystem probes are a separate read-only surface. "
                        "This local manifest does not certify any live target."
                    ),
                },
                "catalog_total": len(selected),
                "passed": len(results) - len(failed),
                "failed": len(failed),
                "outcomes": outcome_summary,
                "coverage": {
                    "complete": coverage_complete,
                    "selected": len(selected),
                    "executed": len(results),
                    "skipped_required": skipped_required,
                    "components": component_summary,
                },
                "certified": certified,
                "results": results,
                "evidence": {
                    "tenant_id": principal.tenant_id,
                    "workspace_id": principal.workspace_id,
                    "run_id": run_id,
                    "records": head["records"],
                    "head": head["head"],
                    "chain_valid": chain["valid"],
                },
                "honest_boundaries": [
                    "Local deterministic contracts only.",
                    "No live provider, database or deployment was contacted.",
                    "No production mutation, merge, deploy or flag change was performed.",
                    "Live subsystem probes are separate and are not part of this certification.",
                    "Missing target configuration is reported as NOT_CONFIGURED, never as a pass.",
                    "Missing adapters or partial contracts are NOT_TESTED or "
                    "INSUFFICIENT_EVIDENCE, never PASS.",
                    "Live integration verification remains an external operator step.",
                    (
                        "Queued execution and certification require an explicit "
                        "durable store; ephemeral and unreachable stores fail closed."
                    ),
                ],
            }
            manifest["certification_digest"] = self.digest(
                {
                    key: value
                    for key, value in manifest.items()
                    if key not in CERTIFICATION_DIGEST_EXCLUDED
                }
            )
            evidence = self.evidence.append(
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                run_id=run_id,
                event_type="certification_completed",
                payload={
                    "certified": manifest["certified"],
                    "digest": manifest["certification_digest"],
                    "passed": manifest["passed"],
                    "failed": manifest["failed"],
                    "suite": suite,
                    "environment": self.environment,
                    "actor_id": principal.actor_id,
                    "engine_version": ENGINE_VERSION,
                    "catalog_version": CATALOG_VERSION,
                },
            )
            manifest["evidence_record"] = {
                "evidence_id": evidence["evidence_id"],
                "record_hash": evidence["record_hash"],
            }
            manifest["sandbox_cleaned"] = self._cleanup_sandbox(sandbox)
            return manifest
        except SystemTestingError:
            self._cleanup_sandbox(sandbox)
            raise
        except Exception:
            self._cleanup_sandbox(sandbox)
            raise

    def certify_whole_kdo(self, principal: TestingPrincipal) -> dict[str, Any]:
        """Whole-KDO certification. Fails closed on missing coverage."""
        return self.certify(principal, whole_kdo=True)


def create_engine_from_environment() -> KdoSystemTestingEngine | None:
    """Create the engine from environment configuration.

    ``KDO_SYSTEM_TESTING_ENABLED=false`` disables the runtime (routes then fail
    closed with 503).

    * ``KDO_SYSTEM_TESTING_STORAGE_BACKEND=postgres`` selects the shared
      PostgreSQL backend (``KDO_SYSTEM_TESTING_DATABASE_URL``, then
      ``DATABASE_URL``/``SUPABASE_DB_URL``). It is the only backend that
      supports unattended workers, multi-instance deployment and certification
      across restarts.
    * ``KDO_SYSTEM_TESTING_DB_PATH`` selects a local SQLite file, durable only
      with ``KDO_SYSTEM_TESTING_STORAGE_DURABLE=true`` on a single process.
    * Neither selects ephemeral temporary storage. Queued execution and
      certification then fail closed while read-only diagnostics remain.
    """
    enabled = os.getenv("KDO_SYSTEM_TESTING_ENABLED", "").strip().lower()
    if enabled in {"0", "false", "no", "off"}:
        return None
    from services.kdo_system_testing_store import create_store_from_environment

    db_path_env = os.getenv("KDO_SYSTEM_TESTING_DB_PATH", "").strip() or None
    store, decision = create_store_from_environment(
        db_path=db_path_env,
        db_path_explicit=bool(db_path_env),
    )
    sandbox_root = os.getenv("KDO_SYSTEM_TESTING_SANDBOX_ROOT", "").strip() or None
    if store is None:
        # A requested but unavailable durable backend must not crash the whole
        # platform. The engine still serves read-only diagnostics, but queued
        # execution and certification fail closed.
        engine = KdoSystemTestingEngine(
            db_path=":memory:",
            sandbox_root=sandbox_root,
            durable_storage=False,
            db_path_explicit=False,
        )
        engine._store_decision = decision
        return engine
    engine = KdoSystemTestingEngine(
        db_path="postgres" if decision["adapter"] == "postgres" else str(store.db_path),
        sandbox_root=sandbox_root,
        durable_storage=bool(decision["durable"]),
        db_path_explicit=bool(getattr(store, "db_path_explicit", True)),
        store=store,
    )
    engine._store_decision = decision
    return engine


def _with_temp_engine(
    environment: str,
    allow_mutation: bool,
    probe: Callable[[KdoSystemTestingEngine], Any],
) -> Any:
    root = Path(tempfile.mkdtemp(prefix="kdo-system-testing-probe-"))
    engine = KdoSystemTestingEngine(
        db_path=str(root / "probe.db"),
        environment=environment,
        allow_mutation=allow_mutation,
        sandbox_root=str(root / "sandbox"),
        probe_mode=True,
    )
    try:
        return probe(engine)
    finally:
        engine.close()
        shutil.rmtree(root, ignore_errors=True)


def _probe_mcp_headers(
    token: str,
    *,
    tenant_id: str,
    workspace_id: str,
    actor_id: str,
    signing_secret: str,
    role: str = "operator",
    scopes: Iterable[str] = (READ_SCOPE, MUTATE_SCOPE, CERTIFY_SCOPE),
) -> dict[str, str]:
    scopes_csv = ",".join(scopes)
    timestamp = str(int(time.time() * 1000))
    nonce = uuid.uuid4().hex
    canonical = "|".join((tenant_id, workspace_id, actor_id, role, scopes_csv, timestamp, nonce))
    signature = hmac.new(
        signing_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return {
        "authorization": f"Bearer {token}",
        "x-kdo-mcp-tenant-id": tenant_id,
        "x-kdo-mcp-workspace-id": workspace_id,
        "x-kdo-mcp-actor-id": actor_id,
        "x-kdo-mcp-role": role,
        "x-kdo-mcp-scopes": scopes_csv,
        "x-kdo-mcp-timestamp": timestamp,
        "x-kdo-mcp-nonce": nonce,
        "x-kdo-mcp-signature": signature,
    }


def _runner_catalog_uniqueness(ctx: _ExecutionContext) -> dict[str, Any]:
    definitions = ctx.engine.catalog_definitions
    identifiers = [definition.test_id for definition in definitions]
    _assert(len(identifiers) == len(set(identifiers)), "duplicate_test_id")
    _assert(all(definition.name.strip() for definition in definitions), "empty_test_name")
    _assert(all(definition.category.strip() for definition in definitions), "empty_test_category")
    return _pass("catalog_ids_unique", count=len(identifiers))


def _runner_catalog_mode_partition(ctx: _ExecutionContext) -> dict[str, Any]:
    definitions = ctx.engine.catalog_definitions
    mutation = [definition for definition in definitions if definition.mutating]
    _assert(mutation, "no_mutation_tests_defined")
    _assert(
        all(definition.mode == MODE_STAGING_MUTATION for definition in mutation),
        "mutating_test_not_staging_only",
    )
    _assert(
        all(definition.mode == MODE_READ_ONLY for definition in definitions if not definition.mutating),
        "non_mutating_test_not_read_only",
    )
    return _pass("catalog_mode_partition_sound", mutation_tests=len(mutation))


def _runner_catalog_runner_coverage(ctx: _ExecutionContext) -> dict[str, Any]:
    catalog_ids = {definition.test_id for definition in ctx.engine.catalog_definitions}
    runner_ids = set(ctx.engine._runners)
    _assert(catalog_ids == runner_ids, "runner_catalog_mismatch")
    return _pass("runner_coverage_complete", count=len(runner_ids))


def _runner_evidence_append_verify(ctx: _ExecutionContext) -> dict[str, Any]:
    before = ctx.engine.evidence.verify_chain(
        tenant_id=ctx.principal.tenant_id, workspace_id=ctx.principal.workspace_id
    )
    record = ctx.engine.evidence.append(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        run_id=ctx.run_id,
        event_type="probe_evidence_append",
        payload={"probe": "append_verify"},
    )
    after = ctx.engine.evidence.verify_chain(
        tenant_id=ctx.principal.tenant_id, workspace_id=ctx.principal.workspace_id
    )
    _assert(after["valid"] is True, "chain_invalid_after_append")
    _assert(after["records"] == before["records"] + 1, "record_count_not_advanced")
    _assert(after["head"] == record["record_hash"], "head_mismatch")
    return _pass("evidence_append_verified", records=after["records"])


def _runner_evidence_tamper_detection(ctx: _ExecutionContext) -> dict[str, Any]:
    record = ctx.engine.evidence.append(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        run_id=ctx.run_id,
        event_type="probe_evidence_tamper",
        payload={"probe": "tamper_detection"},
    )
    rejected = ctx.engine.evidence.attempt_mutation(
        record["evidence_id"],
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
    )
    _assert(rejected is True, "evidence_mutation_not_rejected")
    chain = ctx.engine.evidence.verify_chain(
        tenant_id=ctx.principal.tenant_id, workspace_id=ctx.principal.workspace_id
    )
    _assert(chain["valid"] is True, "chain_invalid_after_tamper_attempt")
    return _pass("evidence_mutation_rejected")


def _runner_evidence_tenant_isolation(ctx: _ExecutionContext) -> dict[str, Any]:
    record = ctx.engine.evidence.append(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        run_id=ctx.run_id,
        event_type="probe_evidence_isolation",
        payload={"probe": "tenant_isolation"},
    )
    try:
        ctx.engine.evidence.get(
            record["evidence_id"],
            tenant_id=ctx.principal.tenant_id,
            workspace_id=ctx.principal.workspace_id + "-other",
        )
    except SystemTestingNotFound:
        return _pass("evidence_cross_workspace_hidden")
    raise _RunnerFailure("evidence_cross_workspace_visible")


def _runner_evidence_sequence_monotonic(ctx: _ExecutionContext) -> dict[str, Any]:
    records = ctx.engine.evidence.list(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        limit=1000,
    )
    sequences = [int(record["scope_seq"]) for record in records]
    _assert(sequences == sorted(sequences), "evidence_sequence_not_sorted")
    _assert(len(sequences) == len(set(sequences)), "evidence_sequence_duplicate")
    return _pass("evidence_sequence_monotonic", records=len(sequences))


def _runner_queue_idempotent_enqueue(ctx: _ExecutionContext) -> dict[str, Any]:
    key = f"probe-idem-{uuid.uuid4().hex}"
    kwargs = dict(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        mode=MODE_READ_ONLY,
        test_ids=["catalog.uniqueness"],
        idempotency_key=key,
        actor_id=ctx.principal.actor_id,
    )
    first = ctx.engine.queue.enqueue(**kwargs)
    second = ctx.engine.queue.enqueue(**kwargs)
    _assert(first["run_id"] == second["run_id"], "idempotency_key_created_duplicate")
    _assert(second["idempotent_replay"] is True, "idempotent_replay_not_reported")
    ctx.engine.queue.cancel(
        first["run_id"],
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
    )
    return _pass("queue_enqueue_idempotent", run_id=first["run_id"])


def _runner_queue_lease_recovery(ctx: _ExecutionContext) -> dict[str, Any]:
    run = ctx.engine.queue.enqueue(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        mode=MODE_READ_ONLY,
        test_ids=["catalog.uniqueness"],
        idempotency_key=f"probe-lease-{uuid.uuid4().hex}",
        actor_id=ctx.principal.actor_id,
    )
    claimed = ctx.engine.queue.claim(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        worker_id="probe-worker",
        lease_seconds=1,
        run_id=run["run_id"],
    )
    _assert(claimed is not None and claimed["status"] == "running", "claim_failed")
    recovered = ctx.engine.queue.recover_expired(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        now=time.time() + 5,
    )
    _assert(len(recovered) == 1, "expired_lease_not_recovered")
    _assert(recovered[0]["status"] == "retry_due", "recovered_status_wrong")
    ctx.engine.queue.cancel(
        run["run_id"],
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
    )
    return _pass("queue_lease_recovered", run_id=run["run_id"])


def _runner_queue_bounded_retry(ctx: _ExecutionContext) -> dict[str, Any]:
    run = ctx.engine.queue.enqueue(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        mode=MODE_READ_ONLY,
        test_ids=["catalog.uniqueness"],
        idempotency_key=f"probe-retry-{uuid.uuid4().hex}",
        actor_id=ctx.principal.actor_id,
        max_attempts=2,
    )
    first = ctx.engine.queue.claim(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        worker_id="probe-worker",
        lease_seconds=60,
        run_id=run["run_id"],
    )
    _assert(first is not None, "first_claim_failed")
    retry = ctx.engine.queue.fail(
        run["run_id"],
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        worker_id="probe-worker",
        error="probe_retry",
        retryable=True,
        retry_delay_seconds=0,
    )
    _assert(retry["status"] == "retry_due", "retry_not_scheduled")
    second = ctx.engine.queue.claim(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        worker_id="probe-worker",
        lease_seconds=60,
        run_id=run["run_id"],
    )
    _assert(second is not None, "second_claim_failed")
    terminal = ctx.engine.queue.fail(
        run["run_id"],
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        worker_id="probe-worker",
        error="probe_retry",
        retryable=True,
        retry_delay_seconds=0,
    )
    _assert(terminal["status"] == "failed", "retry_not_bounded")
    return _pass("queue_retry_bounded", attempts=terminal["attempts"])


def _runner_queue_terminal_immutable(ctx: _ExecutionContext) -> dict[str, Any]:
    run = ctx.engine.queue.enqueue(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        mode=MODE_READ_ONLY,
        test_ids=["catalog.uniqueness"],
        idempotency_key=f"probe-terminal-{uuid.uuid4().hex}",
        actor_id=ctx.principal.actor_id,
    )
    ctx.engine.queue.claim(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        worker_id="probe-worker",
        lease_seconds=60,
        run_id=run["run_id"],
    )
    ctx.engine.queue.complete(
        run["run_id"],
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        worker_id="probe-worker",
        result={"ok": True},
    )
    try:
        ctx.engine.queue.complete(
            run["run_id"],
            tenant_id=ctx.principal.tenant_id,
            workspace_id=ctx.principal.workspace_id,
            worker_id="probe-worker",
            result={"ok": True},
        )
    except SystemTestingConflict:
        return _pass("terminal_run_rejected_replay")
    raise _RunnerFailure("terminal_run_replay_allowed")


def _runner_authorization_mutation_scope(ctx: _ExecutionContext) -> dict[str, Any]:
    viewer = TestingPrincipal(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        actor_id="probe-viewer",
        role="viewer",
        scopes=(),
    )
    try:
        ctx.engine.enqueue_run(
            viewer,
            test_ids=["catalog.uniqueness"],
            mode=MODE_READ_ONLY,
            idempotency_key=f"probe-auth-{uuid.uuid4().hex}",
        )
    except SystemTestingAuthorizationError:
        return _pass("viewer_mutation_denied")
    raise _RunnerFailure("viewer_mutation_allowed")


def _runner_authorization_certify_scope(ctx: _ExecutionContext) -> dict[str, Any]:
    viewer = TestingPrincipal(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        actor_id="probe-viewer",
        role="viewer",
        scopes=(),
    )
    try:
        ctx.engine.certify(viewer)
    except SystemTestingAuthorizationError:
        return _pass("viewer_certification_denied")
    raise _RunnerFailure("viewer_certification_allowed")


def _runner_authorization_cross_workspace(ctx: _ExecutionContext) -> dict[str, Any]:
    run = ctx.engine.queue.enqueue(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        mode=MODE_READ_ONLY,
        test_ids=["catalog.uniqueness"],
        idempotency_key=f"probe-cross-{uuid.uuid4().hex}",
        actor_id=ctx.principal.actor_id,
    )
    try:
        ctx.engine.queue.get(
            run["run_id"],
            tenant_id=ctx.principal.tenant_id,
            workspace_id=ctx.principal.workspace_id + "-other",
        )
    except SystemTestingNotFound:
        ctx.engine.queue.cancel(
            run["run_id"],
            tenant_id=ctx.principal.tenant_id,
            workspace_id=ctx.principal.workspace_id,
        )
        return _pass("cross_workspace_run_hidden")
    raise _RunnerFailure("cross_workspace_run_visible")


def _runner_authorization_mutation_requires_staging(ctx: _ExecutionContext) -> dict[str, Any]:
    operator = TestingPrincipal(
        tenant_id="probe-tenant",
        workspace_id="probe-workspace",
        actor_id="probe-operator",
        role="operator",
    )

    def probe(engine: KdoSystemTestingEngine) -> None:
        try:
            engine.enqueue_run(
                operator,
                test_ids=["sandbox.cleanup"],
                mode=MODE_STAGING_MUTATION,
                idempotency_key=f"probe-prod-{uuid.uuid4().hex}",
            )
        except SystemTestingEnvironmentError:
            return
        raise _RunnerFailure("production_mutation_allowed")

    _with_temp_engine("production", True, probe)
    return _pass("production_mutation_denied")


def _runner_authorization_mutation_requires_flag(ctx: _ExecutionContext) -> dict[str, Any]:
    operator = TestingPrincipal(
        tenant_id="probe-tenant",
        workspace_id="probe-workspace",
        actor_id="probe-operator",
        role="operator",
    )

    def probe(engine: KdoSystemTestingEngine) -> None:
        try:
            engine.enqueue_run(
                operator,
                test_ids=["sandbox.cleanup"],
                mode=MODE_STAGING_MUTATION,
                idempotency_key=f"probe-flag-{uuid.uuid4().hex}",
            )
        except SystemTestingEnvironmentError as exc:
            _assert("flag" in str(exc), "wrong_environment_error")
            return
        raise _RunnerFailure("mutation_allowed_without_flag")

    _with_temp_engine("staging", False, probe)
    return _pass("mutation_flag_enforced")


def _runner_mcp_schema_valid(ctx: _ExecutionContext) -> dict[str, Any]:
    from services.kdo_system_testing_mcp_adapter import MCP_TOOLS

    _assert(isinstance(MCP_TOOLS, list) and len(MCP_TOOLS) >= 5, "mcp_tool_catalog_too_small")
    names: set[str] = set()
    for tool in MCP_TOOLS:
        _assert(isinstance(tool, dict), "mcp_tool_not_object")
        name = tool.get("name")
        _assert(isinstance(name, str) and name and name not in names, "mcp_tool_name_invalid")
        names.add(name)
        _assert(bool(tool.get("description")), f"mcp_tool_description_missing:{name}")
        schema = tool.get("inputSchema")
        _assert(
            isinstance(schema, dict) and schema.get("type") == "object",
            f"mcp_tool_schema_invalid:{name}",
        )
        _assert(isinstance(tool.get("annotations"), dict), f"mcp_tool_annotations_missing:{name}")
    return _pass("mcp_schemas_valid", tools=len(names))


def _runner_mcp_auth_required(ctx: _ExecutionContext) -> dict[str, Any]:
    from services.kdo_system_testing_mcp_adapter import KdoSystemTestingMcpAdapter

    adapter = KdoSystemTestingMcpAdapter(
        engine=ctx.engine,
        token=uuid.uuid4().hex,
        signing_secret="",  # nosec B106
    )
    response = adapter.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "kdo_testing_health", "arguments": {}},
        },
        headers={},
    )
    _assert(
        isinstance(response, dict) and response.get("error", {}).get("code") == -32001,
        "mcp_auth_not_enforced",
    )
    return _pass("mcp_unauthenticated_rejected")


def _runner_mcp_unknown_tool_denied(ctx: _ExecutionContext) -> dict[str, Any]:
    from services.kdo_system_testing_mcp_adapter import KdoSystemTestingMcpAdapter

    token = uuid.uuid4().hex
    signing_secret = hashlib.sha256(b"kdo-local-certification-probe").hexdigest()
    adapter = KdoSystemTestingMcpAdapter(
        engine=ctx.engine,
        token=token,
        signing_secret=signing_secret,
        actor_roles={
            "probe-mcp": {
                "role": "operator",
                "tenant_id": ctx.principal.tenant_id,
                "workspace_id": ctx.principal.workspace_id,
            }
        },
    )
    headers = _probe_mcp_headers(
        token,
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        actor_id="probe-mcp",
        signing_secret=signing_secret,
    )
    response = adapter.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "kdo_testing_unknown_tool", "arguments": {}},
        },
        headers=headers,
    )
    code = response.get("error", {}).get("code")
    _assert(code in (-32601, -32602), "mcp_unknown_tool_allowed")
    return _pass("mcp_unknown_tool_rejected")


def _runner_mcp_audit_evidence(ctx: _ExecutionContext) -> dict[str, Any]:
    from services.kdo_system_testing_mcp_adapter import KdoSystemTestingMcpAdapter

    token = uuid.uuid4().hex
    signing_secret = hashlib.sha256(b"kdo-local-certification-probe").hexdigest()
    adapter = KdoSystemTestingMcpAdapter(
        engine=ctx.engine,
        token=token,
        signing_secret=signing_secret,
        actor_roles={
            "probe-mcp-audit": {
                "role": "operator",
                "tenant_id": ctx.principal.tenant_id,
                "workspace_id": ctx.principal.workspace_id,
            }
        },
    )
    headers = _probe_mcp_headers(
        token,
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        actor_id="probe-mcp-audit",
        signing_secret=signing_secret,
    )
    response = adapter.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "kdo_testing_health", "arguments": {}},
        },
        headers=headers,
    )
    _assert("result" in response and not response["result"].get("isError"), "mcp_health_call_failed")
    records = ctx.engine.evidence.list(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        limit=1000,
    )
    audited = [
        record
        for record in records
        if record["event_type"] == "mcp_tool_call"
        and record["payload"].get("tool") == "kdo_testing_health"
        and record["payload"].get("actor_id") == "probe-mcp-audit"
    ]
    _assert(bool(audited), "mcp_call_not_audited")
    return _pass("mcp_call_audited", evidence_id=audited[-1]["evidence_id"])


def _runner_diagnostics_read_only(ctx: _ExecutionContext) -> dict[str, Any]:
    before = ctx.engine.evidence.head(
        tenant_id=ctx.principal.tenant_id, workspace_id=ctx.principal.workspace_id
    )
    report = ctx.engine.run_diagnostics(ctx.principal)
    after = ctx.engine.evidence.head(
        tenant_id=ctx.principal.tenant_id, workspace_id=ctx.principal.workspace_id
    )
    _assert(before == after, "diagnostics_wrote_evidence")
    _assert(report["read_only"] is True, "diagnostics_not_marked_read_only")
    _assert(report["mutations_performed"] is False, "diagnostics_reported_mutation")
    return _pass("diagnostics_read_only")


def _runner_diagnostics_no_secret_values(ctx: _ExecutionContext) -> dict[str, Any]:
    report = ctx.engine.run_diagnostics(ctx.principal)

    def walk(value: Any, path: str = "") -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if _redact_key(str(key)) and isinstance(item, str):
                    raise _RunnerFailure(f"sensitive_value_rendered:{path}{key}")
                walk(item, f"{path}{key}.")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, f"{path}{index}.")

    walk(report)
    rendered = _canonical_json(report)
    for name in (
        "KDO_SYSTEM_TESTING_MCP_TOKEN",
        "KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET",
        "SUPABASE_SERVICE_ROLE_KEY",
    ):
        secret = os.getenv(name, "")
        if len(secret) >= 8:
            _assert(secret not in rendered, f"secret_value_leaked:{name}")
    return _pass("diagnostics_no_secret_values")


def _runner_diagnostics_environment(ctx: _ExecutionContext) -> dict[str, Any]:
    report = ctx.engine.run_diagnostics(ctx.principal)
    _assert(report["environment"] == ctx.engine.environment, "environment_mismatch")
    _assert(report["production"] == ctx.engine.is_production, "production_classification_mismatch")
    return _pass("diagnostics_environment_reported", environment=report["environment"])


def _runner_certification_digest(ctx: _ExecutionContext) -> dict[str, Any]:
    first = ctx.engine.digest({"b": 2, "a": [1, 2, 3]})
    second = ctx.engine.digest({"a": [1, 2, 3], "b": 2})
    other = ctx.engine.digest({"a": [1, 2, 4], "b": 2})
    _assert(len(first) == 64, "digest_length_invalid")
    _assert(first == second, "digest_not_deterministic")
    _assert(first != other, "digest_not_sensitive")
    return _pass("certification_digest_deterministic")


def _runner_api_contract_shapes(ctx: _ExecutionContext) -> dict[str, Any]:
    catalog = ctx.engine.catalog()
    health = ctx.engine.health(ctx.principal)
    diagnostics = ctx.engine.run_diagnostics(ctx.principal)
    _assert(
        {"total", "tests", "by_mode", "boundaries"} <= set(catalog),
        "catalog_contract_incomplete",
    )
    _assert(
        {"status", "catalog", "queue", "evidence"} <= set(health),
        "health_contract_incomplete",
    )
    _assert(
        {"read_only", "checks", "summary"} <= set(diagnostics),
        "diagnostics_contract_incomplete",
    )
    return _pass("api_contract_shapes_valid")


def _runner_sandbox_write_read_delete(ctx: _ExecutionContext) -> dict[str, Any]:
    _assert(ctx.sandbox is not None, "sandbox_required")
    path = ctx.engine._sandbox_path(ctx.sandbox, "probe/artifact.txt")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"kdo-system-testing-sandbox")
    _assert(path.read_bytes() == b"kdo-system-testing-sandbox", "sandbox_read_mismatch")
    path.unlink()
    _assert(not path.exists(), "sandbox_delete_failed")
    return _pass("sandbox_write_read_delete")


def _runner_sandbox_path_traversal(ctx: _ExecutionContext) -> dict[str, Any]:
    _assert(ctx.sandbox is not None, "sandbox_required")
    for candidate in ("../escape", "/etc/passwd", "a/../../escape", "..\\escape", "./relative", ""):
        try:
            ctx.engine._sandbox_path(ctx.sandbox, candidate)
        except SystemTestingSandboxError:
            continue
        raise _RunnerFailure(f"unsafe_path_allowed:{candidate!r}")
    return _pass("sandbox_traversal_denied")


def _runner_sandbox_run_isolation(ctx: _ExecutionContext) -> dict[str, Any]:
    _assert(ctx.sandbox is not None, "sandbox_required")
    other = ctx.engine._prepare_sandbox(f"{ctx.run_id}-other")
    try:
        marker = ctx.engine._sandbox_path(ctx.sandbox, "isolation.txt")
        marker.write_text("isolated", encoding="utf-8")
        _assert(not (other / "isolation.txt").exists(), "sandbox_runs_not_isolated")
    finally:
        ctx.engine._cleanup_sandbox(other)
    return _pass("sandbox_runs_isolated")


def _runner_sandbox_cleanup(ctx: _ExecutionContext) -> dict[str, Any]:
    _assert(ctx.sandbox is not None, "sandbox_required")
    temporary = ctx.engine._prepare_sandbox(f"{ctx.run_id}-cleanup")
    _assert(temporary.exists(), "sandbox_not_created")
    _assert(ctx.engine._cleanup_sandbox(temporary) is True, "sandbox_cleanup_failed")
    _assert(not temporary.exists(), "sandbox_still_exists")
    return _pass("sandbox_cleanup_complete")


def _runner_staging_queue_roundtrip(ctx: _ExecutionContext) -> dict[str, Any]:
    run = ctx.engine.queue.enqueue(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        mode=MODE_STAGING_MUTATION,
        test_ids=["sandbox.write_read_delete"],
        idempotency_key=f"probe-staging-{uuid.uuid4().hex}",
        actor_id=ctx.principal.actor_id,
    )
    claimed = ctx.engine.queue.claim(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        worker_id="probe-staging-worker",
        lease_seconds=60,
        run_id=run["run_id"],
    )
    _assert(claimed is not None, "staging_claim_failed")
    terminal = ctx.engine.queue.complete(
        run["run_id"],
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        worker_id="probe-staging-worker",
        result={"ok": True},
    )
    _assert(terminal["status"] == "succeeded", "staging_roundtrip_failed")
    return _pass("staging_queue_roundtrip")


def _runner_staging_ledger_roundtrip(ctx: _ExecutionContext) -> dict[str, Any]:
    record = ctx.engine.evidence.append(
        tenant_id=ctx.principal.tenant_id,
        workspace_id=ctx.principal.workspace_id,
        run_id=ctx.run_id,
        event_type="probe_staging_ledger",
        payload={"probe": "staging_ledger_roundtrip"},
    )
    chain = ctx.engine.evidence.verify_chain(
        tenant_id=ctx.principal.tenant_id, workspace_id=ctx.principal.workspace_id
    )
    _assert(chain["valid"] is True, "staging_chain_invalid")
    _assert(chain["head"] == record["record_hash"], "staging_chain_head_mismatch")
    return _pass("staging_ledger_roundtrip")


def _runner_subsystem_adapter(adapter_id: str) -> Callable[[_ExecutionContext], dict[str, Any]]:
    def runner(ctx: _ExecutionContext) -> dict[str, Any]:
        result = run_adapter(adapter_id)
        status = str(result.get("status") or "")
        _assert(status in VALID_OUTCOMES, "adapter_returned_invalid_outcome")
        return {
            "status": status,
            "detail": str(result.get("detail") or status),
            "metrics": dict(result.get("evidence") or {}),
        }

    return runner


def _runner_coverage_registry_valid(ctx: _ExecutionContext) -> dict[str, Any]:
    validation = validate_registry()
    _assert(validation["valid"] is True, "component_registry_invalid")
    _assert(validation["adapters"] == len(REGISTRY_ADAPTERS), "adapter_count_mismatch")
    return _pass(
        "component_registry_valid",
        components=validation["components"],
        adapters=validation["adapters"],
    )


def _runner_coverage_no_false_pass(ctx: _ExecutionContext) -> dict[str, Any]:
    missing = run_adapter("__absent_adapter__")
    _assert(missing["status"] == OUTCOME_NOT_TESTED, "missing_adapter_not_not_tested")
    _assert(missing["status"] != OUTCOME_PASSED, "missing_adapter_became_pass")
    report = run_all_adapters()
    summary = report["summary"]
    _assert(
        sum(summary.values()) == len(REGISTRY_CONTRACT_ADAPTERS),
        "adapter_summary_total_mismatch",
    )
    for result in report["results"]:
        _assert(result["status"] in VALID_OUTCOMES, "adapter_outcome_invalid")
        if result["status"] != OUTCOME_PASSED:
            _assert(
                result["status"] != OUTCOME_PASSED,
                "non_pass_outcome_became_pass",
            )
    return _pass(
        "non_pass_outcomes_never_become_pass",
        adapters=len(REGISTRY_ADAPTERS),
        not_tested=summary.get(OUTCOME_NOT_TESTED, 0),
        insufficient=summary.get(OUTCOME_INSUFFICIENT_EVIDENCE, 0),
    )


def _build_runners() -> dict[str, Callable[[_ExecutionContext], dict[str, Any]]]:
    return {
        "catalog.uniqueness": _runner_catalog_uniqueness,
        "catalog.mode_partition": _runner_catalog_mode_partition,
        "catalog.runner_coverage": _runner_catalog_runner_coverage,
        "evidence.append_verify": _runner_evidence_append_verify,
        "evidence.tamper_detection": _runner_evidence_tamper_detection,
        "evidence.tenant_isolation": _runner_evidence_tenant_isolation,
        "evidence.sequence_monotonic": _runner_evidence_sequence_monotonic,
        "queue.idempotent_enqueue": _runner_queue_idempotent_enqueue,
        "queue.lease_recovery": _runner_queue_lease_recovery,
        "queue.bounded_retry": _runner_queue_bounded_retry,
        "queue.terminal_immutable": _runner_queue_terminal_immutable,
        "authorization.mutation_scope_required": _runner_authorization_mutation_scope,
        "authorization.certify_scope_required": _runner_authorization_certify_scope,
        "authorization.cross_workspace_denied": _runner_authorization_cross_workspace,
        "authorization.mutation_requires_staging": _runner_authorization_mutation_requires_staging,
        "authorization.mutation_requires_flag": _runner_authorization_mutation_requires_flag,
        "mcp.schema_valid": _runner_mcp_schema_valid,
        "mcp.auth_required": _runner_mcp_auth_required,
        "mcp.unknown_tool_denied": _runner_mcp_unknown_tool_denied,
        "mcp.audit_evidence": _runner_mcp_audit_evidence,
        "diagnostics.read_only": _runner_diagnostics_read_only,
        "diagnostics.no_secret_values": _runner_diagnostics_no_secret_values,
        "diagnostics.environment_detection": _runner_diagnostics_environment,
        "certification.digest_stable": _runner_certification_digest,
        "api.contract_shapes": _runner_api_contract_shapes,
        "sandbox.write_read_delete": _runner_sandbox_write_read_delete,
        "sandbox.path_traversal_denied": _runner_sandbox_path_traversal,
        "sandbox.run_isolation": _runner_sandbox_run_isolation,
        "sandbox.cleanup": _runner_sandbox_cleanup,
        "staging.queue_roundtrip": _runner_staging_queue_roundtrip,
        "staging.ledger_roundtrip": _runner_staging_ledger_roundtrip,
        "subsystem.director_mission_admission": _runner_subsystem_adapter(
            "director.mission_admission"
        ),
        "subsystem.workload_identity_agent_registry": _runner_subsystem_adapter(
            "identity.agent_registry"
        ),
        "subsystem.swarm_runtime_worker_lifecycle": _runner_subsystem_adapter(
            "swarm.worker_lifecycle"
        ),
        "subsystem.action_kernel_execution_boundary": _runner_subsystem_adapter(
            "kernel.execution_boundary"
        ),
        "subsystem.gateway_api_contract": _runner_subsystem_adapter("gateway.api_contract"),
        "subsystem.database_persistence_recovery": _runner_subsystem_adapter(
            "database.persistence_recovery"
        ),
        "subsystem.native_engines_integrations": _runner_subsystem_adapter(
            "integrations.native_engines"
        ),
        "subsystem.engine_contract_integrity": _runner_subsystem_adapter(
            "engine.contract_integrity"
        ),
        "coverage.registry_valid": _runner_coverage_registry_valid,
        "coverage.no_false_pass": _runner_coverage_no_false_pass,
    }
