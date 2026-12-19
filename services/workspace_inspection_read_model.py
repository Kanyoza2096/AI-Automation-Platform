"""Stage 1 read-only workspace inspection projection.

This module composes the existing read-only ``SupabaseTableSource`` adapter
over a small allowlist of durable, workspace-scoped tables. It never writes,
executes, dispatches, admits, spawns, publishes or mutates. It does not create
a new store or duplicate an observability system.

Every collection below was verified against its migration before inclusion:
the table exists, has a ``workspace_id`` column, and the adapter filters on it.
Sources that are process-local, unscoped, or unverifiable are deliberately
excluded (see ``docs/INSPECTION_GATEWAY_STAGE1.md``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any, Mapping

from services.intelligence_brain_read_model import SupabaseTableSource

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
MAX_OFFSET = 10_000

_MAX_DEPTH = 6
_MAX_STRING = 2_000
_MAX_LIST = 50
_MAX_KEYS = 100

_SENSITIVE_KEY = re.compile(
    r"(secret|token|password|passwd|authorization|credential|api[_-]?key|"
    r"private[_-]?key|cookie|session[_-]?id|bearer|signing[_-]?key)",
    re.IGNORECASE,
)
_PII_KEY = re.compile(
    r"(e?mail|phone|mobile|address|ssn|social[_-]?security|passport|"
    r"date[_-]?of[_-]?birth|dob|full[_-]?name|first[_-]?name|last[_-]?name|"
    r"recipient|contact[_-]?email)",
    re.IGNORECASE,
)
_TOKEN_METRIC_KEYS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "reasoning_tokens",
    }
)
_EMAIL_VALUE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_BEARER_VALUE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]+")
_PHONE_VALUE = re.compile(
    r"(?<!\d)(?:\+[1-9]\d{0,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)"
)


class DurableStoreUnavailable(RuntimeError):
    """The durable read store is absent or unreadable; never fabricate rows."""


@dataclass(frozen=True)
class InspectionCollection:
    """One allowlisted durable, workspace-scoped read source."""

    name: str
    table: str
    columns: str
    order_column: str
    id_column: str
    migration: str
    description: str


# Only tables confirmed durable and workspace-scoped in the migrations below.
# ``external_execution_ledger.workspace_id`` is TEXT after migration 033.
#
# Stage 1 intentionally projects only stable identifiers, labels, statuses,
# counters and timestamps. Unclassified free text and opaque JSON columns are
# excluded entirely rather than passed through a best-effort PII mask.
COLLECTIONS: dict[str, InspectionCollection] = {
    "decisions": InspectionCollection(
        name="decisions",
        table="decisions",
        columns=(
            "decision_id,source,action_name,approved,correlation_id,risk_level,"
            "outcome_at,outcome_score,outcome_source,created_at"
        ),
        order_column="created_at",
        id_column="decision_id",
        migration="migrations/022_phase2_distributed_authority.sql",
        description="Governed decisions recorded by the decision boundary.",
    ),
    "executions": InspectionCollection(
        name="executions",
        table="external_execution_ledger",
        columns=(
            "execution_id,action,status,attempt,provider,created_at,updated_at"
        ),
        order_column="created_at",
        id_column="execution_id",
        migration=(
            "migrations/027_external_execution_ledger.sql; "
            "migrations/033_durable_authority_hardening.sql"
        ),
        description="Durable external execution ledger entries.",
    ),
    "action-intents": InspectionCollection(
        name="action-intents",
        table="action_outbox",
        columns=(
            "intent_id,action_type,risk_level,decision_id,correlation_id,"
            "source,status,execution_id,attempts,created_at,updated_at"
        ),
        order_column="created_at",
        id_column="intent_id",
        migration="migrations/045_action_execution_kernel.sql",
        description="Durable action-intent outbox rows (not the process-local publisher).",
    ),
    "agents": InspectionCollection(
        name="agents",
        table="agent_identities",
        columns=(
            "agent_id,agent_class,version,status,created_at,updated_at"
        ),
        order_column="created_at",
        id_column="agent_id",
        migration="migrations/088_v71_1_agent_identity.sql",
        description="Durable agent identity metadata; grants no authority.",
    ),
    "runs": InspectionCollection(
        name="runs",
        table="agent_autonomous_runs",
        columns=(
            "run_id,agent_id,plan_id,workflow_id,status,version,attempt,"
            "reconciliation_required,created_at,updated_at"
        ),
        order_column="created_at",
        id_column="run_id",
        migration=(
            "migrations/096_v71_9_bounded_autonomous_operations.sql; "
            "migrations/097_v71_10_durable_workforce_runtime.sql"
        ),
        description="Durable autonomous run state without lease or raw event payloads.",
    ),
}


def get_collection(name: str) -> InspectionCollection:
    try:
        return COLLECTIONS[name]
    except KeyError as exc:
        raise KeyError(f"unknown inspection collection: {name}") from exc


def list_collections() -> list[InspectionCollection]:
    return list(COLLECTIONS.values())


def _bounded(limit: int, offset: int) -> tuple[int, int]:
    if limit < 1 or limit > MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    if offset < 0 or offset > MAX_OFFSET:
        raise ValueError(f"offset must be between 0 and {MAX_OFFSET}")
    return limit, offset


def _redact_string(value: str) -> str:
    if len(value) > _MAX_STRING:
        value = value[:_MAX_STRING] + f"…[truncated {len(value) - _MAX_STRING} chars]"
    if _BEARER_VALUE.search(value):
        value = _BEARER_VALUE.sub("[redacted:bearer]", value)
    if _EMAIL_VALUE.search(value):
        value = _EMAIL_VALUE.sub("[redacted:email]", value)
    if _PHONE_VALUE.search(value):
        value = _PHONE_VALUE.sub("[redacted:phone]", value)
    return value


def redact(value: Any, depth: int = 0) -> Any:
    """Bound and redact one record before it leaves the backend.

    Structured credential/PII keys are redacted, and obvious bearer tokens,
    email addresses and common phone formats in the remaining label/ID strings
    are masked. This is deliberately not a general PII classifier: Stage 1
    excludes unclassified free-text and opaque JSON columns at projection time
    instead of claiming that arbitrary prose has been classified.
    """
    if depth > _MAX_DEPTH:
        return "[depth limit]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact(item, depth + 1) for item in list(value)[:_MAX_LIST]]
    if isinstance(value, Mapping):
        output: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_KEYS:
                output["__truncated__"] = True
                break
            name = str(key)
            is_token_metric = (
                name.lower() in _TOKEN_METRIC_KEYS
                and isinstance(item, (int, float))
                and not isinstance(item, bool)
            )
            if not is_token_metric and (
                _SENSITIVE_KEY.search(name) or _PII_KEY.search(name)
            ):
                output[name] = (
                    f"[redacted:{len(item)} chars]" if isinstance(item, str) else "[redacted]"
                )
                continue
            output[name] = redact(item, depth + 1)
        return output
    return _redact_string(str(value))


def _observed_at() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_page(
    collection: InspectionCollection,
    workspace_id: str,
    *,
    db: Any,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    """Read one bounded page from a durable, workspace-scoped table."""
    workspace_id = str(workspace_id or "").strip()
    if not workspace_id:
        raise ValueError("workspace_id is required")
    limit, offset = _bounded(limit, offset)
    if db is None:
        raise DurableStoreUnavailable("durable_store_unavailable")

    source = SupabaseTableSource(
        db,
        collection.table,
        collection.columns,
        collection.order_column,
        id_column=collection.id_column,
    )
    try:
        page = source.page(workspace_id, limit=limit, offset=offset)
    except Exception as exc:  # noqa: BLE001 - report, never fabricate
        raise DurableStoreUnavailable(
            f"{collection.table}:{type(exc).__name__}"
        ) from exc

    rows = [
        redact(row)
        for row in (page.get("rows") or [])
        if isinstance(row, dict)
    ]
    total = page.get("total")
    consumed = offset + len(rows)
    if isinstance(total, int):
        next_offset = consumed if consumed < total else None
    else:
        next_offset = consumed if len(rows) == limit else None

    return {
        "schema": "KDO.WorkspaceInspection/v1",
        "stage": "stage1_read_only",
        "collection": collection.name,
        "workspace_id": workspace_id,
        "observed_at": _observed_at(),
        "source": {
            "kind": "durable_table",
            "table": collection.table,
            "adapter": "services.intelligence_brain_read_model.SupabaseTableSource",
            "tenant_scope": "workspace_id",
            "migration": collection.migration,
            "read_only": True,
        },
        "pagination": {
            "limit": limit,
            "offset": offset,
            "returned": len(rows),
            "total": total,
            "next_offset": next_offset,
        },
        "items": rows,
        "coverage": {
            "complete": False,
            "note": (
                "Stage 1 exposes one bounded durable workspace-scoped table. "
                "It is not a complete system view and excludes process-local "
                "event/outbox state and unscoped sources."
            ),
        },
        "authority": {
            "read_only": True,
            "action_authority_granted": False,
            "mutation_allowed": False,
            "execution_allowed": False,
        },
    }
