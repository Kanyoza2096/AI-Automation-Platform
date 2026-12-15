"""Unified Director observability and evidence trail.

Every event carries a trace, correlation and mission/task scope, a causal
parent, and a redacted payload. Events are append-only, deduplicated and
bounded. Observability never grants authority.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Mapping, Sequence


EVENT_SCHEMA = "kdo.evidence-event.v1"
SENSITIVE_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "private_key",
    "credential",
    "session_key",
)
REDACTED = "[REDACTED]"
MAX_TEXT = 2000


class ObservabilityError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any, name: str, *, limit: int = 128) -> str:
    value = str(value or "").strip()
    if not value:
        raise ObservabilityError(f"{name}_required")
    if len(value) > limit:
        raise ObservabilityError(f"{name}_too_long")
    return value


def _sensitive(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in SENSITIVE_KEY_PARTS)


def redact(value: Any, *, depth: int = 0) -> Any:
    if depth > 6:
        return "[TRUNCATED]"
    if isinstance(value, Mapping):
        return {
            str(key)[:128]: REDACTED if _sensitive(str(key)) else redact(item, depth=depth + 1)
            for key, item in list(value.items())[:100]
        }
    if isinstance(value, (list, tuple)):
        return [redact(item, depth=depth + 1) for item in list(value)[:100]]
    if isinstance(value, str):
        return value[:MAX_TEXT]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:MAX_TEXT]


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    correlation_id: str
    workspace_id: str
    mission_id: str = ""
    task_id: str = ""
    actor_id: str = ""
    parent_event_id: str = ""

    def __post_init__(self) -> None:
        _text(self.trace_id, "trace_id", limit=128)
        _text(self.correlation_id, "correlation_id", limit=128)
        _text(self.workspace_id, "trace_workspace_id", limit=128)
        for name in ("mission_id", "task_id", "actor_id", "parent_event_id"):
            value = str(getattr(self, name) or "").strip()
            if len(value) > 128:
                raise ObservabilityError(f"trace_{name}_too_long")
            object.__setattr__(self, name, value)


@dataclass(frozen=True)
class EvidenceEvent:
    event_id: str
    event_type: str
    occurred_at: str
    context: TraceContext
    severity: str
    summary: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    evidence_refs: tuple[str, ...] = ()
    sequence: int = 0
    schema_version: str = EVENT_SCHEMA

    def __post_init__(self) -> None:
        _text(self.event_id, "event_id", limit=128)
        _text(self.event_type, "event_type", limit=128)
        _text(self.occurred_at, "event_occurred_at", limit=64)
        _text(self.summary, "event_summary", limit=500)
        if self.schema_version != EVENT_SCHEMA:
            raise ObservabilityError("unsupported_event_schema")
        if not isinstance(self.context, TraceContext):
            raise ObservabilityError("event_trace_context_required")
        if self.severity not in {"debug", "info", "warning", "error", "critical"}:
            raise ObservabilityError("event_severity_invalid")
        if not isinstance(self.payload, Mapping):
            raise ObservabilityError("event_payload_must_be_mapping")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_refs):
            raise ObservabilityError("event_evidence_refs_invalid")
        if isinstance(self.sequence, bool) or self.sequence < 0:
            raise ObservabilityError("event_sequence_invalid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "occurred_at": self.occurred_at,
            "trace_id": self.context.trace_id,
            "correlation_id": self.context.correlation_id,
            "workspace_id": self.context.workspace_id,
            "mission_id": self.context.mission_id,
            "task_id": self.context.task_id,
            "actor_id": self.context.actor_id,
            "parent_event_id": self.context.parent_event_id,
            "severity": self.severity,
            "summary": self.summary,
            "payload": redact(self.payload),
            "evidence_refs": list(self.evidence_refs),
            "sequence": self.sequence,
            "execution_authority_granted": False,
        }


class EvidenceTrail:
    def __init__(self, *, max_events: int = 5000) -> None:
        if isinstance(max_events, bool) or not isinstance(max_events, int) or max_events < 1:
            raise ObservabilityError("evidence_trail_capacity_invalid")
        self.max_events = max_events
        self._events: deque[EvidenceEvent] = deque()
        self._by_id: dict[str, EvidenceEvent] = {}
        self._sequence = 0

    def append(
        self,
        *,
        context: TraceContext,
        event_type: str,
        summary: str,
        severity: str = "info",
        payload: Mapping[str, Any] | None = None,
        evidence_refs: Sequence[str] = (),
        event_id: str = "",
    ) -> EvidenceEvent:
        if not isinstance(context, TraceContext):
            raise ObservabilityError("event_trace_context_required")
        existing = self._by_id.get(event_id) if event_id else None
        if existing is not None:
            return existing
        self._sequence += 1
        event = EvidenceEvent(
            event_id=event_id or "event:" + hashlib.sha256(
                f"{context.trace_id}:{context.correlation_id}:{event_type}:{self._sequence}".encode()
            ).hexdigest()[:32],
            event_type=event_type,
            occurred_at=_now(),
            context=context,
            severity=severity,
            summary=summary,
            payload=dict(payload or {}),
            evidence_refs=tuple(str(item) for item in evidence_refs if str(item).strip()),
            sequence=self._sequence,
        )
        if event.event_id in self._by_id:
            return self._by_id[event.event_id]
        self._events.append(event)
        self._by_id[event.event_id] = event
        while len(self._events) > self.max_events:
            oldest = self._events.popleft()
            self._by_id.pop(oldest.event_id, None)
        return event

    def by_trace(self, trace_id: str) -> tuple[EvidenceEvent, ...]:
        return tuple(event for event in self._events if event.context.trace_id == trace_id)

    def by_mission(self, workspace_id: str, mission_id: str) -> tuple[EvidenceEvent, ...]:
        return tuple(
            event
            for event in self._events
            if event.context.workspace_id == workspace_id
            and event.context.mission_id == mission_id
        )

    def get(self, event_id: str) -> EvidenceEvent | None:
        return self._by_id.get(event_id)

    def to_dicts(self) -> list[dict[str, Any]]:
        return [event.to_dict() for event in self._events]


__all__ = [
    "EVENT_SCHEMA",
    "EvidenceEvent",
    "EvidenceTrail",
    "ObservabilityError",
    "REDACTED",
    "SENSITIVE_KEY_PARTS",
    "TraceContext",
    "redact",
]
