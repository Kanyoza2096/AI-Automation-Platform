"""API tests for the Director Dynamic Skill Ecosystem routes."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore
from tests.workforce_support import workspace_manifest


def _runtime(store: MemoryMissionStore) -> MissionOrchestrationRuntime:
    store.workspace_admission_policy["allowed_specialists"].append(
        {"engine_id": "knowledge_base", "capability": "knowledge.retrieve_brand_material"}
    )
    registry = AdapterRegistry()
    knowledge = FakeNativeAdapter(
        "knowledge_base",
        "KB_TOPIC: Grace\nKB_SOURCE_MATERIAL: For by grace you have been saved.",
        capability="knowledge.retrieve_brand_material",
    )
    drafting = FakeNativeAdapter(
        "content_drafting",
        "Draft caption about grace.",
        capability="content.draft_text",
    )
    for adapter in (knowledge, drafting):
        registry.register(
            adapter,
            manifest=workspace_manifest(adapter.engine_id, tuple(sorted(adapter.capabilities))),
        )
    return MissionOrchestrationRuntime(
        store=store, adapters=registry, task_state_callback=lambda *args: None
    )


def _build_app(
    monkeypatch,
    runtime: MissionOrchestrationRuntime,
    *,
    workspace_id: str | None = None,
    with_context: bool = True,
):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))
    bound_workspace = workspace_id or runtime.store.workspace_id

    if with_context:
        @app.middleware("http")
        async def canonical_context(request, call_next):
            request.state.request_context = SimpleNamespace(
                workspace_id=bound_workspace,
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


def _plan_body(store: MemoryMissionStore) -> dict:
    return {
        "requirements": [
            {
                "capability": "knowledge.retrieve_brand_material",
                "task_id": store.task_id,
                "inputs": {"brand_id": "brand-1"},
            }
        ],
        "budget_seconds": 300,
    }


def test_catalog_requires_authentication(monkeypatch):
    store = MemoryMissionStore()
    app = _build_app(monkeypatch, _runtime(store), with_context=False)
    client = TestClient(app)
    response = client.get(f"/missions/{store.mission_id}/orchestration/skills/catalog")
    assert response.status_code == 401


def test_catalog_and_detail_are_workspace_scoped(monkeypatch):
    store = MemoryMissionStore()
    app = _build_app(monkeypatch, _runtime(store))
    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-user-session"}

    catalog = client.get(f"/missions/{store.mission_id}/orchestration/skills/catalog", headers=headers)
    assert catalog.status_code == 200, catalog.text
    payload = catalog.json()
    assert payload["workspace_id"] == store.workspace_id
    assert payload["durable"] is False
    assert payload["durable_verified"] is False
    assert payload["persistence"]["status"] == "unattached"
    assert payload["persistence"]["durable"] is False
    assert "persistence_store_unattached" in payload["persistence"]["reason_codes"]
    assert payload["publish_permitted"] is False
    assert any(item["skill_id"] == "kdo.skill.content.text_draft" for item in payload["skills"])

    detail = client.get(
        f"/missions/{store.mission_id}/orchestration/skills/catalog/kdo.skill.content.text_draft",
        headers=headers,
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["skill"]["capability"] == "content.draft_text"


def test_plan_execute_status_evidence_and_gaps(monkeypatch):
    store = MemoryMissionStore()
    app = _build_app(monkeypatch, _runtime(store))
    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-user-session"}

    planned = client.post(
        f"/missions/{store.mission_id}/orchestration/skills/plan",
        headers=headers,
        json=_plan_body(store),
    )
    assert planned.status_code == 200, planned.text
    plan = planned.json()["plan"]
    assert plan["status"] == "READY"
    assert plan["publish_permitted"] is False
    plan_id = plan["plan_id"]

    fetched = client.get(
        f"/missions/{store.mission_id}/orchestration/skills/plans/{plan_id}", headers=headers
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["plan"]["plan_id"] == plan_id

    executed = client.post(
        f"/missions/{store.mission_id}/orchestration/skills/execute",
        headers=headers,
        json={"plan_id": plan_id, "idempotency_key": "api-exec-1", "correlation_id": "corr-1"},
    )
    assert executed.status_code == 200, executed.text
    execution = executed.json()["execution"]
    assert execution["status"] == "completed"
    assert execution["publish_permitted"] is False
    assert execution["evidence_refs"]

    status = client.get(
        f"/missions/{store.mission_id}/orchestration/skills/status",
        headers=headers,
        params={"plan_id": plan_id},
    )
    assert status.status_code == 200, status.text
    assert status.json()["status"]["execution_count"] == 1

    evidence = client.get(
        f"/missions/{store.mission_id}/orchestration/skills/evidence",
        headers=headers,
        params={"plan_id": plan_id},
    )
    assert evidence.status_code == 200, evidence.text
    assert evidence.json()["evidence"]["steps"]

    gaps = client.get(
        f"/missions/{store.mission_id}/orchestration/skills/gaps",
        headers=headers,
        params={"plan_id": plan_id},
    )
    assert gaps.status_code == 200, gaps.text
    assert gaps.json()["gaps"] == []


def test_plan_reports_structured_gap_for_unfamiliar_capability(monkeypatch):
    store = MemoryMissionStore()
    app = _build_app(monkeypatch, _runtime(store))
    client = TestClient(app)
    response = client.post(
        f"/missions/{store.mission_id}/orchestration/skills/plan",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"requirements": [{"capability": "unfamiliar.capability", "task_id": store.task_id}]},
    )
    assert response.status_code == 200, response.text
    plan = response.json()["plan"]
    assert plan["status"] == "UNSUPPORTED"
    assert plan["gaps"][0]["proposal"]["auto_spawned"] is False


def test_cross_workspace_mission_is_rejected(monkeypatch):
    store = MemoryMissionStore()
    app = _build_app(monkeypatch, _runtime(store), workspace_id="other-workspace")
    client = TestClient(app)
    response = client.post(
        f"/missions/{store.mission_id}/orchestration/skills/plan",
        headers={"Authorization": "Bearer valid-user-session"},
        json=_plan_body(store),
    )
    assert response.status_code == 404


def test_signals_are_advisory_and_not_verified(monkeypatch):
    store = MemoryMissionStore()
    app = _build_app(monkeypatch, _runtime(store))
    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-user-session"}
    planned = client.post(
        f"/missions/{store.mission_id}/orchestration/skills/plan",
        headers=headers,
        json=_plan_body(store),
    ).json()["plan"]
    client.post(
        f"/missions/{store.mission_id}/orchestration/skills/execute",
        headers=headers,
        json={"plan_id": planned["plan_id"], "idempotency_key": "api-exec-2"},
    )
    signals = client.get(
        f"/missions/{store.mission_id}/orchestration/skills/signals", headers=headers
    )
    assert signals.status_code == 200, signals.text
    payload = signals.json()
    assert payload["verified"] is False
    assert payload["signals"]
    assert all(item["advisory_only"] is True for item in payload["signals"])
    assert all(item["grants_publish_authority"] is False for item in payload["signals"])
    assert all(item["admissible_for_ooda"] is False for item in payload["signals"])
