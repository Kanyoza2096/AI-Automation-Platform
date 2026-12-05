from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director import Director, create_app


def _objective():
    return {
        "objective_id": "obj-quality",
        "title": "Improve measured content quality",
        "description": "Diagnose the measured quality gap and recommend a bounded improvement.",
        "success_criteria": ["A verified quality measure improves."],
        "constraints": ["Do not publish content.", "Do not deploy production."],
    }


def _planner(**kwargs):
    return {
        "summary": "Review evidence before recommending schedule changes.",
        "steps": [
            {
                "step_id": "review",
                "capability": "review_content_quality",
                "sector": "content",
                "objective": "Review the evidence behind the quality gap.",
                "target": "Current quality observations and source reports",
                "verification_method": "Compare current observer reports with the stated quality criteria.",
                "depends_on": [],
                "acceptance_criteria": ["The review cites current evidence."],
                "deliverables": ["Evidence-linked assessment"],
                "rationale": "Diagnosis precedes action.",
                "criterion_refs": ["criterion:0"],
                "evidence_refs": [],
            },
            {
                "step_id": "schedule",
                "capability": "optimize_content_schedule",
                "sector": "content",
                "objective": "Recommend a bounded schedule improvement.",
                "target": "Brand scheduler configuration and verified quality assessment",
                "verification_method": "Trace the recommendation to the review without changing scheduler state.",
                "depends_on": ["review"],
                "acceptance_criteria": ["The recommendation is supported by the review."],
                "deliverables": ["Schedule recommendation"],
                "rationale": "Schedule changes remain separately governed.",
                "criterion_refs": ["criterion:0"],
                "evidence_refs": [],
            },
        ],
    }



