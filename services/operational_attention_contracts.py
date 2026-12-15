"""Versioned contracts for the canonical operational-attention surface.

This module is intentionally dependency-light: it holds the typed wire
contracts, deterministic identifiers, freshness math, cursor encoding and
bounded pagination. It does not read databases, call providers or grant
authority.

Design law (KDO): intelligence and recommendations are advisory. Plan
admission, approval and execution authority remain owned by the existing
governed endpoints. Every contract here carries explicit
``actionAuthorityGranted = False``.
"""
from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence


OPERATIONAL_ATTENTION_SCHEMA = "OperationalAttention/v1"
OPERATIONAL_ATTENTION_CONTRACT_VERSION = "1.0"
ATTENTION_EVENT_SCHEMA = "OperationalAttentionEvent/v1"
DECISION_QUEUE_SCHEMA = "OperationalDecisionQueue/v1"

READ_ONLY_AUTHORITY_NOTE = (
    "Read-only projection. Intelligence is not execution authority. "
    "Approval, admission, dispatch and execution must use the existing "
    "governed endpoints."
)


class AttentionKind(str, Enum):
    COMMAND_APPROVAL = "command_approval"
    COMMAND_EXECUTION = "command_execution"
    COMMAND_RECONCILIATION = "command_reconciliation"
    DIRECTOR_TASK = "director_task"
    DIRECTOR_ALERT = "director_alert"
    DIRECTOR_RECOMMENDATION = "director_recommendation"
    META_INCIDENT = "meta_incident"
    OUTBOX_RECONCILIATION = "outbox_reconciliation"
    GUARDIAN_SECURITY_ISSUE = "guardian_security_issue"
    SITUATION_EVIDENCE_GAP = "situation_evidence_gap"


