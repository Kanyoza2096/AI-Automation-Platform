"""Realtime attention event feed tests: ordering, replay, gaps and isolation."""
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest

from services.operational_attention_contracts import CursorError, encode_cursor
from services.operational_attention_events import AttentionEventFeed


@dataclass
class Entry:
    event_id: str
    event_name: str
    payload: dict
    sequence_number: int
    published_at: datetime
    source_engine: str = "test"
    workspace_id: str | None = None


class FakeBus:
    def __init__(self, entries):
        self._event_store = list(entries)
        self._sequence_number = max((entry.sequence_number for entry in entries), default=0)


class ReplayOnlyBus:
    """A bus that exposes the public replay API but no private store."""

    def __init__(self, entries):
        self._entries = list(entries)

    def replay_events(self, from_sequence=0, event_names=None, limit=100):
        events = [entry for entry in self._entries if entry.sequence_number >= from_sequence]
        if event_names:
            events = [entry for entry in events if entry.event_name in event_names]
        return events[-limit:]


NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)


def _entry(event_id, name, workspace, sequence, **payload):
    return Entry(
        event_id=event_id,
        event_name=name,
        payload={"workspace_id": workspace, **payload},
        sequence_number=sequence,
        published_at=NOW,
        workspace_id=workspace,
    )


def test_events_are_returned_in_monotonic_sequence_order():
    bus = FakeBus(
        [
            _entry("e1", "action_outbox.created", "ws-1", 1, status="pending"),
            _entry("e2", "decision.approved", "ws-1", 2, status="approved"),
            _entry("e3", "director.task.approval_required", "ws-1", 3, status="approval_required"),
        ]
    )
    payload = AttentionEventFeed(bus, "ws-1").replay(limit=10)
    sequences = [event["sequence"] for event in payload["events"]]
    assert sequences == sorted(sequences)
    assert payload["state"] == "LIVE"
    assert payload["cursor"]["headSequence"] == 3


def test_cursor_replay_is_idempotent_and_advances():
    bus = FakeBus(
        [
            _entry("e1", "action_outbox.created", "ws-1", 1),
            _entry("e2", "action_outbox.updated", "ws-1", 2),
        ]
    )
    feed = AttentionEventFeed(bus, "ws-1")
    first = feed.replay(cursor=encode_cursor({"seq": 0}, "ws-1"), limit=1)
    assert [event["eventId"] for event in first["events"]] == ["e1"]
    cursor = first["cursor"]["next"]
    second = feed.replay(cursor=cursor, limit=10)
    assert [event["eventId"] for event in second["events"]] == ["e2"]
    again = feed.replay(cursor=cursor, limit=10)
    assert again["events"] == second["events"]


def test_gap_is_reported_when_cursor_predates_retained_window():
    bus = FakeBus([_entry("e5", "action_outbox.updated", "ws-1", 5)])
    payload = AttentionEventFeed(bus, "ws-1").replay(cursor=encode_cursor({"seq": 1}, "ws-1"))
    assert payload["replay"]["gap"] is True
    assert payload["replay"]["missedFrom"] == 2
    assert payload["replay"]["resumeFrom"] == 5
    assert payload["replay"]["replayAvailable"] is False


def test_stale_cursor_is_reanchored_to_head():
    bus = FakeBus([_entry("e3", "action_outbox.updated", "ws-1", 3)])
    payload = AttentionEventFeed(bus, "ws-1").replay(cursor=encode_cursor({"seq": 99}, "ws-1"))
    assert payload["replay"]["staleCursor"] is True
    assert payload["events"] == []
    assert payload["cursor"]["next"]
    assert payload["cursor"]["next"] != encode_cursor({"seq": 99}, "ws-1")


def test_duplicate_delivery_is_deduplicated():
    bus = FakeBus(
        [
            _entry("e1", "action_outbox.created", "ws-1", 1),
            _entry("e1", "action_outbox.created", "ws-1", 1),
            _entry("e2", "action_outbox.updated", "ws-1", 2),
        ]
    )
    payload = AttentionEventFeed(bus, "ws-1").replay(limit=10)
    ids = [event["eventId"] for event in payload["events"]]
    assert ids == ["e1", "e2"]
    assert payload["replay"]["duplicatesRemoved"] == 1


def test_tenant_isolation_excludes_other_workspaces_but_includes_platform():
    bus = FakeBus(
        [
            _entry("e1", "action_outbox.created", "ws-1", 1),
            _entry("e2", "action_outbox.created", "ws-2", 2),
            _entry("e3", "security.incident.created", "platform", 3),
            Entry("e4", "unbound.event", {}, 4, NOW, workspace_id=None),
        ]
    )
    payload = AttentionEventFeed(bus, "ws-1").replay(limit=10)
    ids = {event["eventId"] for event in payload["events"]}
    assert ids == {"e1", "e3"}
    scopes = {event["eventId"]: event["tenantScope"] for event in payload["events"]}
    assert scopes["e1"] == "workspace"
    assert scopes["e3"] == "platform"


def test_foreign_cursor_is_rejected():
    bus = FakeBus([_entry("e1", "action_outbox.created", "ws-1", 1)])
    with pytest.raises(CursorError):
        AttentionEventFeed(bus, "ws-1").replay(cursor=encode_cursor({"seq": 0}, "ws-2"))


def test_unavailable_bus_degrades_without_fabricating_events():
    payload = AttentionEventFeed(None, "ws-1").replay()
    assert payload["state"] == "UNKNOWN"
    assert payload["source"]["available"] is False
    assert payload["events"] == []


def test_event_types_include_transaction_lifecycle_and_source_changes():
    bus = FakeBus(
        [
            _entry("e1", "action_outbox.created", "ws-1", 1, status="pending"),
            _entry("e2", "some.random.source.updated", "ws-1", 2),
            _entry("e3", "security.incident.resolved", "ws-1", 3, status="resolved"),
        ]
    )
    payload = AttentionEventFeed(bus, "ws-1").replay(limit=10)
    types = {event["eventId"]: event["eventType"] for event in payload["events"]}
    assert types["e1"] == "attention.transaction.lifecycle"
    assert types["e2"] == "attention.source.changed"
    assert types["e3"] == "attention.item.resolved"


def test_payload_does_not_leak_secrets():
    bus = FakeBus(
        [
            _entry(
                "e1",
                "action_outbox.created",
                "ws-1",
                1,
                access_token="super-secret",
                token="secret-token",
                password="hunter2",
                status="pending",
            )
        ]
    )
    payload = AttentionEventFeed(bus, "ws-1").replay(limit=10)
    serialized = str(payload)
    assert "super-secret" not in serialized
    assert "secret-token" not in serialized
    assert "hunter2" not in serialized


def test_feed_uses_public_replay_when_private_store_is_absent():
    bus = ReplayOnlyBus(
        [
            _entry("e1", "action_outbox.created", "ws-1", 1, status="pending"),
            _entry("e2", "action_outbox.succeeded", "ws-1", 2, status="succeeded"),
        ]
    )
    payload = AttentionEventFeed(bus, "ws-1").replay(limit=10)
    assert payload["state"] == "LIVE"
    assert [event["eventId"] for event in payload["events"]] == ["e1", "e2"]
    assert payload["cursor"]["headSequence"] == 2
