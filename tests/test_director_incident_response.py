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


@pytest.mark.asyncio
async def test_platform_incident_admission_uses_its_own_rpc_and_contract():
    from services.director.orchestration.store import MissionRuntimeStore

    class Response:
        data = [{
            "mission_id": "mission-incident-1",
            "task_ids": ["task-incident-1"],
            "replayed": False,
        }]

    class Query:
        def __init__(self, owner, name, params):
            self.owner = owner
            self.name = name
            self.params = params

        def execute(self):
            self.owner.calls.append((self.name, self.params))
            return Response()

    class Supabase:
        def __init__(self):
            self.calls = []

        def rpc(self, name, params):
            return Query(self, name, params)

    class Store:
        def __init__(self):
            self.supabase = Supabase()

        async def _execute_with_retry(self, operation, fn):
            return fn()

    store = Store()
    runtime_store = MissionRuntimeStore(store)
    result = await runtime_store.admit_platform_incident_mission(
        idempotency_key="platform-incident:test",
        mission_id="mission-incident-1",
        request_fingerprint="a" * 64,
        correlation_id="incident-test",
        incident={
            "incident_id": "incident-1",
            "engine": "synthetic_probe",
            "source": "test",
            "message": "controlled smoke test",
        },
        tasks=[{
            "id": "task-incident-1",
            "workspace_id": None,
            "scope_type": "platform",
            "status": "approval_required",
            "payload": {
                "id": "task-incident-1",
                "mission_id": "mission-incident-1",
                "scope_type": "platform",
                "workspace_id": None,
                "status": "approval_required",
            },
        }],
    )
    assert result["mission_id"] == "mission-incident-1"
    assert store.supabase.calls[0][0] == "stage_director_platform_incident_mission"
    assert store.supabase.calls[0][1]["p_incident"]["incident_id"] == "incident-1"


@pytest.mark.asyncio
async def test_job_diagnostics_adapter_is_read_only_and_filters_to_requested_jobs():
    from services.director.orchestration.automation_job_diagnostics_adapter import (
        AutomationJobDiagnosticsMissionAdapter,
    )
    from services.director.orchestration.contracts import MissionTaskContext

    class ReadOnlyStats:
        def get_failure_intelligence(self, *, limit):
            assert limit == 500
            return {
                "status": "available",
                "categories": {
                    "provider_availability": {
                        "count": 2,
                        "job_ids": ["job-safe-1", "job-other"],
                        "failure_samples": [
                            {"job_id": "job-safe-1", "last_error_code": "provider_timeout"}
                        ],
                        "recovery_proposals": [{"job_id": "job-safe-1"}],
                    }
                },
            }

    adapter = AutomationJobDiagnosticsMissionAdapter(job_stats_service=ReadOnlyStats())
    context = MissionTaskContext(
        task_id="task-job-diagnostic",
        mission_id="mission-job-diagnostic",
        workspace_id=None,
        capability="automation.jobs.diagnose",
        objective="Diagnose a bounded synthetic provider failure cohort.",
        inputs={
            "failure_category": "provider_availability",
            "job_ids": ["job-safe-1"],
        },
        correlation_id="incident-job-diagnostic",
        scope_type="platform",
    )
    contribution = await adapter.invoke(context)
    assert contribution.status == "completed"
    assert contribution.authority == "none"
    assert contribution.side_effect_class == "read_only"
    assert contribution.source_metadata["inspected_job_ids"] == ["job-safe-1"]
    assert contribution.source_metadata["automatic_retry"] is False
    assert contribution.source_metadata["publication_replay_allowed"] is False


def test_warning_requires_internal_sustained_degradation_qualification():
    with pytest.raises(ValueError, match="critical_or_qualified"):
        normalize_engine_alert(
            payload=_payload(status="warning"), event_id="warning-1",
            source="health_monitor",
        )
    incident = normalize_engine_alert(
        payload=_payload(status="warning"), event_id="warning-1",
        source="health_monitor", allow_sustained_warning=True,
    )
    assert incident["engine"] == "job_service"
