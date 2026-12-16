"""Director API surface for the adaptive workforce vertical slice."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.state_machine import MissionStateMachine
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore
from tests.workforce_support import workspace_manifest

SECOND_TASK_ID = "task-runtime-second"


class WorkspaceFakeAdapter(FakeNativeAdapter):
    scope_type = "workspace"


def _store(*, deny_drafting: bool = False) -> MemoryMissionStore:
    store = MemoryMissionStore()
    store.row["task_ids"] = [store.task_id, SECOND_TASK_ID]
    store.row["state_snapshot"] = MissionStateMachine.initial_state(
        [store.task_id, SECOND_TASK_ID]
    )
    store.task["payload"]["description"] = "Research the campaign"
    store.task["payload"]["capability"] = "research.analyze"
    store.extra_tasks[SECOND_TASK_ID] = {
        "id": SECOND_TASK_ID,
        "scope_type": "workspace",
        "workspace_id": store.workspace_id,
        "status": "approval_required",
        "payload": {
            "id": SECOND_TASK_ID,
            "scope_type": "workspace",
            "workspace_id": store.workspace_id,
            "mission_id": store.mission_id,
            "status": "approval_required",
            "description": "Draft the campaign brief",
            "capability": "content.draft_text",
        },
    }
    if deny_drafting:
        store.workspace_admission_policy["allowed_specialists"] = [
            {"engine_id": "content_intelligence", "capability": "research.analyze"}
        ]
    return store


def _runtime(store: MemoryMissionStore) -> MissionOrchestrationRuntime:
    registry = AdapterRegistry()
    research = WorkspaceFakeAdapter("content_intelligence", "Research evidence.")
    drafting = WorkspaceFakeAdapter(
        "content_drafting", "Draft evidence.", capability="content.draft_text"
    )
    registry.register(
        research,
        manifest=workspace_manifest(research.engine_id, tuple(sorted(research.capabilities))),
    )
    registry.register(
        drafting,
        manifest=workspace_manifest(drafting.engine_id, tuple(sorted(drafting.capabilities))),
    )
    return MissionOrchestrationRuntime(
        store=store, adapters=registry, task_state_callback=lambda *args: None
    )


def _build_app(monkeypatch, runtime: MissionOrchestrationRuntime):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id=runtime.store.workspace_id,
            principal_id="trusted-operator-1",
            principal_type="human",
            auth_method="supabase_jwt",
            role="owner",
            species_privileges=False,
            platform_role=None,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    app.state.director_mission_runtime = runtime
    return app


def _body(**overrides):
    payload = {
        "objective": "Research and draft the campaign",
        "task_ids": [],
        "requested_requirements": [],
    }
    payload.update(overrides)
    return payload


def test_workforce_design_and_preview_are_read_only(monkeypatch):
    store = _store()
    app = _build_app(monkeypatch, _runtime(store))
    client = TestClient(app)

    design = client.post(
        f"/missions/{store.mission_id}/orchestration/workforce/design",
        headers={"Authorization": "Bearer valid-user-session"},
        json=_body(),
    )
    assert design.status_code == 200, design.text
    payload = design.json()
    assert payload["design"]["status"] == "READY"
    assert payload["validation"]["status"] == "VALIDATED"
    assert payload["execution_started"] is False
    assert payload["authority"] == "advisory_only"
    assert "state_snapshot" not in payload["design"]

    preview = client.post(
        f"/missions/{store.mission_id}/orchestration/workforce/preview",
        headers={"Authorization": "Bearer valid-user-session"},
        json=_body(),
    )
    assert preview.status_code == 200, preview.text
    preview_payload = preview.json()
    assert len(preview_payload["preview"]["selected_agents"]) == 2
    assert preview_payload["preview"]["state_changed"] is False
    assert store.events == []


def test_workforce_spawn_and_completion_endpoints(monkeypatch):
    store = _store()
    app = _build_app(monkeypatch, _runtime(store))
    client = TestClient(app)

    spawn = client.post(
        f"/missions/{store.mission_id}/orchestration/workforce/spawn",
        headers={"Authorization": "Bearer valid-user-session"},
        json=_body(
            idempotency_prefix="api-wf-spawn-1",
            correlation_id="corr-api-wf-spawn-1",
        ),
    )
    assert spawn.status_code == 200, spawn.text
    payload = spawn.json()
    assert len(payload["spawn"]["spawned_agents"]) == 2
    assert payload["spawn"]["execution_started"] is False
    assert payload["execution_authority_granted"] is False
    assert len(store.events) == 2

    completion = client.post(
        f"/missions/{store.mission_id}/orchestration/workforce/completion",
        headers={"Authorization": "Bearer valid-user-session"},
        json=_body(),
    )
    assert completion.status_code == 200, completion.text
    assert completion.json()["completion"]["status"] == "NEEDS_EVIDENCE"


def test_workforce_spawn_denies_policy_gap_without_mutation(monkeypatch):
    store = _store(deny_drafting=True)
    app = _build_app(monkeypatch, _runtime(store))
    response = TestClient(app).post(
        f"/missions/{store.mission_id}/orchestration/workforce/spawn",
        headers={"Authorization": "Bearer valid-user-session"},
        json=_body(
            idempotency_prefix="api-wf-spawn-2",
            correlation_id="corr-api-wf-spawn-2",
        ),
    )

    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail["validation"]["status"] == "DENIED"
    assert store.events == []


def test_workforce_requirement_body_requires_evidence(monkeypatch):
    store = _store()
    app = _build_app(monkeypatch, _runtime(store))
    response = TestClient(app).post(
        f"/missions/{store.mission_id}/orchestration/workforce/design",
        headers={"Authorization": "Bearer valid-user-session"},
        json=_body(
            requested_requirements=[
                {
                    "capability": "research.analyze",
                    "rationale": "Needed for the mission",
                    "confidence": 0.8,
                }
            ]
        ),
    )

    assert response.status_code == 422
