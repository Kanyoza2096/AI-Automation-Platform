from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[1]


def _build_director_app(monkeypatch):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    from services.director import Director, create_app
    director = Director(supabase_client=None)
    return create_app(director)


def test_director_reuses_canonical_request_context(monkeypatch):
    app = _build_director_app(monkeypatch)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-test",
            role="viewer",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    client = TestClient(app)
    response = client.get("/status", headers={"Authorization": "Bearer valid-user-session"})
    assert response.status_code == 200


def test_director_rejects_unknown_direct_token(monkeypatch):
    app = _build_director_app(monkeypatch)
    client = TestClient(app)
    response = client.get("/status", headers={"Authorization": "Bearer wrong-token"})
    assert response.status_code == 401


def test_director_reports_missing_internal_auth_config_as_503(monkeypatch):
    monkeypatch.delenv("MASTER_API_TOKEN", raising=False)
    monkeypatch.delenv("PYTHON_SERVICE_TOKEN", raising=False)
    from services.director import Director, create_app
    app = create_app(Director(supabase_client=None))
    client = TestClient(app)
    response = client.get("/status", headers={"Authorization": "Bearer arbitrary-token"})
    assert response.status_code == 503


def test_director_viewer_cannot_mutate_with_canonical_context(monkeypatch):
    app = _build_director_app(monkeypatch)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-test",
            role="viewer",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    client = TestClient(app)
    response = client.post("/observe", headers={"Authorization": "Bearer valid-user-session"})
    assert response.status_code == 403


def test_director_rejects_workspace_context_without_authenticated_identity(monkeypatch):
    app = _build_director_app(monkeypatch)

    @app.middleware("http")
    async def incomplete_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-test", role="owner", species_privileges=True
        )
        # Deliberately omit auth_identity: a context alone must not authenticate.
        return await call_next(request)

    client = TestClient(app)
    response = client.get("/status", headers={"Authorization": "Bearer valid-user-session"})
    assert response.status_code == 401


def test_director_rejects_invalid_canonical_identity(monkeypatch):
    app = _build_director_app(monkeypatch)

    @app.middleware("http")
    async def invalid_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-test", role="owner", species_privileges=True
        )
        request.state.auth_identity = SimpleNamespace(valid=False)
        return await call_next(request)

    client = TestClient(app)
    response = client.get("/status", headers={"Authorization": "Bearer valid-user-session"})
    assert response.status_code == 401


def _workspace_context_app(monkeypatch, workspace_id="ws-a", role="owner"):
    app = _build_director_app(monkeypatch)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id=workspace_id,
            principal_id="trusted-user-123",
            role=role,
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    return app


def test_director_proposals_are_filtered_to_authenticated_workspace(monkeypatch):
    from services.director.models import Proposal, ProposalStatus, Risk, Sector

    from services.director import Director, create_app
    d = Director(supabase_client=None)
    app = create_app(d)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-user-123", role="owner", species_privileges=False, principal_type="human", auth_method="supabase_jwt"
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    def proposal(pid, workspace):
        return Proposal(
            id=pid, workspace_id=workspace, sector=Sector.CONTENT, title=pid,
            rationale="test", capability="self_diagnostic", params={}, target_param_value=None,
            expected_benefit="test", estimated_cost="0", risk=Risk.LOW,
            confidence=0.9, signal_ids=[], status=ProposalStatus.PENDING,
        )

    d.proposals["proposal-a"] = proposal("proposal-a", "ws-a")
    d.proposals["proposal-b"] = proposal("proposal-b", "ws-b")
    client = TestClient(app)

    listed = client.get("/proposals", headers={"Authorization": "Bearer valid-user-session"})
    assert listed.status_code == 200
    assert [p["id"] for p in listed.json()["proposals"]] == ["proposal-a"]

    foreign = client.get("/proposals/proposal-b", headers={"Authorization": "Bearer valid-user-session"})
    assert foreign.status_code == 404


def test_director_proposal_approval_uses_trusted_actor_and_hides_foreign_workspace(monkeypatch):
    from services.director.models import Proposal, ProposalStatus, Risk, Sector
    from services.director import Director, create_app

    d = Director(supabase_client=None)
    app = create_app(d)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-user-123", role="owner", species_privileges=False, principal_type="human", auth_method="supabase_jwt"
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    d.proposals["foreign"] = Proposal(
        id="foreign", workspace_id="ws-b", sector=Sector.CONTENT, title="foreign",
        rationale="test", capability="self_diagnostic", params={}, target_param_value=None,
        expected_benefit="test", estimated_cost="0", risk=Risk.LOW,
        confidence=0.9, signal_ids=[], status=ProposalStatus.PENDING,
    )
    response = TestClient(app).post(
        "/proposals/foreign/approve",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"actor": "attacker-supplied-name"},
    )
    assert response.status_code == 404
    assert d.proposals["foreign"].approved_by is None

def test_workspace_task_approval_hydrates_after_restart(monkeypatch):
    import asyncio

    from services.director import Director, create_app
    from services.director.models import Authority, Risk, Sector, Status, Task

    source = Director(supabase_client=None)
    task = Task(
        id="hydrated-task", sector=Sector.CONTENT, description="hydrated task",
        capability="self_diagnostic", authority=Authority.SUGGEST, risk=Risk.LOW,
        status=Status.APPROVAL, workspace_id="ws-a", mission_id="mission-a",
    )
    assert asyncio.run(source.store.save_task(task)) is True

    restarted = Director(supabase_client=None)
    restarted.store = source.store
    assert restarted.tasks == {}
    app = create_app(restarted)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-user-123", role="owner", species_privileges=False, principal_type="human", auth_method="supabase_jwt"
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    response = TestClient(app).post(
        "/tasks/hydrated-task/approve",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"actor": "attacker-supplied-name"},
    )

    assert response.status_code == 200
    assert restarted.tasks["hydrated-task"].status == Status.APPROVED
    assert restarted.tasks["hydrated-task"].approved_by == "trusted-user-123"


def test_director_task_list_hides_unscoped_and_foreign_workspace_tasks(monkeypatch):
    from services.director import Director, create_app
    from services.director.models import Proposal, ProposalStatus, Risk, Sector, Task, Authority, Status

    d = Director(supabase_client=None)
    app = create_app(d)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-user-123", role="owner", species_privileges=False, principal_type="human", auth_method="supabase_jwt"
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    def proposal(pid, workspace):
        return Proposal(
            id=pid, workspace_id=workspace, sector=Sector.CONTENT, title=pid,
            rationale="test", capability="self_diagnostic", params={}, target_param_value=None,
            expected_benefit="test", estimated_cost="0", risk=Risk.LOW,
            confidence=0.9, signal_ids=[], status=ProposalStatus.PENDING,
        )

    d.proposals["pa"] = proposal("pa", "ws-a")
    d.proposals["pb"] = proposal("pb", "ws-b")
    def task(tid, proposal_id=None):
        return Task(
            id=tid, sector=Sector.CONTENT, description="test", capability="self_diagnostic",
            authority=Authority.AUTO, risk=Risk.LOW, status=Status.PLANNED,
            proposal_id=proposal_id,
        )

    d.tasks["own"] = task("own", "pa")
    d.tasks["foreign"] = task("foreign", "pb")
    d.tasks["unscoped"] = task("unscoped")
    response = TestClient(app).get("/tasks", headers={"Authorization": "Bearer valid-user-session"})
    assert response.status_code == 200
    assert [item["id"] for item in response.json()] == ["own"]


def test_workspace_owner_cannot_mutate_platform_wide_director_state(monkeypatch):
    app = _workspace_context_app(monkeypatch, "ws-a", role="owner")
    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-user-session"}

    assert client.post("/observe", headers=headers).status_code == 403
    assert client.post("/capabilities/example/toggle", headers=headers).status_code == 403
    assert client.post("/capabilities/example/execute", headers=headers, json={"params": {}}).status_code == 403


