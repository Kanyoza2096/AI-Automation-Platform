from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director.orchestration.mission_health import MissionHealthAssessment


class FakeMissionRuntime:
    def __init__(self):
        self.snapshot = SimpleNamespace(
            mission_id="mission-1",
            scope_type="workspace",
            workspace_id="workspace-1",
            version=7,
            status="executing",
            phase="execution",
            task_ids=("task-1",),
            state_snapshot={
                "task_assignments": {
                    "task-1": {"engine_id": "research", "status": "running"}
                },
                "engine_progress": {"task-1": {"percent": 50}},
                "task_reconciliations": {"task-1": "held"},
                "agents": {"agent-1": {"status": "running", "task_id": "task-1"}},
                "task_results": {
                    "task-1": {
                        "agent_contributions": [
                            {"agent_id": "agent-1", "summary": "Advisory evidence."}
                        ]
                    }
                },
                "evidence_refs": ["evidence-1"],
                "pending_questions": {"q-1": {"status": "pending"}},
                "reconciled_questions": [],
                "unresolved_disagreements": [],
                "budget": {"tokens_used": 100, "max_tokens": 1000},
            },
        )
        self.events = [{"event_id": "e1", "event_type": "agent.spawned"}]
        self.health = MissionHealthAssessment(
            classification="HEALTHY",
            mission_id="mission-1",
            scope_type="workspace",
            workspace_id="workspace-1",
            mission_version=7,
            reason_codes=("all_tasks_verified_with_complete_scoped_evidence",),
            evidence_event_ids=("e1",),
            task_counts=(("verified", 1),),
        )
        self.health_error = None
        self.snapshot_error = None
        self.calls = []

    async def load_snapshot(self, **kwargs):
        self.calls.append(("load_snapshot", kwargs))
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return self.snapshot

    async def timeline(self, **kwargs):
        self.calls.append(("timeline", kwargs))
        return self.events

    async def assess_mission_health(self, **kwargs):
        self.calls.append(("assess_mission_health", kwargs))
        if self.health_error is not None:
            raise self.health_error
        return self.health


def _build_app(monkeypatch, *, platform_role=None):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="workspace-1",
            principal_id="trusted-user-123",
            role="owner",
            species_privileges=False,
            platform_role=platform_role,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    runtime = FakeMissionRuntime()
    app.state.director_mission_runtime = runtime
    return app, runtime