class AttentionSeverity(str, Enum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


SEVERITY_RANK: Mapping[str, int] = {
    AttentionSeverity.INFO.value: 0,
    AttentionSeverity.LOW.value: 1,
    AttentionSeverity.MEDIUM.value: 2,
    AttentionSeverity.HIGH.value: 3,
    AttentionSeverity.CRITICAL.value: 4,
}


class FreshnessState(str, Enum):
    FRESH = "FRESH"
    AGING = "AGING"
    STALE = "STALE"
    UNKNOWN = "UNKNOWN"


class LifecycleApplicability(str, Enum):
    ACTIONABLE = "ACTIONABLE"
    MONITORING = "MONITORING"
    RESOLVED = "RESOLVED"
    UNKNOWN = "UNKNOWN"


class SourceStatus(str, Enum):
    LIVE = "LIVE"
    PARTIAL = "PARTIAL"
    UNAVAILABLE = "UNAVAILABLE"


class TenantScope(str, Enum):
    WORKSPACE = "workspace"
    PLATFORM = "platform"


class AttentionEventType(str, Enum):
    RAISED = "attention.item.raised"
    UPDATED = "attention.item.updated"
    RESOLVED = "attention.item.resolved"
    SOURCE_CHANGED = "attention.source.changed"
    SOURCE_DEGRADED = "attention.source.degraded"
    SOURCE_RECOVERED = "attention.source.recovered"
    TRANSACTION_LIFECYCLE = "attention.transaction.lifecycle"


class CursorError(ValueError):
    """Raised when an opaque cursor cannot be decoded for this workspace."""


# Per-kind freshness TTLs (seconds). These bound how long an operator surface
# may present a source observation as current without marking it stale.
FRESHNESS_TTL_SECONDS: Mapping[str, int] = {
    AttentionKind.COMMAND_APPROVAL.value: 900,
    AttentionKind.COMMAND_EXECUTION.value: 300,
    AttentionKind.COMMAND_RECONCILIATION.value: 300,
    AttentionKind.DIRECTOR_TASK.value: 900,
    AttentionKind.DIRECTOR_ALERT.value: 300,
    AttentionKind.DIRECTOR_RECOMMENDATION.value: 3600,
    AttentionKind.META_INCIDENT.value: 300,
    AttentionKind.OUTBOX_RECONCILIATION.value: 120,
    AttentionKind.GUARDIAN_SECURITY_ISSUE.value: 900,
    AttentionKind.SITUATION_EVIDENCE_GAP.value: 300,
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def parse_timestamp(value: Any) -> datetime | None:
    """Parse a source timestamp without inventing one when it is absent."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        try:
            parsed = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)


def fingerprint(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def stable_item_id(kind: str, source_system: str, reference_id: str) -> str:
    """Deterministic identifier so the same source record is never duplicated."""
    digest = hashlib.sha256(
        canonical_json({"kind": kind, "source": source_system, "ref": reference_id}).encode("utf-8")
    ).hexdigest()[:32]
    return f"oa:{kind}:{digest}"


@dataclass(frozen=True)
class Freshness:
    observed_at: str | None
    age_seconds: float | None
    state: str
    ttl_seconds: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "observedAt": self.observed_at,
            "ageSeconds": self.age_seconds,
            "state": self.state,
            "ttlSeconds": self.ttl_seconds,
        }


def compute_freshness(
    observed_at: Any,
    ttl_seconds: int,
    *,
    now: datetime | None = None,
) -> Freshness:
    parsed = parse_timestamp(observed_at)
    if parsed is None:
        return Freshness(
            observed_at=None,
            age_seconds=None,
            state=FreshnessState.UNKNOWN.value,
            ttl_seconds=ttl_seconds,
        )
    current = now or utc_now()
    age = max(0.0, (current - parsed).total_seconds())
    if age <= ttl_seconds * 0.5:
        state = FreshnessState.FRESH.value
    elif age <= ttl_seconds:
        state = FreshnessState.AGING.value
    else:
        state = FreshnessState.STALE.value
    return Freshness(
        observed_at=iso(parsed),
        age_seconds=round(age, 3),
        state=state,
        ttl_seconds=ttl_seconds,
    )


@dataclass(frozen=True)
class EvidenceRef:
    source: str
    reference_id: str
    fingerprint: str
    observed_at: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "referenceId": self.reference_id,
            "fingerprint": self.fingerprint,
            "observedAt": self.observed_at,
        }


@dataclass(frozen=True)
class ActionPermissions:
    """Display-only permission projection.

    ``callerRoleSatisfiesDisplay`` is a UI hint derived from the authenticated
    role. It never authorizes an action; the governed endpoint remains the only
    authority.
    """

    required_role: str
    governed_endpoint: str | None
    caller_role_satisfies_display: bool
    advisory_only: bool
    action_authority_granted: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "requiredRole": self.required_role,
            "governedEndpoint": self.governed_endpoint,
            "callerRoleSatisfiesDisplay": self.caller_role_satisfies_display,
            "advisoryOnly": self.advisory_only,
            "actionAuthorityGranted": False,
            "authorityNote": READ_ONLY_AUTHORITY_NOTE,
        }


@dataclass(frozen=True)
class AttentionSourceRef:
    system: str
    authority: str
    reference_table: str
    reference_id: str
    observed_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "system": self.system,
            "authority": self.authority,
            "referenceTable": self.reference_table,
            "referenceId": self.reference_id,
            "observedAt": self.observed_at,
        }


@dataclass(frozen=True)
class AttentionItem:
    item_id: str
    workspace_id: str
    tenant_scope: str
    kind: str
    severity: str
    status: str
    lifecycle_applicability: str
    title: str
    summary: str
    source: AttentionSourceRef
    evidence: tuple[EvidenceRef, ...]
    freshness: Freshness
    action_permissions: ActionPermissions
    advisory_only: bool
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def sort_key(self) -> tuple[float, float, str]:
        observed = parse_timestamp(self.freshness.observed_at)
        epoch = observed.timestamp() if observed else 0.0
        return (-float(SEVERITY_RANK.get(self.severity, 0)), -epoch, self.item_id)

    def fingerprint(self) -> str:
        return fingerprint(self.as_dict(include_fingerprint=False))

    def as_dict(self, *, include_fingerprint: bool = True) -> dict[str, Any]:
        payload = {
            "itemId": self.item_id,
            "workspaceId": self.workspace_id,
            "tenantScope": self.tenant_scope,
            "kind": self.kind,
            "severity": self.severity,
            "status": self.status,
            "lifecycleApplicability": self.lifecycle_applicability,
            "title": self.title,
            "summary": self.summary,
            "source": self.source.as_dict(),
            "evidence": [ref.as_dict() for ref in self.evidence],
            "freshness": self.freshness.as_dict(),
            "actionPermissions": self.action_permissions.as_dict(),
            "advisoryOnly": bool(self.advisory_only),
            "actionAuthorityGranted": False,
            "metadata": dict(self.metadata),
        }
        if include_fingerprint:
            payload["fingerprint"] = self.fingerprint()
        return payload


@dataclass(frozen=True)
class SourceHealth:
    source: str
    status: str
    record_count: int
    observed_at: str | None
    tenant_scope: str
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "status": self.status,
            "recordCount": self.record_count,
            "observedAt": self.observed_at,
            "tenantScope": self.tenant_scope,
            "error": self.error,
        }


@dataclass(frozen=True)
class DecisionQueueEntry:
    entry_id: str
    workspace_id: str
    source_type: str
    authoritative_table: str
    authoritative_id: str
    title: str
    risk: str
    status: str
    requested_at: str | None
    required_role: str
    governed_endpoint: str | None
    governed_authority: str
    freshness: Freshness
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "entryId": self.entry_id,
            "workspaceId": self.workspace_id,
            "sourceType": self.source_type,
            "authoritativeTable": self.authoritative_table,
            "authoritativeId": self.authoritative_id,
            "title": self.title,
            "risk": self.risk,
            "status": self.status,
            "requestedAt": self.requested_at,
            "requiredRole": self.required_role,
            "governedEndpoint": self.governed_endpoint,
            "governedAuthority": self.governed_authority,
            "freshness": self.freshness.as_dict(),
            "secondApprovalAuthorityCreated": False,
            "actionAuthorityGranted": False,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class AttentionEvent:
    event_id: str
    sequence: int
    workspace_id: str
    tenant_scope: str
    event_type: str
    kind: str | None
    item_id: str | None
    occurred_at: str | None
    payload: Mapping[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": ATTENTION_EVENT_SCHEMA,
            "eventId": self.event_id,
            "sequence": self.sequence,
            "workspaceId": self.workspace_id,
            "tenantScope": self.tenant_scope,
            "eventType": self.event_type,
            "kind": self.kind,
            "itemId": self.item_id,
            "occurredAt": self.occurred_at,
            "payload": dict(self.payload),
            "actionAuthorityGranted": False,
        }


# ── Opaque cursor encoding ────────────────────────────────────────────────


def _cursor_checksum(payload: Mapping[str, Any], workspace_id: str) -> str:
    material = canonical_json(payload) + "|" + workspace_id
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def encode_cursor(payload: Mapping[str, Any], workspace_id: str) -> str:
    body = dict(payload)
    body["ws"] = workspace_id
    body["ck"] = _cursor_checksum(body, workspace_id)
    raw = canonical_json(body).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str, workspace_id: str) -> dict[str, Any]:
    if not cursor or not str(cursor).strip():
        raise CursorError("cursor is empty")
    if len(str(cursor).strip()) > 4096:
        raise CursorError("cursor is too large")
    try:
        padded = str(cursor).strip() + "=" * (-len(str(cursor).strip()) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        body = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - malformed cursor is a client error
        raise CursorError("cursor is malformed") from exc
    if not isinstance(body, dict):
        raise CursorError("cursor is malformed")
    if str(body.get("ws")) != str(workspace_id):
        raise CursorError("cursor belongs to a different workspace")
    checksum = body.pop("ck", None)
    if checksum != _cursor_checksum(body, workspace_id):
        raise CursorError("cursor checksum mismatch")
    return body


# ── Bounded pagination ────────────────────────────────────────────────────


def clamp_limit(value: int | None, *, default: int = 50, maximum: int = 200) -> int:
    try:
        parsed = int(value) if value is not None else default
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, maximum))


def paginate_items(
    items: Sequence[AttentionItem],
    *,
    workspace_id: str,
    limit: int,
    cursor: str | None = None,
) -> tuple[list[AttentionItem], str | None, bool]:
    """Return one bounded page ordered by severity, recency and stable id."""
    ordered = sorted(items, key=lambda item: item.sort_key)
    if cursor:
        payload = decode_cursor(cursor, workspace_id)
        after = payload.get("after")
        if not isinstance(after, list) or len(after) != 3:
            raise CursorError("cursor is malformed")
        after_key = (float(after[0]), float(after[1]), str(after[2]))
        ordered = [item for item in ordered if item.sort_key > after_key]
    page = ordered[:limit]
    has_more = len(ordered) > limit
    next_cursor = None
    if has_more and page:
        key = page[-1].sort_key
        next_cursor = encode_cursor({"after": [key[0], key[1], key[2]]}, workspace_id)
    return page, next_cursor, has_more


def paginate_decision_queue(
    entries: Sequence[DecisionQueueEntry],
    *,
    workspace_id: str,
    limit: int,
    cursor: str | None = None,
) -> tuple[list[DecisionQueueEntry], str | None, bool]:
    ordered = sorted(
        entries,
        key=lambda entry: (
            -float(SEVERITY_RANK.get(str(entry.risk).lower(), 0)),
            -((parse_timestamp(entry.requested_at).timestamp()) if parse_timestamp(entry.requested_at) else 0.0),
            entry.entry_id,
        ),
    )
    if cursor:
        payload = decode_cursor(cursor, workspace_id)
        after = payload.get("after")
        if not isinstance(after, list) or len(after) != 3:
            raise CursorError("cursor is malformed")
        after_key = (float(after[0]), float(after[1]), str(after[2]))
        ordered = [
            entry
            for entry in ordered
            if (
                -float(SEVERITY_RANK.get(str(entry.risk).lower(), 0)),
                -((parse_timestamp(entry.requested_at).timestamp()) if parse_timestamp(entry.requested_at) else 0.0),
                entry.entry_id,
            )
            > after_key
        ]
    page = ordered[:limit]
    has_more = len(ordered) > limit
    next_cursor = None
    if has_more and page:
        last = page[-1]
        key = (
            -float(SEVERITY_RANK.get(str(last.risk).lower(), 0)),
            -((parse_timestamp(last.requested_at).timestamp()) if parse_timestamp(last.requested_at) else 0.0),
            last.entry_id,
        )
        next_cursor = encode_cursor({"after": [key[0], key[1], key[2]]}, workspace_id)
    return page, next_cursor, has_more


def summarize_items(items: Iterable[AttentionItem]) -> dict[str, Any]:
    by_kind: dict[str, int] = {}
    by_severity: dict[str, int] = {}
    actionable = 0
    stale = 0
    advisory = 0
    total = 0
    for item in items:
        total += 1
        by_kind[item.kind] = by_kind.get(item.kind, 0) + 1
        by_severity[item.severity] = by_severity.get(item.severity, 0) + 1
        if item.lifecycle_applicability == LifecycleApplicability.ACTIONABLE.value:
            actionable += 1
        if item.freshness.state == FreshnessState.STALE.value:
            stale += 1
        if item.advisory_only:
            advisory += 1
    return {
        "total": total,
        "actionable": actionable,
        "stale": stale,
        "advisory": advisory,
        "byKind": by_kind,
        "bySeverity": by_severity,
    }


__all__ = [
    "OPERATIONAL_ATTENTION_SCHEMA",
    "OPERATIONAL_ATTENTION_CONTRACT_VERSION",
    "ATTENTION_EVENT_SCHEMA",
    "DECISION_QUEUE_SCHEMA",
    "READ_ONLY_AUTHORITY_NOTE",
    "AttentionKind",
    "AttentionSeverity",
    "SEVERITY_RANK",
    "FreshnessState",
    "LifecycleApplicability",
    "SourceStatus",
    "TenantScope",
    "AttentionEventType",
    "CursorError",
    "FRESHNESS_TTL_SECONDS",
    "utc_now",
    "iso",
    "parse_timestamp",
    "canonical_json",
    "fingerprint",
    "stable_item_id",
    "Freshness",
    "compute_freshness",
    "EvidenceRef",
    "ActionPermissions",
    "AttentionSourceRef",
    "AttentionItem",
    "SourceHealth",
    "DecisionQueueEntry",
    "AttentionEvent",
    "encode_cursor",
    "decode_cursor",
    "clamp_limit",
    "paginate_items",
    "paginate_decision_queue",
    "summarize_items",
]