def _platform_client(director):
    app = create_app(director)

    @app.middleware("http")
    async def canonical_platform_human(request, call_next):
        request.state.request_context = SimpleNamespace(
            principal_id="platform-operator-1",
            workspace_id="platform",
            role="owner",
            species_privileges=False,
            platform_role="super_admin",
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    return TestClient(app), {"Authorization": "Bearer valid-user-session"}
def test_in_memory_store_round_trips_bounded_strategic_plans():
    import asyncio
    from services.director.stores import InMemoryStore

    async def run():
        store = InMemoryStore()
        plan = {"plan_id": "dplan-1", "objective": {"objective_id": "obj-1"}}
        assert await store.save_strategic_plan(plan) is True
        assert await store.get_strategic_plan("dplan-1") == plan
        assert await store.list_strategic_plans() == [plan]

    asyncio.run(run())


def test_strategic_plan_api_creates_and_reads_advisory_plan(monkeypatch):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    director = Director(supabase_client=None, strategic_planner=_planner)
    client, headers = _platform_client(director)

    created = client.post("/strategic-plans", headers=headers, json=_objective())
    assert created.status_code == 200
    plan = created.json()
    assert plan["status"] == "proposed"
    assert plan["authority"] == "none"
    assert plan["execution_started"] is False
    assert plan["tasks_created"] is False
    assert plan["created_by"] == "platform-operator-1"

    fetched = client.get(f"/strategic-plans/{plan['plan_id']}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["plan_id"] == plan["plan_id"]

    listed = client.get("/strategic-plans", headers=headers)
    assert listed.status_code == 200
    assert [item["plan_id"] for item in listed.json()["plans"]] == [plan["plan_id"]]


def test_strategic_plan_api_rejects_tenant_scope(monkeypatch):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    director = Director(supabase_client=None, strategic_planner=_planner)
    app = create_app(director)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-tenant", role="owner", species_privileges=False
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-user-session"}
    assert client.post("/strategic-plans", headers=headers, json=_objective()).status_code == 403
    assert client.get("/strategic-plans", headers=headers).status_code == 403


def test_strategic_plan_api_fails_closed_when_planner_is_not_configured(monkeypatch):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    client, headers = _platform_client(Director(supabase_client=None))
    response = client.post(
        "/strategic-plans",
        headers=headers,
        json=_objective(),
    )
    assert response.status_code == 503
    assert "not configured" in response.json()["detail"]


def test_strategic_plan_revision_updates_same_proposal_and_is_idempotent(monkeypatch):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    director = Director(supabase_client=None, strategic_planner=_planner)
    client, headers = _platform_client(director)

    created = client.post("/strategic-plans", headers=headers, json=_objective())
    assert created.status_code == 200
    plan = created.json()
    old_fingerprint = plan["source_context_fingerprint"]
    revision = {
        "success_criteria": [
            "Task submission produces a durable task ID and observable lifecycle state.",
            "Every task result retains operator, repository, commit and test provenance.",
            "Agent handoffs and delegation outcomes are traceable end to end.",
        ],
        "constraints": [
            "Keep the plan proposed and advisory-only.",
            "Do not create tasks or admit a mission during revision.",
            "Do not activate the Engineering Worker or Swarm Runtime.",
            "Do not publish, change brands or alter scheduled publishing.",
        ],
        "expected_source_context_fingerprint": old_fingerprint,
        "expected_revision": plan["revision_version"],
        "idempotency_key": "revise-plan-quality-001",
        "reason": "Restore the missing measurable criteria and governance boundaries.",
    }

    revised = client.patch(
        f"/strategic-plans/{plan['plan_id']}/revise",
        headers=headers,
        json=revision,
    )
    assert revised.status_code == 200
    saved = revised.json()
    assert saved["plan_id"] == plan["plan_id"]
    assert saved["objective"]["objective_id"] == plan["objective"]["objective_id"]
    assert saved["objective"]["success_criteria"] == revision["success_criteria"]
    assert saved["objective"]["constraints"] == revision["constraints"]
    assert saved["revision_version"] == plan["revision_version"] + 1
    assert saved["status"] == "proposed"
    assert saved["authority"] == "none"
    assert saved["advisory_only"] is True
    assert saved["execution_started"] is False
    assert saved["tasks_created"] is False
    assert saved["revision_history"][-1]["idempotency_key"] == revision["idempotency_key"]

    replay = client.patch(
        f"/strategic-plans/{plan['plan_id']}/revise",
        headers=headers,
        json=revision,
    )
    assert replay.status_code == 200
    assert replay.json()["source_context_fingerprint"] == saved["source_context_fingerprint"]
    assert replay.json()["revision_history"] == saved["revision_history"]

    fetched = client.get(f"/strategic-plans/{plan['plan_id']}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["objective"]["success_criteria"] == revision["success_criteria"]

    reused_key = client.patch(
        f"/strategic-plans/{plan['plan_id']}/revise",
        headers=headers,
        json={
            **revision,
            "success_criteria": ["A different payload must not replay under the previous key."],
        },
    )
    assert reused_key.status_code == 409
    assert reused_key.json()["detail"] == "strategic_plan_revision_idempotency_conflict"


def test_strategic_plan_revision_rejects_stale_fingerprint_and_tenant_scope(monkeypatch):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    director = Director(supabase_client=None, strategic_planner=_planner)
    client = TestClient(create_app(director))
    headers = {"Authorization": "Bearer master-test-token"}
    created = client.post("/strategic-plans", headers=headers, json=_objective())
    plan = created.json()
    body = {
        "success_criteria": ["A task lifecycle can be independently verified."],
        "constraints": ["No execution or admission."],
        "expected_source_context_fingerprint": "0" * 64,
        "expected_revision": 0,
        "idempotency_key": "revise-stale-plan-01",
        "reason": "Stale version must not overwrite a concurrent revision.",
    }
    stale = client.patch(f"/strategic-plans/{plan['plan_id']}/revise", headers=headers, json=body)
    assert stale.status_code == 409
    assert stale.json()["detail"] == "strategic_plan_revision_conflict"

    app = create_app(director)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-tenant", role="owner", species_privileges=False
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    tenant_client = TestClient(app)
    denied = tenant_client.patch(
        f"/strategic-plans/{plan['plan_id']}/revise",
        headers={"Authorization": "Bearer valid-user-session"},
        json={**body, "expected_source_context_fingerprint": plan["source_context_fingerprint"]},
    )
    assert denied.status_code == 403


def test_strategic_plan_revision_rejects_admitted_plan(monkeypatch):
    import asyncio
    import pytest

    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    director = Director(supabase_client=None, strategic_planner=_planner)
    plan = asyncio.run(director.create_strategic_plan(_objective()))
    director.store.mission_admissions = {
        "admission-1": {"plan_id": plan["plan_id"]}
    }

    with pytest.raises(ValueError, match="strategic_plan_already_admitted"):
        asyncio.run(director.revise_strategic_plan(
            plan["plan_id"],
            success_criteria=["A task lifecycle is independently verifiable."],
            constraints=["No execution during re-planning."],
            expected_source_context_fingerprint=plan["source_context_fingerprint"],
            expected_revision=plan["revision_version"],
            idempotency_key="revise-admitted-plan-01",
            reason="This plan already has a mission admission.",
            actor="test-platform-operator",
        ))