def test_mission_control_projection_consolidates_read_only_state(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/control?limit=10",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["mission_id"] == "mission-1"
    assert payload["workspace_id"] == "workspace-1"
    assert payload["mission_version"] == 7
    assert payload["mission_status"] == "executing"
    assert payload["mission_phase"] == "execution"
    assert payload["task_assignments"]["task-1"]["status"] == "running"
    assert payload["agents"]["agent-1"]["task_id"] == "task-1"
    assert (
        payload["task_results"]["task-1"]["agent_contributions"][0]["agent_id"]
        == "agent-1"
    )
    assert payload["swarm"]["agent_count"] == 1
    assert payload["swarm"]["contribution_count"] == 1
    assert payload["swarm"]["advisory_only"] is True
    assert payload["swarm"]["execution_authority_granted"] is False
    assert payload["collaboration"]["authority"] == "none"
    assert payload["collaboration"]["side_effect_class"] == "advisory_only"
    assert payload["recovery"]["authority"] == "none"
    assert payload["recovery"]["partial_result"]["classification"] == "blocked"
    assert payload["recovery"]["automatic_retry_permitted"] is False
    assert payload["evidence_refs"] == ["evidence-1"]
    assert payload["pending_questions"]["q-1"]["status"] == "pending"
    assert payload["budget"]["tokens_used"] == 100
    assert payload["health"]["classification"] == "HEALTHY"
    assert payload["objective"]["status"] == "unavailable"
    assert payload["objective"]["reason"] == "mission_plan_not_recorded"
    assert payload["task_graph"]["node_count"] == 1
    assert payload["task_graph"]["nodes"][0]["engine_id"] == "research"
    assert payload["task_graph"]["nodes"][0]["progress"]["percent"] == 50.0
    assert payload["consultations"]["engine_count"] == 1
    assert payload["consultations"]["engines"][0]["engine_id"] == "research"
    assert payload["recommendation"]["status"] == "unavailable"
    assert payload["recovery_history"]["count"] == 0
    assert payload["admission"]["recommendation_is_not_admission"] is True
    assert payload["admission"]["execution_authority_granted"] is False
    assert payload["events"] == [{"event_id": "e1", "event_type": "agent.spawned"}]
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False
    assert (
        "timeline",
        {"mission_id": "mission-1", "workspace_id": "workspace-1", "limit": 10},
    ) in runtime.calls
    assert any(
        name == "assess_mission_health"
        and kwargs["workspace_id"] == "workspace-1"
        and kwargs["expected_version"] == 7
        and kwargs["stale_after_seconds"] == 300.0
        for name, kwargs in runtime.calls
    )


def test_mission_control_projects_objective_and_consolidated_recommendation(monkeypatch):
    from services.director.core import Director

    async def fake_load_strategic_plan(self, plan_id):
        return {
            "plan_id": plan_id,
            "summary": "Plan summary",
            "revision_version": 2,
            "objective": {
                "description": "Mission objective",
                "success_criteria": ["criterion"],
                "constraints": ["constraint"],
            },
        }

    monkeypatch.setattr(Director, "load_strategic_plan", fake_load_strategic_plan)
    app, runtime = _build_app(monkeypatch)
    runtime.snapshot.plan_id = "plan-1"
    runtime.snapshot.state_snapshot["agents"]["agent-1"]["contribution"] = {
        "recommendations": ["Recommend A."],
        "recorded_at": "2026-12-05T10:00:00Z",
        "confidence": 0.9,
    }

    response = TestClient(app).get(
        "/missions/mission-1/control",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["plan_id"] == "plan-1"
    assert payload["objective"]["status"] == "available"
    assert payload["objective"]["description"] == "Mission objective"
    assert payload["objective"]["success_criteria"] == ["criterion"]
    assert payload["recommendation"]["status"] == "available"
    assert payload["recommendation"]["count"] == 1
    assert payload["recommendation"]["items"][0]["recommendation"] == "Recommend A."
    assert payload["recommendation"]["advisory_only"] is True
    assert payload["recommendation"]["execution_authority_granted"] is False
    assert payload["admission"]["recommendation_is_not_admission"] is True


def test_mission_control_degrades_health_without_failing(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    runtime.health_error = RuntimeError("supabase unavailable")

    response = TestClient(app).get(
        "/missions/mission-1/control",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["health"]["classification"] == "UNESTABLISHED"
    assert payload["health"]["reason_codes"] == ["health_projection_unavailable"]
    assert payload["health"]["execution_authority_granted"] is False
    assert payload["mission_status"] == "executing"


def test_mission_control_rejects_invalid_limit(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/control?limit=0",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 422
    assert runtime.calls == []


def test_mission_control_returns_503_when_snapshot_unavailable(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    runtime.snapshot_error = RuntimeError("store unavailable")

    response = TestClient(app).get(
        "/missions/mission-1/control",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Mission control is temporarily unavailable"


def test_platform_incident_index_requires_platform_authority_and_uses_admission_ledger(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    class Store:
        async def list_platform_incident_missions(self, *, limit, offset):
            assert (limit, offset) == (2, 0)
            return {
                "incidents": [{"mission_id": "incident-mission-a", "incident_id": "incident-a"}],
                "limit": limit, "offset": offset, "has_more": False, "next_offset": None,
                "read_only": True, "execution_authority_granted": False,
            }
    runtime.store = Store()
    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-user-session"}

    denied = client.get("/platform/incidents?limit=2", headers=headers)
    assert denied.status_code == 403

    app, runtime = _build_app(monkeypatch, platform_role="super_admin")
    runtime.store = Store()
    allowed = TestClient(app).get("/platform/incidents?limit=2", headers=headers)
    assert allowed.status_code == 200
    assert allowed.json()["incidents"][0]["mission_id"] == "incident-mission-a"
    assert allowed.json()["execution_authority_granted"] is False


def test_platform_incident_control_projects_only_platform_incident_and_is_read_only(monkeypatch):
    app, runtime = _build_app(monkeypatch, platform_role="super_admin")
    runtime.snapshot.state_snapshot.update({
        "mission_type": "platform_incident_investigation",
        "incident": {
            "incident_id": "incident-a",
            "engine": "synthetic_probe",
            "source": "kdo_controlled_test",
            "message": "Controlled test only.",
        },
        "task_ids": ["task-incident-a"],
        "investigation": {"execution_authority": "none", "automatic_remediation_allowed": False},
        "agents": {
            "agent-a": {
                "engine_id": "meta_engine",
                "role": "platform-health-investigator",
                "status": "completed",
                "contribution": {
                    "status": "completed",
                    "summary": "Platform snapshot is degraded.",
                    "findings": ["One engine is degraded."],
                    "recommendations": ["Inspect the job service."],
                    "limitations": ["Snapshot only; no independent probe."],
                    "confidence": 0.6,
                    "evidence": ["meta_engine:snapshot:one"],
                    "recorded_at": "2026-12-15T14:49:18Z",
                },
            }
        },
    })
    runtime.events = [{
        "event_id": "event-a",
        "event_type": "mission.partial",
        "actor_type": "director",
        "sequence_number": 8,
        "created_at": "2026-12-15T14:49:42Z",
        "payload": {"reason": "Platform is degraded; inspect job service."},
    }]

    class Store:
        async def list_events(self, *, mission_id, scope_type, workspace_id, limit):
            assert (mission_id, scope_type, workspace_id, limit) == (
                "mission-1", "platform", None, 100
            )
            return runtime.events

    runtime.store = Store()
    response = TestClient(app).get(
        "/platform/incidents/mission-1/control",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["scope_type"] == "platform"
    assert payload["mission_type"] == "platform_incident_investigation"
    assert payload["incident"]["incident_id"] == "incident-a"
    assert payload["specialists"][0]["summary"] == "Platform snapshot is degraded."
    assert payload["specialists"][0]["confidence"] == 0.6
    assert payload["specialists"][0]["limitations"] == ["Snapshot only; no independent probe."]
    assert payload["specialists"][0]["evidence"] == ["meta_engine:snapshot:one"]
    assert payload["final_advisory_decision"] == "Platform is degraded; inspect job service."
    assert payload["investigation"]["execution_authority"] == "none"
    assert payload["investigation"]["automatic_remediation_allowed"] is False
    assert payload["execution_authority_granted"] is False
    assert payload["automatic_retry_permitted"] is False


def test_platform_incident_control_hides_non_incident_platform_missions(monkeypatch):
    app, runtime = _build_app(monkeypatch, platform_role="super_admin")
    runtime.snapshot.state_snapshot["mission_type"] = "ordinary_platform_mission"
    runtime.store = SimpleNamespace(list_events=None)
    response = TestClient(app).get(
        "/platform/incidents/mission-1/control",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 404

