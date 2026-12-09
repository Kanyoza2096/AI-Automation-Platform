"""WP10 — Mission Control truthful projection proof.

Read-only local API tests. No worker, provider, database or production data is
used.
"""
from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director.orchestration.mission_health import MissionHealthAssessment


class WP10MissionRuntime:
    def __init__(self) -> None:
        self.snapshot = SimpleNamespace(
            mission_id="mission-1",
            scope_type="workspace",
            workspace_id="workspace-1",
            version=7,
            status="executing",
            phase="execution",
            plan_id=None,
            task_ids=("task-1", "task-2"),
            state_snapshot={
                "task_assignments": {
                    "task-1": {"engine_id": "research", "status": "running"},
                    "task-2": {"engine_id": "research", "status": "approval_required"},
                },
                "engine_progress": {"task-1": {"percent": 50}},
                "task_reconciliations": {"task-1": "held"},
                "agents": {
                    "agent-1": {
                        "status": "running",
                        "task_id": "task-1",
                        "engine_id": "research",
                        "capability": "research.analyze",
                        "contribution": {
                            "status": "completed",
                            "summary": "Advisory evidence.",
                            "recorded_at": "2026-12-07T10:00:00Z",
                        },
                    }
                },
                "task_results": {
                    "task-1": {
                        "agent_contributions": [
                            {
                                "agent_id": "agent-1",
                                "engine_id": "research",
                                "summary": "Advisory evidence.",
                                "recorded_at": "2026-12-07T10:00:00Z",
                            }
                        ]
                    }
                },
                "evidence_refs": ["evidence-1"],
                "pending_questions": {"q-1": {"status": "pending", "to_engine": "research"}},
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
        self.calls: list[tuple[str, dict]] = []
        self.mutations: list[tuple[str, dict]] = []

    async def load_snapshot(self, **kwargs):
        self.calls.append(("load_snapshot", kwargs))
        return self.snapshot

    async def timeline(self, **kwargs):
        self.calls.append(("timeline", kwargs))
        return self.events

    async def assess_mission_health(self, **kwargs):
        self.calls.append(("assess_mission_health", kwargs))
        if self.health_error is not None:
            raise self.health_error
        return self.health


def _build_app(monkeypatch):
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
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    runtime = WP10MissionRuntime()
    app.state.director_mission_runtime = runtime
    return app, runtime


def _get(app):
    return TestClient(app).get(
        "/missions/mission-1/control?limit=10",
        headers={"Authorization": "Bearer valid-user-session"},
    )


def test_mission_control_projects_mission_tasks_agents_evidence_and_health(monkeypatch):
    app, runtime = _build_app(monkeypatch)

    response = _get(app)

    assert response.status_code == 200
    payload = response.json()
    assert payload["mission_id"] == "mission-1"
    assert payload["workspace_id"] == "workspace-1"
    assert payload["mission_version"] == 7
    assert payload["mission_status"] == "executing"
    assert payload["mission_phase"] == "execution"
    assert payload["task_assignments"]["task-1"]["status"] == "running"
    assert payload["task_assignments"]["task-2"]["status"] == "approval_required"
    assert payload["agents"]["agent-1"]["task_id"] == "task-1"
    assert payload["swarm"]["agent_count"] == 1
    assert payload["swarm"]["contribution_count"] == 1
    assert payload["swarm"]["advisory_only"] is True
    assert payload["swarm"]["execution_authority_granted"] is False
    assert payload["collaboration"]["authority"] == "none"
    assert payload["recovery"]["authority"] == "none"
    assert payload["evidence_refs"] == ["evidence-1"]
    assert payload["pending_questions"]["q-1"]["status"] == "pending"
    assert payload["budget"]["tokens_used"] == 100
    assert payload["health"]["classification"] == "HEALTHY"
    assert payload["objective"]["status"] == "unavailable"
    assert payload["task_graph"]["node_count"] == 2
    assert payload["events"] == [{"event_id": "e1", "event_type": "agent.spawned"}]
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False
    assert runtime.mutations == []


def test_mission_control_surfaces_failure_and_reconciliation_without_fabricating_success(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    runtime.snapshot.status = "needs_reconciliation"
    runtime.snapshot.phase = "recovery"
    runtime.snapshot.state_snapshot["task_status"] = {
        "task-1": "failed",
        "task-2": "completed",
    }
    runtime.snapshot.state_snapshot["task_results"] = {
        "task-1": {"status": "failed", "reason": "provider_timeout"},
        "task-2": {"status": "completed"},
    }
    runtime.health = MissionHealthAssessment(
        classification="ATTENTION",
        mission_id="mission-1",
        scope_type="workspace",
        workspace_id="workspace-1",
        mission_version=7,
        reason_codes=("task_failed",),
        evidence_event_ids=("e1",),
        task_counts=(("failed", 1),),
    )

    response = _get(app)

    assert response.status_code == 200
    payload = response.json()
    assert payload["mission_status"] == "needs_reconciliation"
    assert payload["mission_phase"] == "recovery"
    assert payload["health"]["classification"] == "ATTENTION"
    assert payload["recovery"]["partial_result"]["classification"] in {"blocked", "partial"}
    assert payload["recovery"]["automatic_retry_permitted"] is False
    assert payload["recovery"]["execution_authority_granted"] is False
    assert any(task["task_id"] == "task-1" for task in payload["recovery"]["tasks"])
    assert payload["execution_authority_granted"] is False
    assert runtime.mutations == []


def test_mission_control_degrades_missing_health_and_objective_truthfully(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    runtime.health_error = RuntimeError("supabase unavailable")

    response = _get(app)

    assert response.status_code == 200
    payload = response.json()
    assert payload["health"]["classification"] == "UNESTABLISHED"
    assert payload["health"]["reason_codes"] == ["health_projection_unavailable"]
    assert payload["health"]["execution_authority_granted"] is False
    assert payload["objective"]["status"] == "unavailable"
    assert payload["objective"]["reason"] == "mission_plan_not_recorded"
    assert payload["mission_status"] == "executing"
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert runtime.mutations == []
