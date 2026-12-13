"""WP-10 observability and evidence trail tests."""
from __future__ import annotations

import pytest

from services.director.observability import (
    EvidenceTrail,
    ObservabilityError,
    REDACTED,
    TraceContext,
    redact,
)


def _context(**overrides):
    values = {
        "trace_id": "trace-1",
        "correlation_id": "corr-1",
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "task_id": "task-1",
        "actor_id": "operator-1",
    }
    values.update(overrides)
    return TraceContext(**values)


def test_trace_context_requires_scope():
    with pytest.raises(ObservabilityError, match="trace_id_required"):
        _context(trace_id="")
    with pytest.raises(ObservabilityError, match="trace_workspace_id_required"):
        _context(workspace_id="")


def test_event_preserves_correlation_and_causal_parent():
    trail = EvidenceTrail()
    parent = trail.append(
        context=_context(),
        event_type="task.started",
        summary="Task started",
    )
    child = trail.append(
        context=_context(parent_event_id=parent.event_id),
        event_type="task.completed",
        summary="Task completed",
    )

    assert child.context.correlation_id == parent.context.correlation_id
    assert child.context.parent_event_id == parent.event_id
    assert child.to_dict()["execution_authority_granted"] is False


def test_payload_is_redacted_recursively():
    trail = EvidenceTrail()
    event = trail.append(
        context=_context(),
        event_type="provider.call",
        summary="Provider call",
        payload={
            "provider": "crm",
            "api_key": "sk-live-secret",
            "nested": {"authorization": "Bearer token", "value": 3},
            "items": [{"password": "hunter2"}],
        },
    )

    payload = event.to_dict()["payload"]
    assert payload["provider"] == "crm"
    assert payload["api_key"] == REDACTED
    assert payload["nested"]["authorization"] == REDACTED
    assert payload["items"][0]["password"] == REDACTED


def test_redact_handles_depth_and_non_json_values():
    class Opaque:
        def __str__(self):
            return "opaque"

    assert redact({"value": Opaque()})["value"] == "opaque"


def test_event_id_is_idempotent():
    trail = EvidenceTrail()
    first = trail.append(
        context=_context(),
        event_type="task.progress",
        summary="Progress",
        event_id="fixed-event",
    )
    second = trail.append(
        context=_context(),
        event_type="task.progress",
        summary="Different summary",
        event_id="fixed-event",
    )

    assert first == second
    assert len(trail.by_trace("trace-1")) == 1


def test_queries_are_tenant_and_mission_scoped():
    trail = EvidenceTrail()
    trail.append(context=_context(), event_type="a", summary="a")
    trail.append(
        context=_context(workspace_id="ws-2"),
        event_type="b",
        summary="b",
    )

    assert len(trail.by_mission("ws-1", "mission-1")) == 1
    assert len(trail.by_mission("ws-2", "mission-1")) == 1
    assert trail.by_mission("ws-1", "other") == ()


def test_trail_is_bounded():
    trail = EvidenceTrail(max_events=2)
    first = trail.append(context=_context(), event_type="a", summary="a")
    trail.append(context=_context(), event_type="b", summary="b")
    trail.append(context=_context(), event_type="c", summary="c")

    assert trail.get(first.event_id) is None
    assert len(trail.to_dicts()) == 2


@pytest.mark.parametrize("severity", ["debug", "info", "warning", "error", "critical"])
def test_severity_is_typed(severity):
    trail = EvidenceTrail()
    event = trail.append(
        context=_context(),
        event_type="test",
        summary="test",
        severity=severity,
    )
    assert event.severity == severity
