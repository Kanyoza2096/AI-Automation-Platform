import pytest

from services.director.incident_response import normalize_engine_alert


def _payload(**updates):
    value = {
        "status": "critical",
        "engine": "job_service",
        "message": "Job service degraded: database timeout",
    }
    value.update(updates)
    return value


def test_incident_identity_is_stable_for_event_replay_and_coalesces_same_window():
    first = normalize_engine_alert(
        payload=_payload(), event_id="event-1", source="health_monitor",
        created_at="2026-12-15T12:01:00Z",
    )
    replay = normalize_engine_alert(
        payload=_payload(), event_id="event-1", source="health_monitor",
        created_at="2026-12-15T12:01:00Z",
    )
    duplicate = normalize_engine_alert(
        payload=_payload(), event_id="event-2", source="health_monitor",
        created_at="2026-12-15T12:05:00Z",
    )
    later = normalize_engine_alert(
        payload=_payload(), event_id="event-3", source="health_monitor",
        created_at="2026-12-15T12:11:00Z",
    )
    assert first["mission_id"] == replay["mission_id"] == duplicate["mission_id"]
    assert first["idempotency_key"] == duplicate["idempotency_key"]
    assert later["mission_id"] != first["mission_id"]


def test_incident_identity_uses_explicit_incident_id_across_time_buckets():
    first = normalize_engine_alert(
        payload=_payload(incident_id="inc-123"), event_id="event-1",
        source="meta_engine", created_at="2026-12-15T12:01:00Z",
    )
    replay = normalize_engine_alert(
        payload=_payload(incident_id="inc-123"), event_id="event-2",
        source="meta_engine", created_at="2026-12-15T14:01:00Z",
    )
    assert first["mission_id"] == replay["mission_id"]


@pytest.mark.parametrize("payload", [
    None,
    {},
    {"status": "degraded", "engine": "api", "message": "down"},
    {"status": "critical", "engine": "../admin", "message": "down"},
    {"status": "critical", "engine": "api", "message": ""},
    {"status": "critical", "engine": "api", "message": "x" * 501},
])
def test_malformed_or_unsafe_alerts_are_rejected(payload):
    with pytest.raises(ValueError):
        normalize_engine_alert(
            payload=payload, event_id="event-1", source="health_monitor"
        )


def test_untrusted_workspace_and_tenant_fields_are_never_adopted():
    incident = normalize_engine_alert(
        payload=_payload(workspace_id="attacker-workspace", tenant_id="attacker-tenant"),
        event_id="event-1", source="health_monitor",
    )
    assert "workspace_id" not in incident
    assert "tenant_id" not in incident
    assert incident["engine"] == "job_service"


def test_missing_event_identity_is_rejected():
    with pytest.raises(ValueError, match="event_id_required"):
        normalize_engine_alert(
            payload=_payload(), event_id=None, source="health_monitor"
        )


def test_job_diagnostics_are_selected_only_for_allowlisted_job_incidents():
    from services.director.incident_response import _job_diagnostic_inputs

    assert _job_diagnostic_inputs({
        "failure_category": "provider_availability",
        "job_ids": ["job-1", "job-2"],
    }, "job_service") == {
        "failure_category": "provider_availability",
        "job_ids": ["job-1", "job-2"],
    }
    assert _job_diagnostic_inputs({
        "failure_category": "provider_availability",
        "job_ids": ["job-1"],
    }, "untrusted_engine") is None
    assert _job_diagnostic_inputs({
        "failure_category": "arbitrary_action",
        "job_ids": ["job-1"],
    }, "job_service") is None
    assert _job_diagnostic_inputs({
        "failure_category": "provider_availability",
        "job_ids": ["job-1"] * 21,
    }, "job_service") is None
