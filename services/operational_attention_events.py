"""Realtime operational-attention event feed over the unified event bus.

The unified bus already provides a monotonic ``sequence_number`` per process
and ``replay_events(from_sequence=...)``. This module projects those durable-in-
memory entries into an attention event envelope with:

* an opaque, workspace-bound cursor;
* safe resume/replay (gap detection when the cursor predates the retained
  window, stale-cursor reset when it is ahead of the head);
* duplicate suppression by ``event_id``;
* strict tenant isolation (workspace + platform-scope only);
* honest degradation when the bus is unavailable.

It does not publish events, mutate source state or grant authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from services.operational_attention_contracts import (
    AttentionEvent,
    AttentionEventType,
    AttentionKind,
    CursorError,
    READ_ONLY_AUTHORITY_NOTE,
    TenantScope,
    decode_cursor,
    encode_cursor,
    iso,
    parse_timestamp,
    utc_now,
)


FEED_SCHEMA = "OperationalAttentionEventFeed/v1"
FEED_CONTRACT_VERSION = "1.0"
TRANSPORT_NAME = "unified_event_bus"

_PLATFORM_WORKSPACE = "platform"

# Event-name fragments that identify attention-relevant source changes.
_RAISED_HINTS = ("created", "raised", "opened", "enqueued", "pending", "requested")
_RESOLVED_HINTS = ("resolved", "completed", "succeeded", "cancelled", "closed", "verified", "cleared")
_DEGRADED_HINTS = ("degraded", "failed", "failure", "offline", "unavailable", "stale")
_RECOVERED_HINTS = ("recovered", "restored", "healthy", "available", "recovered")
_TRANSACTION_HINTS = ("action_outbox", "decision", "director.task", "director_task", "mission", "approval")

_KIND_HINTS = {
    AttentionKind.COMMAND_APPROVAL.value: ("decision", "approval", "action_intent"),
    AttentionKind.COMMAND_EXECUTION.value: ("action_outbox", "execution", "action_kernel"),
    AttentionKind.COMMAND_RECONCILIATION.value: ("reconciliation", "reconcile"),
    AttentionKind.DIRECTOR_TASK.value: ("director.task", "director_task"),
    AttentionKind.DIRECTOR_ALERT.value: ("director.alert", "director_alert"),
    AttentionKind.META_INCIDENT.value: ("meta.incident", "incident"),
    AttentionKind.OUTBOX_RECONCILIATION.value: ("outbox", "reconciliation"),
    AttentionKind.GUARDIAN_SECURITY_ISSUE.value: ("security.", "guardian", "finding", "alert"),
    AttentionKind.SITUATION_EVIDENCE_GAP.value: ("situation", "evidence"),
    AttentionKind.DIRECTOR_RECOMMENDATION.value: ("recommendation", "advisory"),
}

_SAFE_PAYLOAD_KEYS = (
    "workspace_id",
    "status",
    "summary",
    "message",
    "reason",
    "error",
    "action_type",
    "risk_level",
    "decision_id",
    "intent_id",
    "execution_id",
    "task_id",
    "mission_id",
    "item_id",
    "itemId",
    "event_id",
    "correlation_id",
    "severity",
    "level",
    "kind",
    "source",
    "approved",
    "attempts",
)


def _entry_attr(entry: Any, name: str, default: Any = None) -> Any:
    if isinstance(entry, Mapping):
        return entry.get(name, default)
    return getattr(entry, name, default)


def _entry_payload(entry: Any) -> Mapping[str, Any]:
    payload = _entry_attr(entry, "payload", {})
    return payload if isinstance(payload, Mapping) else {}


def _entry_workspace(entry: Any) -> str | None:
    workspace = _entry_attr(entry, "workspace_id")
    if workspace:
        return str(workspace)
    payload = _entry_payload(entry)
    candidate = payload.get("workspace_id")
    if not candidate and isinstance(payload.get("_nerve"), Mapping):
        candidate = payload["_nerve"].get("workspace_id")
    return str(candidate) if candidate else None


def _entry_sequence(entry: Any) -> int:
    try:
        return int(_entry_attr(entry, "sequence_number", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _entry_event_id(entry: Any) -> str:
    event_id = _entry_attr(entry, "event_id")
    return str(event_id) if event_id else ""


def _entry_event_name(entry: Any) -> str:
    return str(_entry_attr(entry, "event_name") or _entry_attr(entry, "event_type") or "unknown")


def _entry_occurred_at(entry: Any) -> str | None:
    published = _entry_attr(entry, "published_at")
    parsed = parse_timestamp(published)
    return iso(parsed)


def _safe_payload(entry: Any) -> dict[str, Any]:
    payload = _entry_payload(entry)
    safe: dict[str, Any] = {}
    for key in _SAFE_PAYLOAD_KEYS:
        if key in payload:
            value = payload[key]
            if isinstance(value, str):
                safe[key] = value[:300]
            elif isinstance(value, (int, float, bool, type(None))):
                safe[key] = value
    return safe


def _classify_kind(event_name: str, payload: Mapping[str, Any]) -> str | None:
    explicit = payload.get("attention_kind") or payload.get("kind")
    if explicit and str(explicit) in {kind.value for kind in AttentionKind}:
        return str(explicit)
    lowered = event_name.lower()
    for kind, hints in _KIND_HINTS.items():
        if any(hint in lowered for hint in hints):
            return kind
    return None


def _classify_event_type(event_name: str, payload: Mapping[str, Any]) -> str:
    lowered = event_name.lower()
    status = str(payload.get("status") or "").lower()
    if any(hint in lowered for hint in _RESOLVED_HINTS) or status in {
        "resolved", "succeeded", "cancelled", "closed", "completed", "verified",
    }:
        return AttentionEventType.RESOLVED.value
    if any(hint in lowered for hint in _DEGRADED_HINTS) or status in {
        "failed", "degraded", "offline", "unavailable", "reconciliation_required",
    }:
        return AttentionEventType.SOURCE_DEGRADED.value
    if any(hint in lowered for hint in _RECOVERED_HINTS) or status in {"recovered", "healthy"}:
        return AttentionEventType.SOURCE_RECOVERED.value
    if any(hint in lowered for hint in _TRANSACTION_HINTS):
        return AttentionEventType.TRANSACTION_LIFECYCLE.value
    if any(hint in lowered for hint in _RAISED_HINTS):
        return AttentionEventType.RAISED.value
    return AttentionEventType.SOURCE_CHANGED.value


def _project_event(entry: Any) -> AttentionEvent | None:
    sequence = _entry_sequence(entry)
    event_id = _entry_event_id(entry)
    if not event_id:
        return None
    workspace = _entry_workspace(entry)
    if not workspace:
        # Never surface an unbound event to a workspace feed.
        return None
    event_name = _entry_event_name(entry)
    payload = _safe_payload(entry)
    item_id = payload.get("item_id") or payload.get("itemId")
    tenant_scope = (
        TenantScope.PLATFORM.value if workspace == _PLATFORM_WORKSPACE else TenantScope.WORKSPACE.value
    )
    return AttentionEvent(
        event_id=event_id,
        sequence=sequence,
        workspace_id=workspace,
        tenant_scope=tenant_scope,
        event_type=_classify_event_type(event_name, payload),
        kind=_classify_kind(event_name, payload),
        item_id=str(item_id) if item_id else None,
        occurred_at=_entry_occurred_at(entry),
        payload={
            "eventName": event_name,
            "source": str(_entry_attr(entry, "source_engine") or "unknown"),
            **payload,
        },
    )


@dataclass
class AttentionEventFeed:
    """Cursor/replay projection over a unified event bus instance."""

    bus: Any
    workspace_id: str

    def __post_init__(self) -> None:
        self.workspace_id = str(self.workspace_id or "").strip()
        if not self.workspace_id:
            raise ValueError("workspace_id is required")

    def _entries(self) -> list[Any]:
        store = getattr(self.bus, "_event_store", None) if self.bus is not None else None
        if store is not None:
            try:
                return list(store)
            except TypeError:
                pass
        replay = getattr(self.bus, "replay_events", None) if self.bus is not None else None
        if callable(replay):
            try:
                return list(replay(from_sequence=0, limit=100000))
            except TypeError:
                try:
                    return list(replay(0, None, 100000))
                except Exception:
                    return []
            except Exception:
                return []
        return []

    def _bounds(self, entries: list[Any]) -> tuple[int, int]:
        if entries:
            sequences = [_entry_sequence(entry) for entry in entries]
            oldest = min(sequences)
            head = max(max(sequences), int(getattr(self.bus, "_sequence_number", 0) or 0))
            return oldest, head
        head = int(getattr(self.bus, "_sequence_number", 0) or 0) if self.bus is not None else 0
        return head + 1, head

    def _visible(self, entries: Iterable[Any]) -> list[Any]:
        visible: list[Any] = []
        for entry in entries:
            workspace = _entry_workspace(entry)
            if workspace == self.workspace_id or workspace == _PLATFORM_WORKSPACE:
                visible.append(entry)
        return visible

    def replay(self, *, cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
        bounded = max(1, min(int(limit), 500))
        generated_at = iso(utc_now())
        base = {
            "schema": FEED_SCHEMA,
            "contractVersion": FEED_CONTRACT_VERSION,
            "generatedAt": generated_at,
            "workspaceId": self.workspace_id,
            "authority": {
                "readOnly": True,
                "actionAuthorityGranted": False,
                "note": READ_ONLY_AUTHORITY_NOTE,
            },
        }

        if self.bus is None:
            return {
                **base,
                "state": "UNKNOWN",
                "source": {
                    "transport": TRANSPORT_NAME,
                    "available": False,
                    "error": "event_bus_unavailable",
                },
                "cursor": {"requested": cursor, "next": None, "headSequence": None, "oldestSequence": None},
                "replay": {
                    "fromSequence": None,
                    "toSequence": None,
                    "gap": False,
                    "missedFrom": None,
                    "resumeFrom": None,
                    "staleCursor": False,
                    "duplicatesRemoved": 0,
                    "replayAvailable": False,
                },
                "events": [],
            }

        entries = self._entries()
        oldest, head = self._bounds(entries)
        visible = self._visible(entries)
        visible.sort(key=_entry_sequence)

        requested_sequence: int | None = None
        stale_cursor = False
        gap = False
        missed_from: int | None = None
        resume_from: int | None = None

        if cursor:
            payload = decode_cursor(cursor, self.workspace_id)
            raw = payload.get("seq")
            try:
                requested_sequence = int(raw)
            except (TypeError, ValueError) as exc:
                raise CursorError("cursor is malformed") from exc
            if requested_sequence > head:
                stale_cursor = True
                selected = []
            elif requested_sequence < oldest - 1:
                gap = True
                missed_from = requested_sequence + 1
                resume_from = oldest
                selected = [entry for entry in visible if _entry_sequence(entry) >= oldest]
            else:
                selected = [entry for entry in visible if _entry_sequence(entry) > requested_sequence]
        else:
            selected = visible[-bounded:]

        # Deduplicate by event_id, keeping the highest sequence.
        deduped: dict[str, Any] = {}
        duplicates = 0
        for entry in selected:
            event_id = _entry_event_id(entry)
            if not event_id:
                continue
            existing = deduped.get(event_id)
            if existing is not None:
                duplicates += 1
                if _entry_sequence(entry) <= _entry_sequence(existing):
                    continue
            deduped[event_id] = entry
        ordered = sorted(deduped.values(), key=_entry_sequence)[:bounded]

        events = [event for event in (_project_event(entry) for entry in ordered) if event is not None]
        if events:
            from_sequence: int | None = events[0].sequence
            to_sequence: int | None = events[-1].sequence
            next_sequence: int | None = to_sequence
        elif stale_cursor:
            # Re-anchor a cursor that is ahead of this process head; never echo
            # the stale value back as the next cursor.
            from_sequence = head
            to_sequence = head
            next_sequence = head
        elif requested_sequence is not None:
            from_sequence = requested_sequence
            to_sequence = requested_sequence
            next_sequence = requested_sequence
        else:
            from_sequence = head
            to_sequence = head
            next_sequence = head
        next_cursor = (
            encode_cursor({"seq": int(next_sequence)}, self.workspace_id)
            if next_sequence is not None
            else None
        )

        return {
            **base,
            "state": "LIVE",
            "source": {
                "transport": TRANSPORT_NAME,
                "available": True,
                "error": None,
                "retainedFromSequence": oldest,
                "headSequence": head,
            },
            "cursor": {
                "requested": cursor,
                "next": next_cursor,
                "headSequence": head,
                "oldestSequence": oldest,
            },
            "replay": {
                "fromSequence": from_sequence,
                "toSequence": to_sequence,
                "gap": gap,
                "missedFrom": missed_from,
                "resumeFrom": resume_from,
                "staleCursor": stale_cursor,
                "duplicatesRemoved": duplicates,
                "replayAvailable": not gap,
            },
            "events": [event.as_dict() for event in events],
        }


__all__ = [
    "FEED_SCHEMA",
    "FEED_CONTRACT_VERSION",
    "TRANSPORT_NAME",
    "AttentionEventFeed",
]
