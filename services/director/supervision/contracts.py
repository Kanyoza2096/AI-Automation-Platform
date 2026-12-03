"""Pure, immutable contracts for Persistent Director supervisory state.

These types deliberately perform no I/O, persistence, scheduling, or execution.
They are the validation boundary for the later repository/RPC implementation.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import ClassVar, Sequence


_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _required(value: str, name: str, *, limit: int = 256) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{name}_required")
    if len(normalized) > limit:
        raise ValueError(f"{name}_too_long")
    return normalized


def _aware(value: datetime, name: str) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name}_must_be_timezone_aware")


def _digest(value: str, name: str) -> str:
    normalized = _required(value, name, limit=64).lower()
    if not _SHA256.fullmatch(normalized):
        raise ValueError(f"{name}_must_be_sha256_hex")
    return normalized


def evidence_set_digest(receipt_ids: Sequence[str]) -> str:
    """Stable digest over a sorted, unique set of immutable receipt identities."""
    normalized = tuple(sorted(_required(item, "receipt_id") for item in receipt_ids))
    if any("\n" in item or "\r" in item for item in normalized):
        raise ValueError("receipt_id_contains_line_break")
    if len(normalized) != len(set(normalized)):
        raise ValueError("duplicate_receipt_id")
    payload = "\n".join(normalized).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class ScopeType(str, Enum):
    PLATFORM = "platform"
    WORKSPACE = "workspace"


class CycleStatus(str, Enum):
    RESERVED = "reserved"
    RUNNING = "running"
    COMMITTED = "committed"
    OUTCOME_UNKNOWN = "outcome_unknown"
    FAILED = "failed"


class ReceiptDisposition(str, Enum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    QUARANTINED = "quarantined"


class AssessmentStatus(str, Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNKNOWN = "unknown"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


@dataclass(frozen=True, order=True)
class SupervisorScope:
    """Canonical partition key; platform and workspace scopes cannot overlap."""

    scope_type: ScopeType
    scope_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.scope_type, ScopeType):
            raise ValueError("scope_type_invalid")
        scope_id = _required(self.scope_id, "scope_id")
        if self.scope_type is ScopeType.PLATFORM and scope_id != "platform":
            raise ValueError("platform_scope_id_must_be_platform")
        if self.scope_type is ScopeType.WORKSPACE and scope_id == "platform":
            raise ValueError("workspace_scope_id_cannot_be_platform")
        object.__setattr__(self, "scope_id", scope_id)

    @property
    def workspace_id(self) -> str | None:
        return self.scope_id if self.scope_type is ScopeType.WORKSPACE else None


@dataclass(frozen=True)
class SupervisorIdentity:
    scope: SupervisorScope
    supervisor_id: str
    policy_version: str

    def __post_init__(self) -> None:
        if not isinstance(self.scope, SupervisorScope):
            raise ValueError("supervisor_scope_required")
        object.__setattr__(self, "supervisor_id", _required(self.supervisor_id, "supervisor_id"))
        object.__setattr__(self, "policy_version", _required(self.policy_version, "policy_version", limit=80))


@dataclass(frozen=True)
class SupervisoryCycle:
    cycle_id: str
    identity: SupervisorIdentity
    idempotency_key: str
    request_fingerprint: str
    status: CycleStatus
    expected_state_version: int
    started_at: datetime
    finished_at: datetime | None = None
    reason_code: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "cycle_id", _required(self.cycle_id, "cycle_id"))
        object.__setattr__(self, "idempotency_key", _required(self.idempotency_key, "idempotency_key", limit=160))
        object.__setattr__(self, "request_fingerprint", _digest(self.request_fingerprint, "request_fingerprint"))
        if not isinstance(self.identity, SupervisorIdentity) or not isinstance(self.status, CycleStatus):
            raise ValueError("cycle_identity_or_status_invalid")
        if isinstance(self.expected_state_version, bool) or self.expected_state_version < 0:
            raise ValueError("expected_state_version_invalid")
        _aware(self.started_at, "cycle_started_at")
        if self.finished_at is not None:
            _aware(self.finished_at, "cycle_finished_at")
            if self.finished_at < self.started_at:
                raise ValueError("cycle_finished_before_started")
        terminal = self.status in {CycleStatus.COMMITTED, CycleStatus.OUTCOME_UNKNOWN, CycleStatus.FAILED}
        if terminal != (self.finished_at is not None):
            raise ValueError("cycle_terminal_timestamp_mismatch")
        if self.reason_code is not None:
            object.__setattr__(self, "reason_code", _required(self.reason_code, "reason_code", limit=120))



@dataclass(frozen=True)
class CycleTransition:
    """Append-only lifecycle fact; terminal states cannot be rewritten."""

    transition_id: str
    cycle_id: str
    scope: SupervisorScope
    sequence_number: int
    from_status: CycleStatus | None
    to_status: CycleStatus
    actor_type: str
    actor_id: str
    occurred_at: datetime
    reason_code: str | None = None
    reconciliation_evidence_refs: tuple[str, ...] = ()

    _ALLOWED: ClassVar[dict[CycleStatus | None, set[CycleStatus]]] = {
        None: {CycleStatus.RESERVED},
        CycleStatus.RESERVED: {CycleStatus.RUNNING, CycleStatus.FAILED},
        CycleStatus.RUNNING: {CycleStatus.COMMITTED, CycleStatus.OUTCOME_UNKNOWN, CycleStatus.FAILED},
        CycleStatus.OUTCOME_UNKNOWN: {CycleStatus.COMMITTED, CycleStatus.FAILED},
        CycleStatus.COMMITTED: set(),
        CycleStatus.FAILED: set(),
    }

    def __post_init__(self) -> None:
        for name in ("transition_id", "cycle_id", "actor_type", "actor_id"):
            object.__setattr__(self, name, _required(getattr(self, name), name))
        if not isinstance(self.scope, SupervisorScope):
            raise ValueError("transition_scope_required")
        if self.to_status not in self._ALLOWED.get(self.from_status, set()):
            raise ValueError("cycle_transition_not_allowed")
        if isinstance(self.sequence_number, bool) or not isinstance(self.sequence_number, int) or self.sequence_number < 1:
            raise ValueError("transition_sequence_invalid")
        _aware(self.occurred_at, "transition_occurred_at")
        refs = tuple(_required(item, "reconciliation_evidence_ref", limit=512) for item in self.reconciliation_evidence_refs)
        if len(refs) != len(set(refs)):
            raise ValueError("duplicate_reconciliation_evidence_ref")
        object.__setattr__(self, "reconciliation_evidence_refs", refs)
        if self.from_status is CycleStatus.OUTCOME_UNKNOWN and self.to_status is CycleStatus.COMMITTED and not refs:
            raise ValueError("unknown_cycle_commit_requires_reconciliation_evidence")
        if self.reason_code is not None:
            object.__setattr__(self, "reason_code", _required(self.reason_code, "reason_code", limit=120))


@dataclass(frozen=True)
class ObservationReceipt:
    observation_id: str
    cycle_id: str
    scope: SupervisorScope
    source_scope: SupervisorScope
    producer_id: str
    contract_name: str
    source_version: str
    observed_at: datetime
    disposition: ReceiptDisposition
    evidence_ref: str | None = None
    correlation_id: str | None = None
    reason_code: str | None = None

    def __post_init__(self) -> None:
        for name in ("observation_id", "cycle_id", "producer_id", "contract_name", "source_version"):
            object.__setattr__(self, name, _required(getattr(self, name), name))
        if (not isinstance(self.scope, SupervisorScope)
                or not isinstance(self.source_scope, SupervisorScope)
                or not isinstance(self.disposition, ReceiptDisposition)):
            raise ValueError("observation_scope_or_disposition_invalid")
        if (self.scope.scope_type is ScopeType.PLATFORM
                and self.source_scope.scope_type is ScopeType.WORKSPACE):
            raise ValueError("platform_supervisor_cannot_ingest_workspace_source")
        if (self.scope.scope_type is ScopeType.WORKSPACE
                and self.source_scope.scope_type is ScopeType.WORKSPACE
                and self.scope.scope_id != self.source_scope.scope_id):
            raise ValueError("supervisor_source_workspace_scope_mismatch")
        _aware(self.observed_at, "observation_observed_at")
        for name in ("evidence_ref", "correlation_id", "reason_code"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _required(value, name, limit=512))


@dataclass(frozen=True)
class SupervisoryCheckpoint:
    checkpoint_id: str
    identity: SupervisorIdentity
    cycle_id: str
    aggregate_version: int
    receipt_ids: tuple[str, ...]
    evidence_digest: str
    created_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "checkpoint_id", _required(self.checkpoint_id, "checkpoint_id"))
        object.__setattr__(self, "cycle_id", _required(self.cycle_id, "cycle_id"))
        if not isinstance(self.identity, SupervisorIdentity):
            raise ValueError("checkpoint_identity_required")
        if isinstance(self.aggregate_version, bool) or self.aggregate_version < 1:
            raise ValueError("checkpoint_aggregate_version_invalid")
        normalized = tuple(sorted(_required(item, "receipt_id") for item in self.receipt_ids))
        if len(normalized) != len(set(normalized)):
            raise ValueError("duplicate_receipt_id")
        object.__setattr__(self, "receipt_ids", normalized)
        expected = evidence_set_digest(normalized)
        actual = _digest(self.evidence_digest, "evidence_digest")
        if actual != expected:
            raise ValueError("checkpoint_evidence_digest_mismatch")
        object.__setattr__(self, "evidence_digest", actual)
        _aware(self.created_at, "checkpoint_created_at")


@dataclass(frozen=True)
class SupervisoryAssessment:
    assessment_id: str
    identity: SupervisorIdentity
    cycle_id: str
    status: AssessmentStatus
    evidence_digest: str
    reason_codes: tuple[str, ...] = ()
    unknowns: tuple[str, ...] = ()
    disagreements: tuple[str, ...] = ()
    recommendation_refs: tuple[str, ...] = ()
    authority: str = field(default="advisory", init=False)
    grants_execution_authority: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "assessment_id", _required(self.assessment_id, "assessment_id"))
        object.__setattr__(self, "cycle_id", _required(self.cycle_id, "cycle_id"))
        if not isinstance(self.identity, SupervisorIdentity) or not isinstance(self.status, AssessmentStatus):
            raise ValueError("assessment_identity_or_status_invalid")
        object.__setattr__(self, "evidence_digest", _digest(self.evidence_digest, "evidence_digest"))
        for name in ("reason_codes", "unknowns", "disagreements", "recommendation_refs"):
            values = tuple(_required(item, name, limit=512) for item in getattr(self, name))
            if len(values) != len(set(values)):
                raise ValueError(f"{name}_must_be_unique")
            object.__setattr__(self, name, values)


@dataclass(frozen=True)
class SupervisorState:
    identity: SupervisorIdentity
    version: int = 0
    latest_checkpoint_id: str | None = None
    last_cycle_id: str | None = None
    status: str = "uninitialized"
    source_cursors: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.identity, SupervisorIdentity):
            raise ValueError("supervisor_identity_required")
        if isinstance(self.version, bool) or self.version < 0:
            raise ValueError("supervisor_version_invalid")
        if self.latest_checkpoint_id is not None:
            object.__setattr__(self, "latest_checkpoint_id", _required(self.latest_checkpoint_id, "latest_checkpoint_id"))
        if self.last_cycle_id is not None:
            object.__setattr__(self, "last_cycle_id", _required(self.last_cycle_id, "last_cycle_id"))
        object.__setattr__(self, "status", _required(self.status, "supervisor_status", limit=80))
        cursors = tuple(sorted(( _required(k, "cursor_source"), _required(v, "cursor_value", limit=512)) for k, v in self.source_cursors))
        if len({key for key, _ in cursors}) != len(cursors):
            raise ValueError("duplicate_source_cursor")
        object.__setattr__(self, "source_cursors", cursors)
