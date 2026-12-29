"""Adaptive workforce composition on the admitted mission dispatch seam.

These tests exercise the real Director route
(``POST /missions/{id}/orchestration/swarm/assess``) and the real
``MissionOrchestrationRuntime``. They prove that machine workload dispatch can
ask the Director to compose an advisory roster from the live mission and the
authorised capability catalogue rather than only replaying a precomputed
``candidate_assignments`` roster, without adding execution, publishing or
external-action authority.

The seam is gated by
``KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED`` and constrained to the
canonical per-task ``allowed_specialists``, the persisted workspace admission
policy and the live workspace-scoped adapter registry.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from services.director.api import (
    _require_human_or_advisory_swarm_director_context,
)
from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.state_machine import MissionStateMachine
from services.director.scheduled_mission_processor import (
    ScheduledMissionProposalProcessor,
)
from services.director.workforce import (
    CapabilityInferenceResult,
    CapabilityRequirement,
    canonical_evidence_refs,
)
from services.director_workload_identity_client import DirectorWorkloadClient
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore
from tests.workforce_support import workspace_manifest

DRAFT_TASK_ID = "task-adaptive-draft"


class WorkspaceFakeAdapter(FakeNativeAdapter):
    scope_type = "workspace"


def _seed() -> str:
    import base64
    import os

    return base64.b64encode(os.urandom(32)).decode("ascii")


# ── Fixtures ────────────────────────────────────────────────────────────────


def _store(
    *,
    publish_content: bool = False,
    deny_drafting: bool = False,
    omit_capability: bool = False,
    draft_scope: list[dict] | None = None,
) -> MemoryMissionStore:
    store = MemoryMissionStore()
    store.row["task_ids"] = [store.task_id, DRAFT_TASK_ID]
    store.row["state_snapshot"] = MissionStateMachine.initial_state(
        [store.task_id, DRAFT_TASK_ID]
    )
    store.task["payload"]["description"] = "Research the campaign evidence"
    store.task["payload"]["capability"] = "research.analyze"
    store.task["payload"]["allowed_specialists"] = [
        {"engine_id": "content_intelligence", "capability": "research.analyze"}
    ]
    store.extra_tasks[DRAFT_TASK_ID] = {
        "id": DRAFT_TASK_ID,
        "scope_type": "workspace",
        "workspace_id": store.workspace_id,
        "status": "approval_required",
        "payload": {
            "id": DRAFT_TASK_ID,
            "scope_type": "workspace",
            "workspace_id": store.workspace_id,
            "mission_id": store.mission_id,
            "status": "approval_required",
            "description": "Draft the campaign brief",
            "capability": "content.draft_text",
            "allowed_specialists": draft_scope or [
                {"engine_id": "content_drafting", "capability": "content.draft_text"}
            ],
        },
    }
    if publish_content:
        store.task["payload"].update({
            "description": "Retrieve the brand Knowledge Base material",
            "capability": "knowledge.retrieve_brand_material",
            "allowed_specialists": [
                {"engine_id": "knowledge_base", "capability": "knowledge.retrieve_brand_material"}
            ],
        })
        store.workspace_admission_policy["allowed_specialists"].append(
            {"engine_id": "knowledge_base", "capability": "knowledge.retrieve_brand_material"}
        )
    if omit_capability:
        for payload in (
            store.task["payload"],
            store.extra_tasks[DRAFT_TASK_ID]["payload"],
        ):
            payload.pop("capability", None)
    if deny_drafting:
        store.workspace_admission_policy["allowed_specialists"] = [
            {"engine_id": "content_intelligence", "capability": "research.analyze"}
        ]
    return store


def _runtime(store: MemoryMissionStore, *, include_research: bool = True) -> MissionOrchestrationRuntime:
    registry = AdapterRegistry()
    adapters: list[FakeNativeAdapter] = []
    if include_research:
        adapters.append(WorkspaceFakeAdapter("content_intelligence", "Research completed."))
    adapters.append(
        WorkspaceFakeAdapter(
            "content_drafting", "Draft completed.", capability="content.draft_text"
        )
    )
    adapters.append(
        WorkspaceFakeAdapter(
            "knowledge_base",
            "Knowledge Base material retrieved.",
            capability="knowledge.retrieve_brand_material",
        )
    )
    for adapter in adapters:
        registry.register(
            adapter,
            manifest=workspace_manifest(
                adapter.engine_id, tuple(sorted(adapter.capabilities))
            ),
        )
    return MissionOrchestrationRuntime(
        store=store, adapters=registry, task_state_callback=lambda *args: None
    )


def _build_app(
    monkeypatch,
    runtime: MissionOrchestrationRuntime,
    *,
    machine: bool = False,
    swarm_scope: bool = True,
    adaptive_flag: bool = True,
):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    if adaptive_flag:
        monkeypatch.setenv("KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED", "true")
    else:
        monkeypatch.delenv(
            "KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED", raising=False
        )
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def canonical_context(request, call_next):
        if machine:
            request.state.request_context = SimpleNamespace(
                workspace_id=runtime.store.workspace_id,
                principal_id="director-agent-1",
                principal_type="agent",
                auth_method="workload_token",
                role="operator",
                species_privileges=False,
                platform_role=None,
            )
            request.state.workload_principal = SimpleNamespace(
                agent_id="director-agent-1",
                scopes=("director:swarm",) if swarm_scope else ("director:read",),
                workspace_id=runtime.store.workspace_id,
                actor_type="agent",
            )
        else:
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


def _assess_body(store: MemoryMissionStore, **overrides):
    payload = {
        "task_ids": [store.task_id, DRAFT_TASK_ID],
        "idempotency_prefix": "swp_adaptive_1",
        "correlation_id": "corr-adaptive-1",
        "adaptive_roster": True,
    }
    payload.update(overrides)
    return payload


def _post_assess(client: TestClient, store: MemoryMissionStore, body):
    return client.post(
        f"/missions/{store.mission_id}/orchestration/swarm/assess",
        headers={"Authorization": "Bearer valid-user-session"},
        json=body,
    )


# ── Adaptive composition through the live route ─────────────────────────────


def test_adaptive_dispatch_composes_roster_from_live_mission(monkeypatch):
    store = _store()
    app = _build_app(monkeypatch, _runtime(store))
    response = _post_assess(TestClient(app), store, _assess_body(store))

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["roster_source"] == "adaptive"
    assert payload["validation"]["status"] == "VALIDATED"
    assert len(payload["spawned_agents"]) == 2
    assert payload["execution_started"] is False
    assert payload["external_action_authority_granted"] is False
    assert payload["canonical_task_state_changed"] is False
    assert len(store.events) == 2
    # The composed roles bind to the real task capability pairs.
    agents = payload["agents"]
    assert {
        (item["task_id"], item["engine_id"], item["capability"])
        for item in agents.values()
    } == {
        (store.task_id, "content_intelligence", "research.analyze"),
        (DRAFT_TASK_ID, "content_drafting", "content.draft_text"),
    }


def test_adaptive_dispatch_does_not_reoffer_agent_reserved_in_prior_wave(monkeypatch):
    store = _store()
    runtime = _runtime(store)
    reserved_rows = []

    async def list_worker_waves(**kwargs):
        assert kwargs["workspace_id"] == store.workspace_id
        assert kwargs["mission_id"] == store.mission_id
        assert kwargs["limit"] == 100
        return list(reserved_rows)

    runtime.store.list_worker_waves = list_worker_waves
    client = TestClient(_build_app(monkeypatch, runtime))
    body = _assess_body(store)

    first = _post_assess(client, store, body)
    assert first.status_code == 200, first.text
    first_payload = first.json()
    assert len(first_payload["spawned_agents"]) == 2

    # Simulate a worker process stopping after durable reservation but before
    # the mission snapshot advances from "spawned".
    reserved_rows.append({
        "selected_agent_ids": first_payload["spawned_agents"],
        "status": "running",
    })
    replay = _post_assess(client, store, body)
    assert replay.status_code == 200, replay.text
    payload = replay.json()

    assert payload["spawned_agents"] == []
    assert payload["reserved_agent_ids"] == sorted(first_payload["spawned_agents"])
    assert payload["agents"] == first_payload["agents"]
    assert payload["execution_started"] is False
    assert payload["external_action_authority_granted"] is False


def test_adaptive_dispatch_replay_reuses_existing_agents(monkeypatch):
    store = _store()
    app = _build_app(monkeypatch, _runtime(store))
    client = TestClient(app)
    body = _assess_body(store)

    first = _post_assess(client, store, body)
    assert first.status_code == 200, first.text
    assert len(store.events) == 2

    replay = _post_assess(client, store, body)
    assert replay.status_code == 200, replay.text
    payload = replay.json()
    assert len(payload["reused_existing_agents"]) == 2
    assert payload["candidate_count"] == 2
    # An idempotent replay registers no second agent.
    assert len(store.events) == 2


def test_adaptive_dispatch_denies_role_outside_task_specialist_scope(monkeypatch):
    # The drafting task omits the workspace policy pair. Composition must not
    # widen the task allowlist from the workspace-wide policy.
    store = _store(
        draft_scope=[{"engine_id": "content_intelligence", "capability": "research.analyze"}]
    )
    app = _build_app(monkeypatch, _runtime(store))
    response = _post_assess(TestClient(app), store, _assess_body(store))

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is False
    assert payload["status"] == "capability_gap_hold"
    assert "role_outside_task_specialist_scope" in payload["reason_codes"]
    assert payload["requires_operator_attention"] is True
    assert payload["spawned_agents"] == []
    assert store.events == []


def test_adaptive_dispatch_denies_workspace_policy_gap(monkeypatch):
    store = _store(deny_drafting=True)
    app = _build_app(monkeypatch, _runtime(store))
    response = _post_assess(TestClient(app), store, _assess_body(store))

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is False
    assert "workspace_policy_not_granted" in payload["reason_codes"]
    assert store.events == []


def test_adaptive_dispatch_requires_activation_flag(monkeypatch):
    store = _store()
    app = _build_app(monkeypatch, _runtime(store), adaptive_flag=False)
    response = _post_assess(TestClient(app), store, _assess_body(store))

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["reason"] == "adaptive_workforce_dispatch_disabled"
    assert detail["activation_flag"] == (
        "KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED"
    )
    assert store.events == []


def test_adaptive_dispatch_rejects_persisted_and_adaptive_together(monkeypatch):
    store = _store()
    app = _build_app(monkeypatch, _runtime(store))
    body = _assess_body(
        store,
        candidate_assignments=[
            {
                "agent_id": "agent-a",
                "task_id": store.task_id,
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "role": "Researcher",
                "priority": 10,
                "estimated_tokens": 500,
            }
        ],
    )
    response = _post_assess(TestClient(app), store, body)

    assert response.status_code == 422
    assert store.events == []


# ── Inference gating ────────────────────────────────────────────────────────


class ScriptedInference:
    def __init__(self, pairs: list[tuple[str, str]]):
        self.pairs = pairs

    async def infer(self, request):
        refs = canonical_evidence_refs(request)
        requirements = []
        for task_id, capability in self.pairs:
            task_ref = f"task:{task_id}:description"
            assert task_ref in refs
            requirements.append(
                CapabilityRequirement(
                    capability=capability,
                    necessity="required",
                    rationale="Inferred from the task description.",
                    confidence=0.8,
                    evidence_refs=(task_ref,),
                    task_ids=(task_id,),
                    risk_class="LOW",
                    side_effect_class="advisory_only",
                    origin="model_inference",
                )
            )
        return CapabilityInferenceResult(
            requirements=tuple(requirements),
            provider="scripted_gateway",
            model="scripted-model",
            used=True,
        )


def test_adaptive_dispatch_inference_disabled_is_explicit_hold(monkeypatch):
    store = _store(omit_capability=True)
    app = _build_app(monkeypatch, _runtime(store))
    response = _post_assess(TestClient(app), store, _assess_body(store))

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is False
    assert payload["status"] == "capability_gap_hold"
    diagnostics = payload["diagnostics"]
    assert diagnostics["blocked"] is True
    assert "capability_inference_not_configured" in diagnostics["blocking_reason_codes"]
    assert store.events == []


def test_adaptive_dispatch_allowlisted_inference_composes(monkeypatch):
    store = _store(omit_capability=True)
    app = _build_app(monkeypatch, _runtime(store))
    app.state.director_workforce_capability_inference = ScriptedInference(
        [(store.task_id, "research.analyze"), (DRAFT_TASK_ID, "content.draft_text")]
    )
    response = _post_assess(TestClient(app), store, _assess_body(store))

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is True
    assert payload["validation"]["status"] == "VALIDATED"
    assert len(payload["spawned_agents"]) == 2
    assert payload["design"]["status"] == "READY"


# ── Brand content stays Knowledge-Base only ─────────────────────────────────


def test_adaptive_dispatch_content_mission_is_knowledge_base_only(monkeypatch):
    store = _store(publish_content=True)
    app = _build_app(monkeypatch, _runtime(store))
    body = _assess_body(
        store,
        constraints=["knowledge_base_only"],
    )
    response = _post_assess(TestClient(app), store, body)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is True
    engines = {item["engine_id"] for item in payload["agents"].values()}
    assert engines == {"knowledge_base", "content_drafting"}
    assert "content_intelligence" not in engines
    assert not any(
        str(item["capability"]).startswith("research.")
        for item in payload["agents"].values()
    )


# ── Auth / scope isolation ──────────────────────────────────────────────────


def test_machine_swarm_principal_can_compose_but_not_use_operator_spawn(monkeypatch):
    store = _store()
    app = _build_app(monkeypatch, _runtime(store), machine=True)
    client = TestClient(app)

    response = _post_assess(client, store, _assess_body(store))
    assert response.status_code == 200, response.text
    assert response.json()["roster_source"] == "adaptive"

    spawn = client.post(
        f"/missions/{store.mission_id}/orchestration/workforce/spawn",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "idempotency_prefix": "wf-spawn-machine-1",
            "correlation_id": "corr-wf-spawn-machine-1",
        },
    )
    assert spawn.status_code == 403
    assert "human" in spawn.json()["detail"].lower()


def test_machine_principal_without_swarm_scope_is_rejected(monkeypatch):
    store = _store()
    app = _build_app(monkeypatch, _runtime(store), machine=True, swarm_scope=False)
    response = _post_assess(TestClient(app), store, _assess_body(store))

    assert response.status_code == 403
    assert store.events == []


def test_swarm_director_context_requires_exact_machine_binding():
    workspace_id = "workspace-a"

    def context(**overrides):
        base = {
            "workspace_id": workspace_id,
            "principal_id": "director-agent-1",
            "principal_type": "agent",
            "auth_method": "workload_token",
            "role": "operator",
            "species_privileges": False,
        }
        base.update(overrides)
        return SimpleNamespace(**base)

    def principal(**overrides):
        base = {
            "agent_id": "director-agent-1",
            "scopes": ("director:swarm",),
            "workspace_id": workspace_id,
            "actor_type": "agent",
        }
        base.update(overrides)
        return SimpleNamespace(**base)

    identity = SimpleNamespace(valid=True)
    assert (
        _require_human_or_advisory_swarm_director_context(
            context(), identity, principal(), workspace_id
        )
        == "director-agent-1"
    )
    with pytest.raises(HTTPException):
        _require_human_or_advisory_swarm_director_context(
            context(), identity, principal(scopes=("director:publish_handoff",)), workspace_id
        )
    with pytest.raises(HTTPException):
        _require_human_or_advisory_swarm_director_context(
            context(workspace_id="workspace-b"),
            identity,
            principal(),
            workspace_id,
        )
    with pytest.raises(HTTPException):
        _require_human_or_advisory_swarm_director_context(
            context(principal_id="someone-else"), identity, principal(), workspace_id
        )


# ── Scheduler -> Director dispatch selection ────────────────────────────────


def _proposal(**overrides) -> dict:
    payload = {
        "proposal_id": "proposal-a",
        "request_id": "request-a",
        "correlation_id": "correlation-a",
        "trigger_source": "legacy",
        "tasks": [{"task_id": "task-a", "depends_on": []}],
        "swarm_preview": {
            "complexity_score": 0.55,
            "candidates": [
                {
                    "agent_id": "agent-a",
                    "task_id": "task-a",
                    "engine_id": "content_intelligence",
                    "capability": "research.analyze",
                    "role": "Researcher",
                    "priority": 10,
                    "estimated_tokens": 500,
                }
            ],
        },
    }
    payload.update(overrides)
    return payload


def _processor_with_dispatch(monkeypatch, dispatch_result=None):
    from services import director_workload_identity_client as client_module

    calls: list[dict] = []

    class FakeManager:
        def __init__(self):
            self.client = self

        def ensure_session(self):
            return True

        def dispatch_mission(self, **kwargs):
            calls.append(kwargs)
            return dispatch_result or {
                "status": "dispatched",
                "worker_waves": [{"status": "completed"}],
            }

    monkeypatch.setattr(
        client_module,
        "get_director_workload_session_manager",
        lambda **_kwargs: FakeManager(),
    )
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.setenv(
        "KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST", "mission-a"
    )
    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(), supabase_client=object()
    )
    return processor, calls


@pytest.mark.asyncio
async def test_scheduler_requests_adaptive_roster_when_enabled(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED", "true")
    processor, calls = _processor_with_dispatch(monkeypatch)

    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id="mission-a",
        task_ids=["task-a"],
        proposal=_proposal(),
    ) is True

    assert calls == [{
        "mission_id": "mission-a",
        "task_ids": ["task-a"],
        "correlation_id": "correlation-a",
        "request_id": "request-a",
        "task_dependencies": {"task-a": []},
        "adaptive_roster": True,
    }]


@pytest.mark.asyncio
async def test_scheduler_keeps_persisted_roster_when_adaptive_disabled(monkeypatch):
    monkeypatch.delenv(
        "KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED", raising=False
    )
    processor, calls = _processor_with_dispatch(monkeypatch)

    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id="mission-a",
        task_ids=["task-a"],
        proposal=_proposal(),
    ) is True

    assert calls[0]["candidate_assignments"] == [
        {
            "agent_id": "agent-a",
            "task_id": "task-a",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "Researcher",
            "priority": 10,
            "estimated_tokens": 500,
        }
    ]
    assert calls[0]["complexity_score"] == 0.55
    assert "adaptive_roster" not in calls[0]


@pytest.mark.asyncio
async def test_scheduler_adaptive_dispatch_preserves_uncertain_wave_block(monkeypatch, caplog):
    import logging

    caplog.set_level(
        logging.INFO, logger="kanyoza.director.scheduled_mission_processor"
    )
    monkeypatch.setenv("KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED", "true")
    processor, calls = _processor_with_dispatch(
        monkeypatch,
        {
            "status": "reconciliation_required",
            "stop_reason": "uncertain_worker_wave_requires_reconciliation",
            "blocked_reason": "uncertain_worker_wave_requires_reconciliation",
            "blocked_task_ids": ["task-a"],
            "follow_up_rounds": 0,
            "worker_waves": [
                {
                    "wave_id": "wave-1",
                    "status": "needs_reconciliation",
                    "results": [{"agent_id": "agent-a", "status": "timeout"}],
                }
            ],
            "reconciliation": {
                "required": True,
                "blocked_reason": "uncertain_worker_wave_requires_reconciliation",
                "unresolved_agent_ids": ["agent-a"],
                "waves": [{"wave_id": "wave-1", "status": "needs_reconciliation"}],
                "operator_action": {"bulk_path": "/missions/mission-a/orchestration/worker-waves/reconcile-stale"},
                "automatic_retry_permitted": False,
                "external_actions_permitted": False,
            },
            "publish_handoff": {
                "status": "blocked",
                "reason": "mission_finalization_blocked_uncertain_worker_wave",
                "mission_finalized": False,
                "publication_started": False,
                "external_actions_permitted": False,
            },
            "external_actions_permitted": False,
            "canonical_task_state_changed": False,
        },
    )

    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id="mission-a",
        task_ids=["task-a"],
        proposal=_proposal(),
    ) is True
    assert calls[0]["adaptive_roster"] is True
    # The uncertainty is acknowledged, never retried and never published.
    assert any(
        "worker-wave reconciliation" in record.getMessage()
        for record in caplog.records
    )


# ── Workload client request shape ───────────────────────────────────────────


def test_workload_client_adaptive_roster_sets_flag_on_all_assessments():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed(),
    )
    calls = []
    round_state = {"n": 0}

    def fake_authorized_post(path, body):
        calls.append((path, body))
        if path.endswith("/swarm/assess"):
            round_state["n"] += 1
            if round_state["n"] == 1:
                return {
                    "spawned_agents": ["agent-a"],
                    "agents": {"agent-a": {"task_id": "task-a"}},
                }
            return {"spawned_agents": [], "agents": {"agent-a": {"task_id": "task-a"}}}
        if path.endswith("/worker-wave"):
            return {
                "status": "completed",
                "results": [{"agent_id": body["agent_ids"][0], "status": "completed"}],
            }
        return {"status": "confirmed"}

    client._authorized_post = fake_authorized_post
    client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-a"],
        correlation_id="correlation-a",
        request_id="request-a",
        task_dependencies={"task-a": []},
        adaptive_roster=True,
    )

    assess_bodies = [body for path, body in calls if path.endswith("/swarm/assess")]
    assert assess_bodies
    assert all(body["adaptive_roster"] is True for body in assess_bodies)
    assert all("candidate_assignments" not in body for body in assess_bodies)


def test_workload_client_rejects_adaptive_and_persisted_roster_together():
    from services.director_workload_identity_client import DirectorWorkloadDispatchError

    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed(),
    )
    with pytest.raises(
        DirectorWorkloadDispatchError,
        match="director_workload_adaptive_roster_conflicts_with_persisted_roster",
    ):
        client.dispatch_mission(
            mission_id="mission-a",
            task_ids=["task-a"],
            correlation_id="correlation-a",
            request_id="request-a",
            candidate_assignments=[
                {
                    "agent_id": "agent-a",
                    "task_id": "task-a",
                    "engine_id": "content_intelligence",
                    "capability": "research.analyze",
                    "role": "Researcher",
                    "priority": 10,
                    "estimated_tokens": 500,
                }
            ],
            adaptive_roster=True,
        )