def test_director_proposal_approval_defers_execution_without_governed_handoff(monkeypatch):
    from services.director.models import Proposal, ProposalStatus, Risk, Sector, Status
    from services.director import Director, create_app

    d = Director(supabase_client=None)
    app = create_app(d)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-user-123", role="owner", species_privileges=False, principal_type="human", auth_method="supabase_jwt"
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    d.proposals["local"] = Proposal(
        id="local", workspace_id="ws-a", sector=Sector.CONTENT, title="local",
        rationale="test", capability="self_diagnostic", params={}, target_param_value=None,
        expected_benefit="test", estimated_cost="0", risk=Risk.LOW,
        confidence=0.9, signal_ids=[], status=ProposalStatus.PENDING,
    )

    async def forbidden_legacy_execution(task_id):
        raise AssertionError("proposal approval must not invoke legacy execution")

    d._execute_async = forbidden_legacy_execution
    response = TestClient(app).post(
        "/proposals/local/approve",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"actor": "untrusted-body-actor"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["execution"]["status"] == "deferred"
    assert payload["execution"]["reason"] == "awaiting_governed_scheduler_handoff"
    assert payload["proposal"]["approved_by"] == "trusted-user-123"
    assert payload["task"]["status"] == Status.APPROVED.value


def test_legacy_scheduler_cannot_execute_approved_proposal_task(monkeypatch):
    import asyncio
    from services.director import Director
    from services.director.models import Proposal, ProposalStatus, Risk, Sector, Status

    d = Director(supabase_client=None)
    d.proposals["scheduler-guard"] = Proposal(
        id="scheduler-guard", workspace_id="ws-a", sector=Sector.CONTENT,
        title="must not run", rationale="test", capability="self_diagnostic",
        params={}, target_param_value=None, expected_benefit="test",
        estimated_cost="0", risk=Risk.LOW, confidence=0.9, signal_ids=[],
        status=ProposalStatus.PENDING,
    )
    task = d.approve_proposal("scheduler-guard", actor="trusted-test-actor")
    task.status = Status.APPROVED
    calls = []

    async def forbidden_handler(params):
        calls.append(params)
        return {"ok": True}

    d.capabilities[task.capability].handler = forbidden_handler
    result = asyncio.run(d._execute_async(task.id))

    assert calls == []
    assert result.status == Status.APPROVAL
    assert result.error == "canonical_governed_handoff_required"
    assert result.result["status"] == "deferred"


def test_proposal_scheduler_uses_governed_handoff_without_legacy_fallback():
    import asyncio
    from services.director import Director
    from services.director.models import Proposal, ProposalStatus, Risk, Sector, Status

    d = Director(supabase_client=None)
    d.proposals["governed-once"] = Proposal(
        id="governed-once", workspace_id="ws-a", sector=Sector.CONTENT,
        title="governed action", rationale="test", capability="self_diagnostic",
        params={}, target_param_value=None, expected_benefit="test",
        estimated_cost="0", risk=Risk.LOW, confidence=0.9, signal_ids=[],
        status=ProposalStatus.PENDING,
    )
    task = d.approve_proposal("governed-once", actor="trusted-actor")
    task.status = Status.APPROVED
    calls = []

    async def governed_handoff(*, task, proposal, actor):
        calls.append((task.id, proposal.id, actor))
        return {"ok": True, "status": "succeeded", "execution_id": "exec-123", "intent_id": "act-123"}

    async def forbidden_legacy_handler(params):
        raise AssertionError("legacy handler must never run for proposal-backed tasks")

    d.capabilities[task.capability].governed_handoff = governed_handoff
    d.capabilities[task.capability].handler = forbidden_legacy_handler

    result = asyncio.run(d._execute_async(task.id))
    assert calls == [(task.id, "governed-once", "trusted-actor")]
    assert result.status == Status.COMPLETED
    assert result.result["execution_id"] == "exec-123"
    assert d.proposals["governed-once"].status == ProposalStatus.EXECUTED


def test_proposal_scheduler_keeps_ambiguous_governed_result_pending():
    import asyncio
    from services.director import Director
    from services.director.models import Proposal, ProposalStatus, Risk, Sector, Status

    d = Director(supabase_client=None)
    d.proposals["governed-ambiguous"] = Proposal(
        id="governed-ambiguous", workspace_id="ws-a", sector=Sector.CONTENT,
        title="governed action", rationale="test", capability="self_diagnostic",
        params={}, target_param_value=None, expected_benefit="test",
        estimated_cost="0", risk=Risk.LOW, confidence=0.9, signal_ids=[],
        status=ProposalStatus.PENDING,
    )
    task = d.approve_proposal("governed-ambiguous", actor="trusted-actor")
    task.status = Status.APPROVED

    async def ambiguous_handoff(*, task, proposal, actor):
        return {"ok": False, "status": "approval_required", "execution_id": ""}

    d.capabilities[task.capability].governed_handoff = ambiguous_handoff
    result = asyncio.run(d._execute_async(task.id))
    assert result.status == Status.APPROVAL
    assert result.error == "governed_handoff_not_confirmed:approval_required"
    assert d.proposals["governed-ambiguous"].status == ProposalStatus.APPROVED


def test_proposal_scheduler_does_not_claim_success_without_canonical_receipt_ids():
    import asyncio
    from services.director import Director
    from services.director.models import Proposal, ProposalStatus, Risk, Sector, Status

    d = Director(supabase_client=None)
    d.proposals["governed-no-receipt"] = Proposal(
        id="governed-no-receipt", workspace_id="ws-a", sector=Sector.CONTENT,
        title="governed action", rationale="test", capability="self_diagnostic",
        params={}, target_param_value=None, expected_benefit="test",
        estimated_cost="0", risk=Risk.LOW, confidence=0.9, signal_ids=[],
        status=ProposalStatus.PENDING,
    )
    task = d.approve_proposal("governed-no-receipt", actor="trusted-actor")
    task.status = Status.APPROVED

    async def receiptless_handoff(*, task, proposal, actor):
        return {"ok": True, "status": "succeeded", "output": {"message": "looks good"}}

    d.capabilities[task.capability].governed_handoff = receiptless_handoff
    result = asyncio.run(d._execute_async(task.id))
    # A side effect may have committed even though the Action Kernel receipt
    # was lost. Hold the task as unknown; do not make it ordinarily re-approvable.
    assert result.status == Status.FLAGGED
    assert result.error == "governed_handoff_outcome_unknown:missing_canonical_receipt"
    assert result.result["status"] == "outcome_unknown"


def test_proposal_capability_has_explicit_governed_handoff_slot():
    from services.director.models import Capability, Authority, Risk, Sector

    async def handler(params):
        return {"ok": True}

    capability = Capability(
        name="proposal-test", sector=Sector.CONTENT, description="test",
        handler=handler, authority=Authority.SUGGEST, risk=Risk.LOW,
        proposal_capable=True,
    )
    # An ordinary handler is not evidence of canonical governed execution.
    assert capability.governed_handoff is None
    assert capability.handler is handler


def test_native_mission_runtime_routes_are_disabled_by_default(monkeypatch):
    monkeypatch.delenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", raising=False)
    app = _workspace_context_app(monkeypatch, "ws-a", role="viewer")
    response = TestClient(app).get(
        "/missions/mission-a/orchestration/timeline",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "Director native mission runtime is disabled"


def test_native_mission_timeline_uses_trusted_workspace_and_read_only_access(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    app = _workspace_context_app(monkeypatch, "ws-a", role="viewer")

    class FakeRuntime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return SimpleNamespace(
                version=3, status="running",
                state_snapshot={"task_assignments": {"task-a": {"engine_id": "content_intelligence"}}},
            )

        async def timeline(self, *, mission_id, workspace_id, limit):
            assert mission_id == "mission-a"
            assert workspace_id == "ws-a"
            assert limit == 25
            return [{"event_type": "mission.admitted", "sequence_number": 1}]

    app.state.director_mission_runtime = FakeRuntime()
    response = TestClient(app).get(
        "/missions/mission-a/orchestration/timeline?limit=25",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200
    assert response.json()["workspace_id"] == "ws-a"
    assert response.json()["events"][0]["event_type"] == "mission.admitted"


def test_native_mission_index_is_read_only_and_uses_only_trusted_workspace(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    app = _workspace_context_app(monkeypatch, "ws-a", role="viewer")

    class FakeStore:
        async def list_workspace_missions(self, *, workspace_id, limit, offset):
            assert workspace_id == "ws-a"
            assert limit == 2
            assert offset == 0
            return {
                "missions": [{
                    "mission_id": "mission-owned",
                    "workspace_id": "ws-a",
                    "scope_type": "workspace",
                    "status": "admitted",
                    "phase": "admission",
                    "version": 1,
                    "task_ids": ["task-a"],
                }],
                "limit": limit,
                "offset": offset,
                "has_more": False,
                "next_offset": None,
            }

    app.state.director_mission_runtime = SimpleNamespace(store=FakeStore())
    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-user-session"}

    response = client.get("/missions?limit=2&offset=0&workspace_id=ws-attacker-selected", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["workspace_id"] == "ws-a"
    assert [item["mission_id"] for item in response.json()["missions"]] == ["mission-owned"]

    invalid = client.get("/missions?limit=101", headers=headers)
    assert invalid.status_code == 422


def test_workspace_mission_plan_projection_reads_the_persisted_workspace_plan(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    app = _workspace_context_app(monkeypatch, "ws-a", role="viewer")

    class FakeStore:
        async def get_mission(self, *, mission_id, scope_type, workspace_id):
            assert mission_id == "mission-owned"
            assert scope_type == "workspace"
            assert workspace_id == "ws-a"
            return {
                "mission_id": mission_id,
                "scope_type": scope_type,
                "workspace_id": workspace_id,
                "workspace_plan_id": "wplan-owned",
                "plan_id": None,
                "task_ids": ["task-canonical"],
                "status": "executing",
                "phase": "task_execution",
                "version": 4,
                "updated_at": "2026-12-15T10:00:00Z",
            }

        async def get_workspace_task(self, *, task_id, workspace_id, mission_id):
            assert (task_id, workspace_id, mission_id) == (
                "task-canonical", "ws-a", "mission-owned"
            )
            return {"id": task_id, "workspace_id": workspace_id, "status": "completed"}

        async def get_source_automation_job(
            self, *, automation_job_id, workspace_id, brand_id, idempotency_key
        ):
            assert (automation_job_id, workspace_id, brand_id, idempotency_key) == (
                "automation-job-a", "ws-a", "brand-a", "brand-a-slot-a"
            )
            return {
                "id": automation_job_id,
                "job_id": "scheduler-job-a",
                "status": "DELEGATED",
                "platform_post_id": None,
                "result": {"director_delegation": {"status": "received", "request_id": "request-a"}},
                "updated_at": "2026-12-15T10:01:00Z",
            }

        async def get_workspace_mission_plan(self, *, workspace_id, plan_id):
            assert workspace_id == "ws-a"
            assert plan_id == "wplan-owned"
            return {
                "workspace_id": "ws-a",
                "plan_id": "wplan-owned",
                "schema_version": "kdo.director.workspace-mission-plan.v1",
                "plan_fingerprint": "a" * 64,
                "objective": "Prepare the scheduled content research",
                "plan_payload": {
                    "workspace_id": "ws-a",
                    "mission_id": "mission-owned",
                    "objective": "Prepare the scheduled content research",
                    "expected_outcome": "Verified research brief",
                    "brand_id": "brand-a",
                    "request_id": "request-a",
                    "correlation_id": "correlation-a",
                    "source_job": {
                        "source_type": "scheduled_automation_job",
                        "workspace_id": "ws-a",
                        "brand_id": "brand-a",
                        "automation_job_id": "automation-job-a",
                        "scheduler_job_id": "scheduler-job-a",
                        "automation_job_idempotency_key": "brand-a-slot-a",
                        "idempotency_key": "scheduled-content:brand-a-slot-a",
                        "request_id": "request-a",
                        "correlation_id": "correlation-a",
                        "request_fingerprint": "b" * 64,
                    },
                    "canonical_task_ids": ["task-canonical"],
                    "execution_started": False,
                    "agents_spawned": False,
                    "external_actions_authorized": False,
                },
            }

    app.state.director_mission_runtime = SimpleNamespace(store=FakeStore())
    response = TestClient(app).get(
        "/missions/mission-owned/plan",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["record_state"] == "workspace_plan_recorded"
    assert body["recorded"] is True
    assert body["workspace_plan_id"] == "wplan-owned"
    assert body["objective"] == "Prepare the scheduled content research"
    assert body["expected_outcome"] == "Verified research brief"
    assert body["source_job"]["automation_job_id"] == "automation-job-a"
    assert body["source_job"]["idempotency_key"] == "scheduled-content:brand-a-slot-a"
    assert body["mission_state"]["status"] == "executing"
    assert body["mission_state"]["phase"] == "task_execution"
    assert body["task_execution"]["state"] == "tasks_completed"
    assert body["task_execution"]["tasks"] == [
        {"task_id": "task-canonical", "status": "completed"}
    ]
    assert "not proof" in body["task_execution"]["note"]
    assert body["source_job_state"]["status"] == "DELEGATED"
    assert body["source_job_state"]["director_delegation"]["request_id"] == "request-a"
    assert body["source_job_reconciliation"] == "mission_tasks_completed_job_still_delegated"
    assert body["task_ids"] == ["task-canonical"]
    assert body["execution_authority_granted"] is False
    assert body["external_action_authority_granted"] is False


def test_scheduled_proposal_detail_projects_exact_persisted_mission_plan(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app
    import services.director.orchestration.store as mission_store_module

    class ProposalQuery:
        def __init__(self):
            self.filters = []

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def limit(self, value):
            assert value == 1
            return self

        def execute(self):
            assert self.filters == [
                ("workspace_id", "ws-a"), ("proposal_id", "proposal-a")
            ]
            return SimpleNamespace(data=[{
                "proposal_id": "proposal-a",
                "request_id": "request-a",
                "brand_id": "brand-a",
                "status": "admitted",
                "payload": {"mission_id": "mission-a"},
            }])

    class FakeSupabase:
        def table(self, name):
            assert name == "director_scheduled_mission_proposals"
            return ProposalQuery()

    class FakeMissionStore:
        def __init__(self, _director_store):
            pass

        async def get_mission(self, *, mission_id, scope_type, workspace_id):
            assert (mission_id, scope_type, workspace_id) == (
                "mission-a", "workspace", "ws-a"
            )
            return {
                "mission_id": "mission-a",
                "scope_type": "workspace",
                "workspace_id": "ws-a",
                "workspace_plan_id": "wplan-a",
                "plan_id": None,
                "task_ids": ["task-a"],
            }

        async def get_workspace_mission_plan(self, *, workspace_id, plan_id):
            assert (workspace_id, plan_id) == ("ws-a", "wplan-a")
            return {
                "workspace_id": "ws-a",
                "plan_id": "wplan-a",
                "schema_version": "kdo.director.workspace-mission-plan.v1",
                "plan_fingerprint": "b" * 64,
                "objective": "Plan objective",
                "plan_payload": {
                    "workspace_id": "ws-a",
                    "mission_id": "mission-a",
                    "objective": "Plan objective",
                    "canonical_task_ids": ["task-a"],
                    "execution_started": False,
                    "agents_spawned": False,
                    "external_actions_authorized": False,
                },
            }

    monkeypatch.setattr(mission_store_module, "MissionRuntimeStore", FakeMissionStore)
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    app = create_app(Director(supabase_client=FakeSupabase()))

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a",
            principal_id="trusted-user-123",
            role="viewer",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    response = TestClient(app).get(
        "/scheduled-mission-proposals/proposal-a",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mission_plan"]["record_state"] == "workspace_plan_recorded"
    assert body["mission_plan"]["workspace_plan_id"] == "wplan-a"
    assert body["proposal"]["payload"]["mission_plan"]["objective"] == "Plan objective"
    assert body["external_action_authority_granted"] is False


def test_native_mission_index_rejects_unsigned_species_service_context(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    app = _build_director_app(monkeypatch)

    @app.middleware("http")
    async def platform_context_without_workspace(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="kcpg-service", role="species",
            species_privileges=True,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    app.state.director_mission_runtime = SimpleNamespace()
    response = TestClient(app).get(
        "/missions",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 403


def test_native_mission_timeline_rejects_unsigned_species_service_context(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    app = _build_director_app(monkeypatch)

    @app.middleware("http")
    async def platform_context_without_workspace(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="kcpg-service", role="species",
            species_privileges=True,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    app.state.director_mission_runtime = SimpleNamespace()
    response = TestClient(app).get(
        "/missions/mission-a/orchestration/timeline",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 403


def test_native_mission_runtime_accepts_only_signed_kcpg_human_actor_context(monkeypatch):
    import hashlib
    import hmac
    import time

    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    app = _build_director_app(monkeypatch)

    @app.middleware("http")
    async def species_service_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="kcpg-service", role="species",
            species_privileges=True,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    class FakeRuntime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return SimpleNamespace(
                version=1, status="admitted",
                state_snapshot={"task_assignments": {}, "engine_progress": {}, "pending_questions": {}, "budget": {}},
            )

        async def timeline(self, *, mission_id, workspace_id, limit):
            assert workspace_id == "ws-a"
            return [{"event_type": "mission.admitted"}]

    app.state.director_mission_runtime = FakeRuntime()
    timestamp = str(int(time.time() * 1000))
    request_id = "request-kcpg-runtime-001"
    workspace_id = "ws-a"
    actor_id = "human-operator-7"
    actor_role = "operator"
    canonical = "|".join((timestamp, request_id, workspace_id, actor_id, actor_role))
    signature = hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()

    response = TestClient(app).get(
        "/missions/mission-a/orchestration/timeline",
        headers={
            "Authorization": "Bearer valid-user-session",
            "X-Workspace-ID": workspace_id,
            "X-Correlation-ID": request_id,
            "X-KCPG-Context-Timestamp": timestamp,
            "X-KCPG-Context-Request-ID": request_id,
            "X-KCPG-Context-Workspace-ID": workspace_id,
            "X-KCPG-Context-Actor-ID": actor_id,
            "X-KCPG-Context-Actor-Role": actor_role,
            "X-KCPG-Context-Signature": signature,
        },
    )
    assert response.status_code == 200
    assert response.json()["workspace_id"] == workspace_id


def test_native_mission_assignment_endpoint_awaits_workspace_binding_and_calls_runtime(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    d = Director(supabase_client=None)
    app = create_app(d)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    d.tasks["task-a"] = SimpleNamespace(
        id="task-a", workspace_id="ws-a", mission_id="mission-a",
    )

    class FakeRuntime:
        class Store:
            async def get_workspace_task(self, **kwargs):
                assert kwargs == {
                    "task_id": "task-a",
                    "workspace_id": "ws-a",
                    "mission_id": "mission-a",
                }
                return {"payload": {"task_id": "task-a", "description": "mission task"}}

        store = Store()

        async def assign_task(self, **kwargs):
            assert kwargs["workspace_id"] == "ws-a"
            assert kwargs["task_id"] == "task-a"
            assert kwargs["director_id"] == "trusted-operator"
            return SimpleNamespace(version=7)

    app.state.director_mission_runtime = FakeRuntime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/assign",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "idempotency_key": "assign-api-test-001",
            "correlation_id": "correlation-api-test-001",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["mission_version"] == 7


def test_native_mission_execution_endpoint_awaits_workspace_binding_and_returns_contribution(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    d = Director(supabase_client=None)
    app = create_app(d)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    d.tasks["task-a"] = SimpleNamespace(
        id="task-a", workspace_id="ws-a", mission_id="mission-a",
    )

    class FakeRuntime:
        async def execute_approved_task(self, **kwargs):
            assert kwargs["workspace_id"] == "ws-a"
            assert kwargs["task_id"] == "task-a"
            return SimpleNamespace(
                engine_id="content_intelligence", status="completed",
                summary="Native contribution", confidence=0.9,
                evidence=({"ref": "evidence:one"},), limitations=(),
            )

    app.state.director_mission_runtime = FakeRuntime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/execute",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "engine_id": "content_intelligence",
            "objective": "Run the approved task",
            "inputs": {},
            "idempotency_prefix": "execute-api-test-001",
            "correlation_id": "correlation-api-test-001",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["summary"] == "Native contribution"


def test_native_mission_reconciliation_endpoint_uses_trusted_workspace_operator(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-recovery-operator", role="operator",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    director.tasks["task-recovery"] = SimpleNamespace(
        id="task-recovery", workspace_id="ws-a", mission_id="mission-a",
    )

    class FakeRuntime:
        async def reconcile_and_record_task_attempt(self, **kwargs):
            assert kwargs == {
                "mission_id": "mission-a",
                "workspace_id": "ws-a",
                "task_id": "task-recovery",
                "correlation_id": "reconcile-correlation-001",
            }
            return SimpleNamespace(
                attempt_id="attempt-recovery-001",
                engine_id="content_intelligence",
                status="unknown",
                authoritative=False,
                evidence_ref=None,
                result={},
            )

    app.state.director_mission_runtime = FakeRuntime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-recovery/reconcile",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"correlation_id": "reconcile-correlation-001"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "unknown"
    assert response.json()["authoritative"] is False
    assert response.json()["execution_authority_changed"] is False


def test_unsigned_species_service_cannot_approve_workspace_mission_task(monkeypatch):
    from services.director import Director, create_app
    from services.director.models import Task, Sector, Authority, Risk, Status

    d = Director(supabase_client=None)
    d.tasks["workspace-task"] = Task(
        id="workspace-task", sector=Sector.CONTENT, description="mission task",
        capability="self_diagnostic", authority=Authority.AUTO, risk=Risk.LOW,
        status=Status.APPROVAL, workspace_id="ws-a", mission_id="mission-a",
    )
    app = create_app(d)

    @app.middleware("http")
    async def species_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="kcpg-service", role="species",
            species_privileges=True,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    response = TestClient(app).post(
        "/tasks/workspace-task/approve",
        headers={"Authorization": "Bearer valid-user-session"},
        json={},
    )
    assert response.status_code == 403
    assert d.tasks["workspace-task"].approved_by is None


def test_native_mission_engine_message_routes_are_workspace_scoped_and_use_assigned_actor(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    d = Director(supabase_client=None)
    # Deliberately leave the process-local task cache empty: both message routes
    # must use the canonical workspace/mission task reader.
    app = create_app(d)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    class FakeRuntime:
        class Store:
            async def get_workspace_task(self, **kwargs):
                assert kwargs == {
                    "task_id": "task-a",
                    "workspace_id": "ws-a",
                    "mission_id": "mission-a",
                }
                return {
                    "payload": {
                        "task_id": "task-a",
                        "description": "mission task",
                        "capability": "self_diagnostic",
                        "workspace_id": "ws-a",
                        "mission_id": "mission-a",
                    }
                }

        store = Store()

        async def load_snapshot(self, *, mission_id, workspace_id):
            assert mission_id == "mission-a"
            assert workspace_id == "ws-a"
            return SimpleNamespace(
                version=4,
                state_snapshot={
                    "task_assignments": {"task-a": {"engine_id": "content_intelligence"}},
                    "pending_questions": {
                        "question-123": {
                            "task_id": "task-a",
                            "from_engine": "content_intelligence",
                            "to_engine": "meta_engine",
                        }
                    },
                },
            )

        async def ask_engine(self, **kwargs):
            assert kwargs["actor_engine_id"] == "content_intelligence"
            assert kwargs["recipient_engine_id"] == "meta_engine"
            return SimpleNamespace(
                version=5,
                state_snapshot={
                    "pending_questions": {"question-123": {"task_id": "task-a"}}
                },
            )

        async def answer_engine_question(self, **kwargs):
            assert kwargs["question_message_id"] == "question-123"
            return SimpleNamespace(
                engine_id="meta_engine", status="completed", summary="Independent review",
                confidence=0.88, evidence=({"ref": "review:evidence"},), limitations=(),
            )

    app.state.director_mission_runtime = FakeRuntime()
    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-user-session"}
    asked = client.post(
        "/missions/mission-a/orchestration/messages",
        headers=headers,
        json={
            "task_id": "task-a", "recipient_engine_id": "meta_engine",
            "question": "Challenge the source evidence.",
            "recipient_capability": "review.analyze",
            "message_id": "question-123", "idempotency_key": "question-idempotency-123",
            "correlation_id": "correlation-message-123", "round_number": 1,
        },
    )
    assert asked.status_code == 200
    assert asked.json()["from_engine"] == "content_intelligence"
    assert asked.json()["status"] == "pending_response"

    answered = client.post(
        "/missions/mission-a/orchestration/messages/question-123/answer",
        headers=headers,
        json={
            "answer_message_id": "answer-message-123",
            "idempotency_prefix": "answer-idempotency-123",
            "correlation_id": "correlation-message-123",
        },
    )
    assert answered.status_code == 200
    assert answered.json()["engine_id"] == "meta_engine"
    assert answered.json()["summary"] == "Independent review"


def test_native_mission_answer_route_allows_durable_replay_after_pending_question_clears(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app
    from services.director.models import Task, Sector, Authority, Risk, Status

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    d = Director(supabase_client=None)
    d.tasks["task-replay"] = Task(
        id="task-replay", sector=Sector.CONTENT, description="mission task",
        capability="self_diagnostic", authority=Authority.AUTO, risk=Risk.LOW,
        status=Status.APPROVAL, workspace_id="ws-a", mission_id="mission-a",
    )
    app = create_app(d)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    class FakeStore:
        async def find_event_by_message_id(self, **kwargs):
            assert kwargs["event_type"] == "engine.question.asked"
            assert kwargs["message_id"] == "question-replayed"
            return {"task_id": "task-replay"}

    class FakeRuntime:
        def __init__(self):
            self.store = FakeStore()
            self.answer_calls = 0

        async def load_snapshot(self, *, mission_id, workspace_id):
            return SimpleNamespace(version=9, state_snapshot={"pending_questions": {}})

        async def answer_engine_question(self, **kwargs):
            self.answer_calls += 1
            assert kwargs["question_message_id"] == "question-replayed"
            return SimpleNamespace(
                engine_id="meta_engine", status="completed", summary="Stored replay",
                confidence=0.8, evidence=({"ref": "review:stored"},), limitations=(),
            )

    runtime = FakeRuntime()
    app.state.director_mission_runtime = runtime
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/messages/question-replayed/answer",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "answer_message_id": "answer-replayed",
            "idempotency_prefix": "answer-replayed",
            "correlation_id": "correlation-replayed",
        },
    )

    assert response.status_code == 200
    assert response.json()["summary"] == "Stored replay"
    assert runtime.answer_calls == 1


def test_native_mission_question_reconciliation_is_operator_only_and_never_dispatches(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app
    from services.director.models import Task, Sector, Authority, Risk, Status

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    d = Director(supabase_client=None)
    d.tasks["task-reconcile"] = Task(
        id="task-reconcile", sector=Sector.CONTENT, description="mission task",
        capability="self_diagnostic", authority=Authority.AUTO, risk=Risk.LOW,
        status=Status.APPROVAL, workspace_id="ws-a", mission_id="mission-a",
    )
    app = create_app(d)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    class FakeStore:
        async def find_event_by_message_id(self, **kwargs):
            assert kwargs["event_type"] == "engine.question.asked"
            assert kwargs["message_id"] == "question-reconcile"
            return {"task_id": "task-reconcile"}

    class FakeRuntime:
        def __init__(self):
            self.store = FakeStore()
            self.pending = {"question-reconcile": {"task_id": "task-reconcile"}}
            self.calls = []

        async def load_snapshot(self, *, mission_id, workspace_id):
            return SimpleNamespace(
                version=len(self.calls) + 4,
                state_snapshot={"pending_questions": dict(self.pending)},
            )

        async def reconcile_engine_question(self, **kwargs):
            self.calls.append(kwargs)
            self.pending.clear()
            return SimpleNamespace(version=len(self.calls) + 4)

    runtime = FakeRuntime()
    app.state.director_mission_runtime = runtime
    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-user-session"}
    body = {
        "resolution": "answered",
        "answer": "The operator verified the source externally.",
        "reason": "External verification completed.",
        "idempotency_key": "reconcile-question-idempotency",
        "correlation_id": "reconcile-correlation-id",
    }

    first = client.post(
        "/missions/mission-a/orchestration/messages/question-reconcile/reconcile",
        headers=headers,
        json=body,
    )
    assert first.status_code == 200
    assert first.json()["engine_dispatched"] is False
    assert first.json()["execution_authority_changed"] is False
    assert first.json()["mission_version"] == 5
    assert runtime.calls[0]["operator_id"] == "trusted-operator"

    replayed = client.post(
        "/missions/mission-a/orchestration/messages/question-reconcile/reconcile",
        headers=headers,
        json=body,
    )
    assert replayed.status_code == 200
    assert replayed.json()["mission_version"] == 6
    assert len(runtime.calls) == 2


def test_native_mission_agent_execute_replay_skips_follow_up_assessment(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app
    from services.director.models import Task, Sector, Authority, Risk, Status

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    d = Director(supabase_client=None)
    d.tasks["task-agent-replay"] = Task(
        id="task-agent-replay", sector=Sector.CONTENT, description="mission task",
        capability="self_diagnostic", authority=Authority.AUTO, risk=Risk.LOW,
        status=Status.APPROVAL, workspace_id="ws-a", mission_id="mission-a",
    )
    app = create_app(d)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    async def fail_if_assessed(**kwargs):
        raise AssertionError("replayed agent execution must not reassess the swarm")

    monkeypatch.setattr("services.director.api.assess_swarm_roster", fail_if_assessed)

    class FakeStore:
        async def get_workspace_task(self, **kwargs):
            return {
                "id": "task-agent-replay",
                "status": "approved",
                "payload": {
                    "description": "Mission task objective.",
                    "capability": "research.analyze",
                    "success_criteria": ["Return evidence."],
                    "depends_on": [],
                },
            }

    class FakeRuntime:
        def __init__(self):
            self.store = FakeStore()
            self.calls = []

        async def load_snapshot(self, *, mission_id, workspace_id):
            return SimpleNamespace(
                version=4,
                state_snapshot={"agents": {
                    "agent-replay": {
                        "task_id": "task-agent-replay",
                        "engine_id": "content_intelligence",
                        "capability": "research.analyze",
                        "status": "completed",
                    },
                }},
            )

        async def execute_agent(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(
                status="completed",
                source_metadata={"replayed": True},
            )

    runtime = FakeRuntime()
    app.state.director_mission_runtime = runtime
    client = TestClient(app)

    response = client.post(
        "/missions/mission-a/orchestration/agents/agent-replay/execute",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "idempotency_prefix": "agent-replay-idempotency",
            "correlation_id": "agent-replay-correlation",
        },
    )
    assert response.status_code == 200
    assert response.json()["replayed"] is True
    assert response.json()["execution_started"] is False
    assert response.json()["follow_up"]["status"] == "replayed"
    assert len(runtime.calls) == 1


def test_native_mission_task_rejection_is_journalled_through_runtime(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app
    from services.director.models import Task, Sector, Authority, Risk, Status

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    d = Director(supabase_client=None)
    d.tasks["task-cancel"] = Task(
        id="task-cancel", sector=Sector.CONTENT, description="mission task",
        capability="self_diagnostic", authority=Authority.AUTO, risk=Risk.LOW,
        status=Status.APPROVAL, workspace_id="ws-a", mission_id="mission-a",
    )
    app = create_app(d)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    class FakeStore:
        async def get_workspace_task(self, **kwargs):
            assert kwargs["task_id"] == "task-cancel"
            assert kwargs["workspace_id"] == "ws-a"
            assert kwargs["mission_id"] == "mission-a"
            return {
                "status": "cancelled",
                "payload": {"status": "cancelled", "error": "Rejected by trusted-operator: Evidence was insufficient"},
            }

    class FakeRuntime:
        store = FakeStore()

        async def cancel_task(self, **kwargs):
            assert kwargs["mission_id"] == "mission-a"
            assert kwargs["workspace_id"] == "ws-a"
            assert kwargs["task_id"] == "task-cancel"
            assert kwargs["operator_id"] == "trusted-operator"
            assert kwargs["reason"].startswith("Rejected by trusted-operator:")
            assert kwargs["idempotency_key"].startswith("director-task-cancel:")
            return SimpleNamespace(version=8)

    app.state.director_mission_runtime = FakeRuntime()
    response = TestClient(app).post(
        "/tasks/task-cancel/reject",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"reason": "Evidence was insufficient"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"
    assert response.json()["error"] == "Rejected by trusted-operator: Evidence was insufficient"
    assert d.tasks["task-cancel"].status == Status.CANCELLED


def test_already_approved_retry_rechecks_canonical_persistence_before_journaling(monkeypatch):
    import asyncio
    from datetime import datetime, timezone
    from services.director import Director, create_app
    from services.director.models import Authority, Risk, Sector, Status, Task

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    d = Director(supabase_client=None)
    task = Task(
        id="approval-retry-task",
        sector=Sector.CONTENT,
        description="approval retry",
        capability="self_diagnostic",
        authority=Authority.SUGGEST,
        risk=Risk.LOW,
        status=Status.APPROVED,
        approved_at=datetime.now(timezone.utc),
        approved_by="trusted-user-123",
        workspace_id="ws-a",
        mission_id="mission-a",
    )
    d.tasks[task.id] = task

    saves = []
    async def save_task(candidate):
        saves.append((candidate.status, candidate.approved_by, candidate.approved_at))
        await asyncio.sleep(0)
        return True
    d.store.save_task = save_task

    class RuntimeStore:
        async def get_workspace_task(self, **kwargs):
            return {
                "status": "approved",
                "payload": {
                    "approved_by": "trusted-user-123",
                    "approved_at": task.approved_at.isoformat(),
                },
            }

    class Runtime:
        def __init__(self):
            self.calls = []
            self.store = RuntimeStore()
        async def approve_task(self, **kwargs):
            self.calls.append(kwargs)
            return None

    runtime = Runtime()
    app = create_app(d)
    app.state.director_mission_runtime = runtime

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-user-123",
            role="owner", species_privileges=False, principal_type="human", auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    response = TestClient(app).post(
        f"/tasks/{task.id}/approve",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"actor": "untrusted-body-actor"},
    )
    assert response.status_code == 200
    assert saves == []
    assert len(runtime.calls) == 1


def test_already_approved_retry_does_not_journal_when_canonical_save_is_unacknowledged(monkeypatch):
    from datetime import datetime, timezone
    from services.director import Director, create_app
    from services.director.models import Authority, Risk, Sector, Status, Task

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    d = Director(supabase_client=None)
    task = Task(
        id="approval-retry-unacknowledged",
        sector=Sector.CONTENT,
        description="approval retry",
        capability="self_diagnostic",
        authority=Authority.SUGGEST,
        risk=Risk.LOW,
        status=Status.APPROVED,
        approved_at=datetime.now(timezone.utc),
        approved_by="trusted-user-123",
        workspace_id="ws-a",
        mission_id="mission-a",
    )
    d.tasks[task.id] = task

    saves = []
    async def save_task(candidate):
        saves.append(candidate.id)
        return False
    d.store.save_task = save_task

    class RuntimeStore:
        async def get_workspace_task(self, **kwargs):
            return None

    class Runtime:
        calls = 0
        store = RuntimeStore()
        async def approve_task(self, **kwargs):
            self.calls += 1
            return None

    runtime = Runtime()
    app = create_app(d)
    app.state.director_mission_runtime = runtime

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-user-123",
            role="owner", species_privileges=False, principal_type="human", auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    response = TestClient(app).post(
        f"/tasks/{task.id}/approve",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"actor": "untrusted-body-actor"},
    )
    assert response.status_code == 503
    assert saves == []
    assert runtime.calls == 1
    assert task.status == Status.APPROVED


def test_concurrent_same_actor_approval_retries_each_acknowledge_canonical_store(monkeypatch):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timezone
    from services.director import Director, create_app
    from services.director.models import Authority, Risk, Sector, Status, Task

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    d = Director(supabase_client=None)
    task = Task(
        id="approval-concurrent-retry",
        sector=Sector.CONTENT,
        description="concurrent approval retry",
        capability="self_diagnostic",
        authority=Authority.SUGGEST,
        risk=Risk.LOW,
        status=Status.APPROVED,
        approved_at=datetime.now(timezone.utc),
        approved_by="trusted-user-123",
        workspace_id="ws-a",
        mission_id="mission-a",
    )
    d.tasks[task.id] = task

    saves = []
    async def save_task(candidate):
        saves.append(candidate.id)
        await asyncio.sleep(0.03)
        return True
    d.store.save_task = save_task

    class RuntimeStore:
        async def get_workspace_task(self, **kwargs):
            return {
                "status": "approved",
                "payload": {
                    "approved_by": "trusted-user-123",
                    "approved_at": task.approved_at.isoformat(),
                },
            }

    class Runtime:
        def __init__(self):
            self.calls = []
            self.store = RuntimeStore()
        async def approve_task(self, **kwargs):
            self.calls.append(kwargs)
            return None

    runtime = Runtime()
    app = create_app(d)
    app.state.director_mission_runtime = runtime

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-user-123",
            role="owner", species_privileges=False, principal_type="human", auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    def submit_approval():
        with TestClient(app) as client:
            return client.post(
                f"/tasks/{task.id}/approve",
                headers={"Authorization": "Bearer valid-user-session"},
                json={"actor": "untrusted-body-actor"},
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: submit_approval(), range(2)))

    assert [response.status_code for response in responses] == [200, 200]
    assert saves == []
    assert len(runtime.calls) == 2



def test_legacy_non_mission_task_approval_keeps_existing_persistence_path(monkeypatch):
    from services.director import Director, create_app
    from services.director.models import Authority, Risk, Sector, Status, Task

    monkeypatch.delenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", raising=False)
    director = Director(supabase_client=None)
    task = Task(
        id="legacy-non-mission-approval",
        sector=Sector.CONTENT,
        description="legacy task approval compatibility",
        capability="self_diagnostic",
        authority=Authority.SUGGEST,
        risk=Risk.LOW,
        status=Status.APPROVAL,
        workspace_id="ws-legacy",
    )
    director.tasks[task.id] = task
    persisted = []

    async def save_task(candidate):
        persisted.append({
            "id": candidate.id,
            "status": candidate.status,
            "approved_by": candidate.approved_by,
            "approved_at": candidate.approved_at,
        })
        return True

    director.store.save_task = save_task
    app = create_app(director)

    @app.middleware("http")
    async def trusted_workspace_operator(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-legacy",
            principal_id="trusted-legacy-operator",
            role="operator",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    response = TestClient(app).post(
        f"/tasks/{task.id}/approve",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"actor": "attacker-controlled-body-actor"},
    )

    assert response.status_code == 200, response.text
    assert len(persisted) == 1
    assert persisted[0]["id"] == task.id
    assert persisted[0]["status"] == Status.APPROVED
    assert persisted[0]["approved_by"] == "trusted-legacy-operator"
    assert persisted[0]["approved_at"] is not None
    assert response.json()["approved_by"] == "trusted-legacy-operator"
    assert task.status == Status.APPROVED
    assert task.approved_by == "trusted-legacy-operator"
    assert task.approved_at is not None



def test_decision_evaluation_requires_platform_scope(monkeypatch):
    app = _workspace_context_app(monkeypatch, workspace_id="ws-a", role="owner")
    response = TestClient(app).get(
        "/evaluation",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 403


def test_decision_evaluation_is_available_to_platform_operator(monkeypatch):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    from services.director import Director, create_app

    director = Director(supabase_client=None)
    director.evaluate_decisions = lambda limit=100: {"limit": limit, "scope": "platform"}
    app = create_app(director)
    response = TestClient(app).get(
        "/evaluation?limit=25",
        headers={"Authorization": "Bearer master-test-token"},
    )
    assert response.status_code == 200
    assert response.json() == {"limit": 25, "scope": "platform"}


def test_workspace_mission_graph_reads_canonical_rows_after_restart(monkeypatch):
    import asyncio

    from services.director import Director, create_app
    from services.director.models import Authority, Risk, Sector, Task

    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-user-123", role="viewer",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    def workspace_task(task_id, depends_on=None):
        return Task(
            id=task_id, sector=Sector.SELF, description=task_id,
            capability="self_diagnostic", authority=Authority.SUGGEST,
            risk=Risk.LOW, workspace_id="ws-a", mission_id="mission-a",
            depends_on=list(depends_on or []),
        )

    asyncio.run(director.store.save_task(workspace_task("task-a")))
    asyncio.run(director.store.save_task(workspace_task("task-b", ["task-a"])))
    # Simulate a process restart: startup restore is platform-scoped, so the
    # in-memory scheduling map holds no workspace task.
    director.tasks = {}

    response = TestClient(app).get(
        "/missions/graph?mission_id=mission-a",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["storage_scope"] == "canonical_workspace_tasks"
    assert {node["task_id"] for node in payload["nodes"]} == {"task-a", "task-b"}
    assert payload["edges"] == [
        {"prerequisite": "task-a", "dependent": "task-b", "resolved": True}
    ]
    assert director.tasks == {}


def test_workspace_mission_graph_fails_closed_when_store_is_unavailable(monkeypatch):
    from services.director import Director, create_app

    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-user-123", role="viewer",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    class UnavailableStore:
        async def list_workspace_tasks(self, *, workspace_id, limit=2000):
            raise ConnectionError("supabase unavailable")

    director.store = UnavailableStore()

    response = TestClient(app).get(
        "/missions/graph",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Mission graph is temporarily unavailable"


def test_workspace_mission_task_listing_reads_canonical_rows_after_restart(monkeypatch):
    import asyncio

    from services.director import Director, create_app
    from services.director.models import Authority, Risk, Sector, Status, Task

    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-user-123", role="viewer",
            species_privileges=False,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    task = Task(
        id="task-a", sector=Sector.SELF, description="Inspect canonical task state",
        capability="self_diagnostic", authority=Authority.SUGGEST,
        risk=Risk.LOW, workspace_id="ws-a", mission_id="mission-a",
    )
    task.status = Status.APPROVED
    task.approved_by = "operator-1"
    asyncio.run(director.store.save_task(task))
    # Simulate a process restart: startup restore is platform-scoped.
    director.tasks = {}

    response = TestClient(app).get(
        "/missions/mission-a/orchestration/tasks",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["storage_scope"] == "canonical_workspace_tasks"
    assert payload["mission_id"] == "mission-a"
    assert payload["task_count"] == 1
    assert payload["tasks"][0]["task_id"] == "task-a"
    assert payload["tasks"][0]["status"] == Status.APPROVED.value
    assert payload["tasks"][0]["approved_by"] == "operator-1"
    assert director.tasks == {}


def test_workspace_mission_task_listing_fails_closed_when_store_is_unavailable(monkeypatch):
    from services.director import Director, create_app

    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-user-123", role="viewer",
            species_privileges=False,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    class UnavailableStore:
        async def list_workspace_tasks(self, *, workspace_id, limit=2000):
            raise ConnectionError("supabase unavailable")

    director.store = UnavailableStore()

    response = TestClient(app).get(
        "/missions/mission-a/orchestration/tasks",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Mission tasks are temporarily unavailable"


def test_native_mission_handoff_request_is_operator_gated(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="viewer-user", role="viewer",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    director.tasks["task-a"] = SimpleNamespace(
        id="task-a", workspace_id="ws-a", mission_id="mission-a",
    )
    app.state.director_mission_runtime = SimpleNamespace()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/handoff",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "to_engine_id": "meta_engine",
            "reason": "Specialist review required",
            "idempotency_key": "handoff-api-001",
            "correlation_id": "correlation-api-001",
        },
    )
    assert response.status_code == 403


def test_native_mission_handoff_request_derives_owner_from_assignment(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    director.tasks["task-a"] = SimpleNamespace(
        id="task-a", workspace_id="ws-a", mission_id="mission-a",
    )
    calls = []

    class FakeRuntime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            assert (workspace_id, mission_id) == ("ws-a", "mission-a")
            return SimpleNamespace(
                version=3, status="running",
                state_snapshot={
                    "task_assignments": {
                        "task-a": {"engine_id": "content_intelligence", "capability": "research.analyze"}
                    },
                    "pending_handoffs": {},
                },
            )

        async def request_handoff(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                version=4, status="running",
                state_snapshot={"pending_handoffs": {"task-a": "meta_engine"}},
            )

    app.state.director_mission_runtime = FakeRuntime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/handoff",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "to_engine_id": "meta_engine",
            "reason": "Specialist review required",
            "idempotency_key": "handoff-api-001",
            "correlation_id": "correlation-api-001",
            "actor_engine_id": "forged-engine",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["from_engine"] == "content_intelligence"
    assert payload["to_engine"] == "meta_engine"
    assert payload["pending_handoff"] == "meta_engine"
    assert payload["requested_by"] == "trusted-operator"
    assert payload["handoff_accepted"] is False
    assert payload["adapter_invoked"] is False
    assert payload["execution_authority_changed"] is False
    assert calls == [{
        "mission_id": "mission-a",
        "workspace_id": "ws-a",
        "task_id": "task-a",
        "operator_id": "trusted-operator",
        "actor_engine_id": "content_intelligence",
        "to_engine_id": "meta_engine",
        "reason": "Specialist review required",
        "idempotency_key": "handoff-api-001",
        "correlation_id": "correlation-api-001",
    }]


def test_native_mission_handoff_acceptance_derives_recipient_from_pending_state(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    director.tasks["task-a"] = SimpleNamespace(
        id="task-a", workspace_id="ws-a", mission_id="mission-a",
    )
    calls = []

    class FakeRuntime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return SimpleNamespace(
                version=4, status="running",
                state_snapshot={"pending_handoffs": {"task-a": "meta_engine"}},
            )

        async def accept_handoff(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                version=5, status="running",
                state_snapshot={"task_status": {"task-a": "approval_required"}, "pending_handoffs": {}},
            )

    app.state.director_mission_runtime = FakeRuntime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/handoff/accept",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "idempotency_key": "handoff-accept-api-001",
            "correlation_id": "correlation-api-001",
            "actor_engine_id": "forged-engine",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["to_engine"] == "meta_engine"
    assert payload["task_status"] == "approval_required"
    assert payload["handoff_accepted"] is True
    assert payload["adapter_invoked"] is False
    assert calls[0]["actor_engine_id"] == "meta_engine"
    assert calls[0]["operator_id"] == "trusted-operator"
    assert calls[0]["task_id"] == "task-a"
    assert payload["accepted_by"] == "trusted-operator"


def test_native_mission_handoff_acceptance_replays_after_pending_state_is_cleared(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    director.tasks["task-a"] = SimpleNamespace(
        id="task-a", workspace_id="ws-a", mission_id="mission-a",
    )
    calls = []
    event_queries = []

    async def find_event(**kwargs):
        event_queries.append(kwargs)
        return {
            "event_type": "task.handoff.accepted",
            "actor_type": "operator",
            "actor_id": "trusted-operator",
            "recipient_type": "engine",
            "recipient_id": "meta_engine",
            "payload": {"engine_id": "meta_engine"},
            "task_id": "task-a",
            "idempotency_key": "handoff-accept-replay-api",
        }

    class FakeRuntime:
        store = SimpleNamespace(find_event=find_event)

        async def load_snapshot(self, *, mission_id, workspace_id):
            return SimpleNamespace(
                version=5, status="running",
                state_snapshot={
                    "pending_handoffs": {},
                    "task_status": {"task-a": "approval_required"},
                },
            )

        async def accept_handoff(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                version=5, status="running",
                state_snapshot={"task_status": {"task-a": "approval_required"}, "pending_handoffs": {}},
            )

    app.state.director_mission_runtime = FakeRuntime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/handoff/accept",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "idempotency_key": "handoff-accept-replay-api",
            "correlation_id": "correlation-api-replay",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["handoff_accepted"] is True
    assert response.json()["to_engine"] == "meta_engine"
    assert calls == [{
        "mission_id": "mission-a",
        "workspace_id": "ws-a",
        "task_id": "task-a",
        "operator_id": "trusted-operator",
        "actor_engine_id": "meta_engine",
        "idempotency_key": "handoff-accept-replay-api",
        "correlation_id": "correlation-api-replay",
    }]
    assert event_queries == [{
        "mission_id": "mission-a",
        "scope_type": "workspace",
        "workspace_id": "ws-a",
        "idempotency_key": "handoff-accept-replay-api",
        "event_type": "task.handoff.accepted",
        "task_id": "task-a",
    }]


@pytest.mark.parametrize(
    ("route_suffix", "payload"),
    [
        (
            "handoff",
            {
                "to_engine_id": "meta_engine",
                "reason": "Specialist review required",
                "idempotency_key": "missing-principal-request",
                "correlation_id": "missing-principal-correlation",
            },
        ),
        (
            "handoff/accept",
            {
                "idempotency_key": "missing-principal-accept",
                "correlation_id": "missing-principal-correlation",
            },
        ),
    ],
)
def test_native_mission_handoff_requires_trusted_human_principal(
    monkeypatch, route_suffix, payload
):
    from types import SimpleNamespace
    from services.director import Director, create_app

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def workspace_without_principal(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", role="owner", species_privileges=False, principal_type="human", auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    director.tasks["task-a"] = SimpleNamespace(
        id="task-a", workspace_id="ws-a", mission_id="mission-a",
    )

    class FakeRuntime:
        async def load_snapshot(self, **kwargs):
            raise AssertionError("runtime must not be called without trusted human principal")

    app.state.director_mission_runtime = FakeRuntime()
    response = TestClient(app).post(
        f"/missions/mission-a/orchestration/tasks/task-a/{route_suffix}",
        headers={"Authorization": "Bearer valid-user-session"},
        json=payload,
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "A verified human workspace operator is required"


def test_native_mission_handoff_acceptance_requires_pending_handoff(monkeypatch):
    from types import SimpleNamespace
    from services.director import Director, create_app

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    director.tasks["task-a"] = SimpleNamespace(
        id="task-a", workspace_id="ws-a", mission_id="mission-a",
    )

    class FakeRuntime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return SimpleNamespace(
                version=4, status="running",
                state_snapshot={"pending_handoffs": {}},
            )

    app.state.director_mission_runtime = FakeRuntime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/handoff/accept",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "idempotency_key": "handoff-accept-api-002",
            "correlation_id": "correlation-api-001",
        },
    )
    assert response.status_code == 409


def test_mission_runtime_mutations_require_verified_human_workspace_operator():
    from fastapi import HTTPException
    from services.director.api import _require_human_workspace_operator_context

    human = SimpleNamespace(
        principal_id="human-123",
        principal_type="human",
        auth_method="supabase_jwt",
        workspace_id="ws-a",
        role="operator",
        species_privileges=False,
    )
    assert _require_human_workspace_operator_context(human, "ws-a") == "human-123"

    machine_token = SimpleNamespace(
        principal_id="workspace-api-key",
        principal_type="machine",
        auth_method="workspace_token",
        workspace_id="ws-a",
        role="owner",
        species_privileges=False,
    )
    with pytest.raises(HTTPException) as exc:
        _require_human_workspace_operator_context(machine_token, "ws-a")
    assert exc.value.status_code == 403

    service_principal = SimpleNamespace(
        principal_id="gateway-service",
        principal_type="machine",
        auth_method="python_service",
        workspace_id="ws-a",
        role="species",
        species_privileges=True,
    )
    with pytest.raises(HTTPException) as exc:
        _require_human_workspace_operator_context(service_principal, "ws-a")
    assert exc.value.status_code == 403

    cross_workspace_human = SimpleNamespace(**{
        **human.__dict__, "workspace_id": "ws-b"
    })
    with pytest.raises(HTTPException) as exc:
        _require_human_workspace_operator_context(cross_workspace_human, "ws-a")
    assert exc.value.status_code == 403

    viewer = SimpleNamespace(**{**human.__dict__, "role": "viewer"})
    with pytest.raises(HTTPException) as exc:
        _require_human_workspace_operator_context(viewer, "ws-a")
    assert exc.value.status_code == 403



def test_advisory_swarm_workload_accepts_verified_agent_context_and_live_scope():
    from services.director.api import _require_human_or_advisory_swarm_director_context

    agent_context = SimpleNamespace(
        principal_id="director-agent",
        workspace_id="ws-a",
        role="operator",
        species_privileges=False,
        principal_type="agent",
        auth_method="workload_token",
    )
    valid_identity = SimpleNamespace(valid=True)
    workload = SimpleNamespace(
        agent_id="director-agent",
        workspace_id="ws-a",
        actor_type="agent",
        scopes=frozenset({"director:swarm"}),
    )

    assert _require_human_or_advisory_swarm_director_context(
        agent_context, valid_identity, workload, "ws-a"
    ) == "director-agent"

    # Human operators retain their existing path without attaching an agent principal.
    human_context = SimpleNamespace(
        principal_id="human-owner",
        workspace_id="ws-a",
        role="owner",
        species_privileges=False,
        principal_type="human",
        auth_method="supabase_jwt",
    )
    assert _require_human_or_advisory_swarm_director_context(
        human_context, valid_identity, None, "ws-a"
    ) == "human-owner"


def test_advisory_swarm_workload_rejects_cross_workspace_and_missing_scope():
    from fastapi import HTTPException
    from services.director.api import _require_human_or_advisory_swarm_director_context

    agent_context = SimpleNamespace(
        principal_id="director-agent",
        workspace_id="ws-a",
        role="operator",
        species_privileges=False,
        principal_type="agent",
        auth_method="workload_token",
    )
    identity = SimpleNamespace(valid=True)
    for workload in (
        SimpleNamespace(
            agent_id="director-agent", workspace_id="ws-b", actor_type="agent",
            scopes=frozenset({"director:swarm"}),
        ),
        SimpleNamespace(
            agent_id="director-agent", workspace_id="ws-a", actor_type="agent",
            scopes=frozenset({"director:read"}),
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            _require_human_or_advisory_swarm_director_context(
                agent_context, identity, workload, "ws-a"
            )
        assert exc.value.status_code == 403


def _editorial_draft_test_runtime(*, include_kb_evidence=True):
    mission_id = "mission-editorial-a"
    workspace_id = "ws-a"
    kb_task_id = "task-kb-a"
    draft_task_id = "task-draft-a"
    kb_evidence = ([{
        "ref": "kdo-kb:brand.reliability.v1",
        "title": "Reliability objectives",
    }] if include_kb_evidence else [])
    state = {
        "authority": "none",
        "advisory_only": True,
        "external_actions_authorized": False,
        "task_ids": [kb_task_id, draft_task_id],
        "agents": {
            "agent-kb": {
                "task_id": kb_task_id,
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
                "status": "completed",
                "contribution": {
                    "status": "completed",
                    "authority": "none",
                    "side_effect_class": "advisory_only",
                    "summary": (
                        "KB_TOPIC: Reliability objectives\n"
                        "KB_SOURCE_MATERIAL:\nInternal knowledge material"
                    ),
                    "evidence": kb_evidence,
                },
            },
            "agent-draft": {
                "task_id": draft_task_id,
                "engine_id": "content_drafting",
                "capability": "content.draft_text",
                "status": "completed",
                "contribution": {
                    "status": "completed",
                    "authority": "none",
                    "side_effect_class": "advisory_only",
                    "summary": "Measure the user journey, not only individual services.",
                    "findings": ["Caption is grounded in the retrieved knowledge."],
                    "recorded_at": "2026-12-15T16:28:21+00:00",
                },
            },
        },
    }
    rows = {
        kb_task_id: {
            "status": "planned",
            "payload": {
                "id": kb_task_id, "mission_id": mission_id, "status": "planned",
                "workspace_id": workspace_id, "scope_type": "workspace",
                "brand_id": "brand-a", "authority": "none", "advisory_only": True,
                "execution_authority_granted": False, "external_actions_authorized": False,
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
            },
        },
        draft_task_id: {
            "status": "planned",
            "payload": {
                "id": draft_task_id, "mission_id": mission_id, "status": "planned",
                "workspace_id": workspace_id, "scope_type": "workspace",
                "brand_id": "brand-a", "engine_id": "content_drafting",
                "capability": "content.draft_text", "depends_on": [kb_task_id],
                "authority": "none", "advisory_only": True,
                "execution_authority_granted": False,
                "external_actions_authorized": False,
            },
        },
    }

    class FakeStore:
        async def get_workspace_task(self, *, task_id, workspace_id, mission_id):
            if workspace_id != "ws-a" or mission_id != "mission-editorial-a":
                return None
            return rows.get(task_id)

    class FakeRuntime:
        store = FakeStore()

        async def load_snapshot(self, *, mission_id, workspace_id):
            assert mission_id == mission_id_value
            assert workspace_id == "ws-a"
            return SimpleNamespace(status="partial", phase="review", state_snapshot=state)

    mission_id_value = mission_id
    return FakeRuntime()


def test_director_mission_editorial_draft_staging_is_human_scoped_and_idempotent(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    app = _workspace_context_app(monkeypatch, workspace_id="ws-a", role="owner")
    app.state.director_mission_runtime = _editorial_draft_test_runtime()

    class FakeDraftStore:
        def __init__(self):
            self.items = {}

        async def set(self, draft_id, data):
            self.items[draft_id] = {"id": draft_id, **data}
            return self.items[draft_id]

    draft_store = FakeDraftStore()
    app.state.director_editorial_draft_store = draft_store
    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-user-session"}

    first = client.post(
        "/missions/mission-editorial-a/editorial-draft", headers=headers
    )
    second = client.post(
        "/missions/mission-editorial-a/editorial-draft", headers=headers
    )

    assert first.status_code == 200
    assert second.status_code == 200
    body = first.json()
    assert body["status"] == "review_required"
    assert body["draft_id"] == second.json()["draft_id"]
    assert body["draft"]["workspace_id"] == "ws-a"
    assert body["draft"]["brand_id"] == "brand-a"
    assert body["draft"]["topic"] == "Reliability objectives"
    assert body["draft"]["channel"] == "facebook"
    assert body["draft"]["editorial_review"]["status"] == "pending"
    assert body["draft"]["approval_granted"] is False
    assert body["draft"]["publish_authorized"] is False
    assert body["task_approved"] is False
    assert body["execution_authority_granted"] is False
    assert body["publish_authorized"] is False
    assert len(draft_store.items) == 1


def test_director_mission_editorial_draft_requires_completed_kb_evidence(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    app = _workspace_context_app(monkeypatch, workspace_id="ws-a", role="owner")
    app.state.director_mission_runtime = _editorial_draft_test_runtime(
        include_kb_evidence=False
    )

    class FakeDraftStore:
        def __init__(self):
            self.items = {}

        async def set(self, draft_id, data):
            self.items[draft_id] = data
            return data

    draft_store = FakeDraftStore()
    app.state.director_editorial_draft_store = draft_store
    response = TestClient(app).post(
        "/missions/mission-editorial-a/editorial-draft",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 409
    assert draft_store.items == {}


def test_scheduled_source_job_lookup_uses_automation_slot_key_not_director_inbox_key():
    from services.director.api import _scheduled_source_job_lookup_identity

    source_job = {
        "automation_job_id": "automation-job-a",
        "brand_id": "brand-a",
        "automation_job_idempotency_key": "brand-a-slot-a",
        "idempotency_key": "scheduled-content:brand-a-slot-a",
    }

    assert _scheduled_source_job_lookup_identity(source_job, "ws-a") == {
        "automation_job_id": "automation-job-a",
        "workspace_id": "ws-a",
        "brand_id": "brand-a",
        "idempotency_key": "brand-a-slot-a",
    }
    # The inbox identity remains a separate value for event/request idempotency.
    assert source_job["idempotency_key"] == "scheduled-content:brand-a-slot-a"
