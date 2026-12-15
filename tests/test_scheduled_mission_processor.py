from types import SimpleNamespace
import hashlib

import pytest

from services.director.scheduled_mission_processor import (
    ScheduledMissionProposalProcessor,
    ScheduledProposalValidationError,
    _safe_brand_profile,
    _validate_plan,
)
from services.director.scheduled_mission_requests import build_scheduled_mission_request
from services.director.scheduled_mission_admission import (
    build_workspace_mission_plan,
    evaluate_scheduled_mission_admission,
)
from services.director.scheduled_mission_dispatch_authority import (
    evaluate_scheduled_dispatch_authority,
)


def _request():
    return build_scheduled_mission_request(
        workspace_id="workspace-a",
        brand_id="brand-a",
        automation_job_id="job_a",
        job_id="pub_20261209_abcdef12",
        automation_job_idempotency_key="brand-a-2026-12-09-7-content",
        slot_date="2026-12-09",
        slot_hour=7,
        timezone_name="Africa/Blantyre",
        platform="facebook",
        source="scheduled",
    )


def _brand():
    return {
        "id": "brand-a",
        "workspace_id": "workspace-a",
        "name": "Brand A",
        "tone": "friendly",
        "language": "en",
        "audience_description": "Existing customers",
        "status": "active",
    }


def _adapters():
    return [{
        "engine_id": "content_intelligence",
        "scope_type": "workspace",
        "authority": "none",
        "capabilities": ["research.analyze"],
    }]


def _plan(**overrides):
    data = {
        "summary": "Review the scheduled content objective with supporting evidence.",
        "rationale": "The request benefits from independent evidence review.",
        "success_criteria": ["Relevant evidence is gathered", "Findings are attributable"],
        "tasks": [
            {
                "step_id": "research",
                "title": "Gather supporting evidence",
                "objective": "Collect evidence relevant to the scheduled objective.",
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "sector": "research",
                "depends_on": [],
                "acceptance_criteria": ["Sources are relevant", "Limitations are recorded"],
                "rationale": "Ground the proposed content in evidence.",
                "estimated_tokens": 1200,
            },
            {
                "step_id": "synthesis",
                "title": "Review the findings",
                "objective": "Summarise findings and identify gaps.",
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "sector": "research",
                "depends_on": ["research"],
                "acceptance_criteria": ["Findings are compared", "Evidence gaps are identified"],
                "rationale": "Produce a reviewable recommendation.",
                "estimated_tokens": 1000,
            },
        ],
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_scheduled_proposal_carries_durable_source_job_identity():
    processor = object.__new__(ScheduledMissionProposalProcessor)
    request = _request()
    proposal = await processor._proposal_payload(
        request=request,
        brand=_brand(),
        status="review_required",
    )
    assert proposal["source_job"] == {
        "source_type": "scheduled_automation_job",
        "workspace_id": request["workspace_id"],
        "brand_id": request["brand_id"],
        "automation_job_id": request["automation_job_id"],
        "scheduler_job_id": request["job_id"],
        "automation_job_idempotency_key": request["automation_job_idempotency_key"],
        "idempotency_key": request["idempotency_key"],
        "request_id": request["request_id"],
        "correlation_id": request["correlation_id"],
        "request_fingerprint": request["request_fingerprint"],
    }


def test_plan_validator_creates_deterministic_workspace_scoped_proposal_tasks():
    request = _request()
    tasks, summary = _validate_plan(
        _plan(), request=request, brand=_brand(), workspace_adapters=_adapters()
    )

    assert len(tasks) == 2
    assert tasks[0]["task_id"].startswith("smtask_")
    assert tasks[0]["task_id"] == _validate_plan(
        _plan(), request=request, brand=_brand(), workspace_adapters=_adapters()
    )[0][0]["task_id"]
    assert tasks[0]["workspace_id"] == "workspace-a"
    assert tasks[0]["brand_id"] == "brand-a"
    assert tasks[0]["scope_type"] == "workspace"
    assert tasks[0]["allowed_specialists"] == [{
        "engine_id": "content_intelligence",
        "capability": "research.analyze",
    }]
    assert tasks[1]["depends_on"] == [tasks[0]["task_id"]]
    assert summary["task_count"] == 2


def test_plan_validator_projects_workspace_brand_context_into_text_draft_task():
    request = _request()
    brand = {**_brand(), "custom_style_guide": "Warm, practical, concise."}
    adapters = [
        *_adapters(),
        {
            "engine_id": "content_drafting",
            "scope_type": "workspace",
            "authority": "none",
            "capabilities": ["content.draft_text"],
        },
    ]
    plan = _plan()
    plan["tasks"].append({
        "step_id": "draft",
        "title": "Draft the social caption",
        "objective": "Write one Facebook caption about the approved topic.",
        "engine_id": "content_drafting",
        "capability": "content.draft_text",
        "sector": "content",
        "depends_on": ["research"],
        "acceptance_criteria": ["One text-only caption is returned"],
        "rationale": "Create an editorial draft for downstream review.",
        "estimated_tokens": 900,
    })

    tasks, _ = _validate_plan(
        plan, request=request, brand=brand, workspace_adapters=adapters
    )
    draft = next(task for task in tasks if task["capability"] == "content.draft_text")
    assert draft["allowed_specialists"] == [{
        "engine_id": "content_drafting",
        "capability": "content.draft_text",
    }]
    assert draft["inputs_preview"] == {
        "topic": "Write one Facebook caption about the approved topic.",
        "brief": "Write one Facebook caption about the approved topic.",
        "brand_name": "Brand A",
        "audience": "Existing customers",
        "voice": "Warm, practical, concise.",
        "platform": "facebook",
        "source_material": "",
    }


def test_plan_validator_requires_registered_text_draft_task():
    adapters = [
        *_adapters(),
        {
            "engine_id": "content_drafting",
            "scope_type": "workspace",
            "authority": "none",
            "capabilities": ["content.draft_text"],
        },
    ]
    with pytest.raises(
        ScheduledProposalValidationError,
        match="content_draft_task_required",
    ):
        _validate_plan(
            _plan(), request=_request(), brand=_brand(),
            workspace_adapters=adapters,
        )


def test_plan_validator_rejects_capabilities_outside_registered_workspace_adapters():
    invalid = _plan()
    invalid["tasks"][0]["engine_id"] = "meta_engine"
    invalid["tasks"][0]["capability"] = "platform.health.snapshot"
    with pytest.raises(
        ScheduledProposalValidationError,
        match="capability_not_workspace_registered",
    ):
        _validate_plan(
            invalid, request=_request(), brand=_brand(),
            workspace_adapters=_adapters(),
        )


def test_plan_validator_rejects_dependency_cycles():
    invalid = _plan()
    invalid["tasks"][0]["depends_on"] = ["synthesis"]
    with pytest.raises(
        ScheduledProposalValidationError,
        match="dependency_cycle",
    ):
        _validate_plan(
            invalid, request=_request(), brand=_brand(),
            workspace_adapters=_adapters(),
        )


def test_brand_projection_excludes_secrets_and_unrelated_metadata():
    result = _safe_brand_profile({
        **_brand(),
        "custom_style_guide": "Use the approved editorial voice.",
        "access_token": "must-not-leak",
        "metadata": {"api_key": "must-not-leak"},
        "social_accounts": [{"access_token": "must-not-leak"}],
    })
    assert result["name"] == "Brand A"
    assert result["custom_style_guide"] == "Use the approved editorial voice."
    assert "access_token" not in result
    assert "metadata" not in result
    assert "social_accounts" not in result


class _FakeQuery:
    def __init__(self, rows):
        self.rows = rows
        self.filters = {}

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def execute(self):
        rows = [
            row for row in self.rows
            if all(row.get(key) == value for key, value in self.filters.items())
        ]
        return SimpleNamespace(data=rows)


class _FakeSupabase:
    def __init__(self, proposals=None, missions=None, rpc_result=None):
        self.proposals = list(proposals or [])
        self.missions = list(missions or [])
        self.rpc_result = rpc_result
        self.rpc_calls = []

    def table(self, name):
        if name == "director_scheduled_mission_proposals":
            return _FakeQuery(self.proposals)
        if name == "director_missions":
            return _FakeQuery(self.missions)
        raise AssertionError(f"unexpected table: {name}")

    def rpc(self, name, params):
        self.rpc_calls.append((name, params))
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=self.rpc_result))


@pytest.mark.asyncio
async def test_processor_replay_returns_existing_proposal_without_calling_planner():
    request = _request()
    client = _FakeSupabase(proposals=[{
        "proposal_id": "sched_prop_existing",
        "workspace_id": "workspace-a",
        "request_id": request["request_id"],
        "request_fingerprint": request["request_fingerprint"],
        "status": "review_required",
    }])
    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=client,
        gateway=object(),
    )

    assert await processor.process(request) is True
    assert client.rpc_calls == []


@pytest.mark.asyncio
async def test_processor_keeps_request_retryable_when_another_worker_holds_lease():
    request = _request()
    client = _FakeSupabase(
        proposals=[],
        rpc_result={"claimed": False, "status": "processing"},
    )
    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=client,
        gateway=object(),
    )

    assert await processor.process(request) is False
    assert len(client.rpc_calls) == 1
    assert client.rpc_calls[0][0] == "claim_director_scheduled_mission_request"


def test_proposal_migration_enforces_review_only_authority_and_worker_claims():
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "213_director_scheduled_mission_proposals.sql"
    ).read_text(encoding="utf-8")
    assert "claim_director_scheduled_mission_request" in migration
    assert "release_director_scheduled_mission_request" in migration
    assert "record_director_scheduled_mission_proposal" in migration
    assert "processing_lease_until" in migration
    assert "p_status = 'review_required' AND NOT EXISTS" in migration
    assert "b.workspace_id::text = p_workspace_id" in migration
    assert "'proposal_ready'" in migration
    assert "p_payload->>'external_actions_authorized' IS DISTINCT FROM 'false'" in migration
    assert "TO service_role" in migration
    assert "ENABLE ROW LEVEL SECURITY" in migration



@pytest.mark.asyncio
async def test_processor_persists_proposal_and_auto_admits_without_runtime_dispatch_when_flag_off(monkeypatch):
    request = _request()
    research_id = "smtask_" + hashlib.sha256(
        f"workspace-a|{request['request_id']}|research".encode("utf-8")
    ).hexdigest()[:20]
    health_id = "smtask_" + hashlib.sha256(
        f"workspace-a|{request['request_id']}|health".encode("utf-8")
    ).hexdigest()[:20]

    plan_data = {
        "summary": "Review the scheduled objective using research and brand-health evidence.",
        "rationale": "Two workspace-safe advisory capabilities provide complementary evidence.",
        "success_criteria": ["Relevant sources are gathered", "Brand-health observations are reviewed"],
        "tasks": [
            {
                "step_id": "research",
                "title": "Gather relevant evidence",
                "objective": "Gather evidence relevant to the scheduled objective.",
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "sector": "research",
                "depends_on": [],
                "acceptance_criteria": ["Sources are relevant"],
                "rationale": "Ground the analysis.",
                "estimated_tokens": 1000,
            },
            {
                "step_id": "health",
                "title": "Review brand-health observations",
                "objective": "Assess existing brand-health observations.",
                "engine_id": "condition_engine",
                "capability": "calculate_brand_health",
                "sector": "brand_health",
                "depends_on": [],
                "acceptance_criteria": ["Observation freshness is stated"],
                "rationale": "Add a second evidence stream.",
                "estimated_tokens": 900,
            },
        ],
    }
    swarm_data = {
        "complexity_score": 0.65,
        "rationale": "Two complementary advisory specialists are justified.",
        "spawn_recommended": True,
        "assignments": [
            {
                "task_id": research_id,
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "role": "Evidence researcher",
                "priority": 10,
                "estimated_tokens": 1000,
            },
            {
                "task_id": health_id,
                "engine_id": "condition_engine",
                "capability": "calculate_brand_health",
                "role": "Brand health assessor",
                "priority": 8,
                "estimated_tokens": 900,
            },
        ],
    }

    class FakeGateway:
        def __init__(self):
            self.calls = []

        async def complete_async_structured(self, prompt, **kwargs):
            self.calls.append((prompt, kwargs))
            data = plan_data if "registered_workspace_advisory_adapters" in prompt else swarm_data
            return SimpleNamespace(
                ok=True,
                data=data,
                provider="test-provider",
                model="test-model",
                request_id=f"test-{len(self.calls)}",
            )

    class FakeRegistry:
        def describe(self):
            return [
                {
                    "engine_id": "content_intelligence",
                    "capabilities": ["research.analyze"],
                    "scope_type": "workspace",
                    "authority": "none",
                },
                {
                    "engine_id": "condition_engine",
                    "capabilities": ["calculate_brand_health"],
                    "scope_type": "workspace",
                    "authority": "none",
                },
                {
                    "engine_id": "meta_engine",
                    "capabilities": ["platform.health.snapshot"],
                    "scope_type": "platform",
                    "authority": "none",
                },
            ]

        def get(self, engine_id):
            capabilities = {
                "content_intelligence": {"research.analyze"},
                "condition_engine": {"calculate_brand_health"},
            }
            return SimpleNamespace(capabilities=capabilities[engine_id])

    class Query:
        def __init__(self, name):
            self.name = name
            self.filters = {}

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, key, value):
            self.filters[key] = value
            return self

        def limit(self, *_args, **_kwargs):
            return self

        def execute(self):
            if self.name == "director_scheduled_mission_proposals":
                rows = []
            else:
                rows = [{
                    **_brand(),
                    "posting_schedule": {"timezone": "Africa/Blantyre"},
                }]
            rows = [
                row for row in rows
                if all(row.get(key) == value for key, value in self.filters.items())
            ]
            return SimpleNamespace(data=rows)

    class FakeSupabase:
        def __init__(self):
            self.rpc_calls = []

        def table(self, name):
            return Query(name)

        def rpc(self, name, params):
            self.rpc_calls.append((name, params))

            def execute():
                if name == "claim_director_scheduled_mission_request":
                    return SimpleNamespace(data={
                        "claimed": True,
                        "request_id": request["request_id"],
                        "workspace_id": "workspace-a",
                        "brand_id": "brand-a",
                        "request_fingerprint": request["request_fingerprint"],
                        "processing_token": "00000000-0000-4000-8000-000000000001",
                    })
                if name == "get_director_workspace_admission_policy":
                    return SimpleNamespace(data={
                        "found": True,
                        "revision": 1,
                        "policy": {
                            "schema_version": "kdo.director.mission-admission-policy.v1",
                            "enabled": True,
                            "auto_admit_actions": ["scheduled_content_research"],
                            "approval_modes": {"scheduled_content_research": "none"},
                            "max_estimated_tokens": 12000,
                            "max_tasks": 5,
                            "allowed_specialists": [
                                {"engine_id": "content_intelligence", "capability": "research.analyze"},
                                {"engine_id": "condition_engine", "capability": "calculate_brand_health"},
                            ],
                        },
                    })
                if name == "record_director_scheduled_mission_proposal":
                    return SimpleNamespace(data={
                        "persisted": True,
                        "replayed": False,
                        "proposal_id": params["p_proposal_id"],
                        "status": params["p_status"],
                    })
                if name == "persist_director_workspace_mission_admission":
                    return SimpleNamespace(data={
                        "persisted": True,
                        "replayed": False,
                        "mission_id": "mission-test",
                        "task_ids": ["task-research", "task-health"],
                    })
                pytest.fail(f"Unexpected RPC: {name}")

            return SimpleNamespace(execute=execute)

    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", raising=False)
    gateway = FakeGateway()
    client = FakeSupabase()
    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=client,
        gateway=gateway,
        registry_factory=lambda **_kwargs: FakeRegistry(),
    )

    assert await processor.process(request) is True
    assert len(gateway.calls) == 2
    assert [name for name, _ in client.rpc_calls] == [
        "claim_director_scheduled_mission_request",
        "get_director_workspace_admission_policy",
        "record_director_scheduled_mission_proposal",
        "get_director_workspace_admission_policy",
        "persist_director_workspace_mission_admission",
    ]

    stored = next(params for name, params in client.rpc_calls if name == "record_director_scheduled_mission_proposal")
    proposal = stored["p_payload"]
    assert stored["p_status"] == "review_required"
    assert proposal["authority"] == "none"
    assert proposal["advisory_only"] is True
    assert proposal["execution_started"] is False
    assert proposal["tasks_created"] is False
    assert proposal["mission_admitted"] is False
    assert proposal["agents_spawned"] is False
    assert proposal["external_actions_authorized"] is False
    assert proposal["swarm_preview"]["candidate_count"] == 2
    assert proposal["swarm_preview"]["runtime_spawned"] is False
    assert proposal["tasks"][1]["inputs_preview"] == {"brand_id": "brand-a"}
    assert all(task["scope_type"] == "workspace" for task in proposal["tasks"])
    assert all("meta_engine" != item["engine_id"] for item in proposal["swarm_preview"]["candidates"])



@pytest.mark.asyncio
async def test_manual_request_replay_stays_review_only_when_policy_does_not_authorise_it(monkeypatch):
    from uuid import uuid4
    from services.director.scheduled_mission_requests import build_manual_mission_request
    from services.director import workspace_mission_admission_store as admission_module

    class ReviewOnlyAdmissionStore:
        def __init__(self, _supabase):
            pass

        async def admit_if_pre_authorised(self, **_kwargs):
            return {"persisted": False, "decision": "review_required"}

    monkeypatch.setattr(
        admission_module, "WorkspaceMissionAdmissionStore", ReviewOnlyAdmissionStore
    )

    request = build_manual_mission_request(
        workspace_id="workspace-a",
        brand_id="brand-a",
        platform="facebook",
        objective="Prepare a content proposal.",
        expected_outcome="A reviewable draft; no publication.",
        request_nonce=str(uuid4()),
    )
    client = _FakeSupabase(proposals=[{
        "proposal_id": "sched_prop_manual",
        "workspace_id": "workspace-a",
        "request_id": request["request_id"],
        "request_fingerprint": request["request_fingerprint"],
        "status": "review_required",
        "payload": {"trigger_source": "manual"},
    }])
    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=client,
        gateway=object(),
    )

    assert await processor.process(request) is True
    assert client.rpc_calls == []


def _dispatch_policy(**overrides):
    policy = {
        "schema_version": "kdo.director.mission-admission-policy.v1",
        "enabled": True,
        "auto_admit_actions": ["scheduled_content_research"],
        "approval_modes": {"scheduled_content_research": "none"},
        "max_estimated_tokens": 12000,
        "max_tasks": 6,
        "allowed_specialists": [
            {"engine_id": "content_intelligence", "capability": "research.analyze"},
            {"engine_id": "condition_engine", "capability": "calculate_brand_health"},
        ],
    }
    policy.update(overrides)
    return policy


def _dispatch_fixture():
    request = _request()
    policy = _dispatch_policy()
    tasks = [
        {
            "task_id": "smtask_research",
            "title": "Gather evidence",
            "description": "Gather evidence for the scheduled objective.",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "depends_on": [],
            "acceptance_criteria": ["Evidence is cited"],
            "estimated_tokens": 1000,
            "allowed_specialists": [
                {"engine_id": "content_intelligence", "capability": "research.analyze"}
            ],
            "inputs_preview": {},
        },
        {
            "task_id": "smtask_health",
            "title": "Review brand health",
            "description": "Review brand-health observations.",
            "engine_id": "condition_engine",
            "capability": "calculate_brand_health",
            "depends_on": ["smtask_research"],
            "acceptance_criteria": ["Health observations are stated"],
            "estimated_tokens": 900,
            "allowed_specialists": [
                {"engine_id": "condition_engine", "capability": "calculate_brand_health"}
            ],
            "inputs_preview": {},
        },
    ]
    proposal = {
        "schema_version": "kdo.director.scheduled-content-mission-proposal.v1",
        "proposal_id": "sched_prop_dispatch",
        "request_id": request["request_id"],
        "request_fingerprint": request["request_fingerprint"],
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "correlation_id": request["correlation_id"],
        "source_job": {
            "source_type": "scheduled_automation_job",
            "workspace_id": "workspace-a",
            "brand_id": "brand-a",
            "automation_job_id": request["automation_job_id"],
            "scheduler_job_id": request["job_id"],
            "automation_job_idempotency_key": request["automation_job_idempotency_key"],
            "idempotency_key": request["idempotency_key"],
            "request_id": request["request_id"],
            "correlation_id": request["correlation_id"],
            "request_fingerprint": request["request_fingerprint"],
        },
        "trigger_source": "scheduled",
        "platform": "facebook",
        "summary": "Review the scheduled objective with supporting evidence.",
        "status": "review_required",
        "tasks": tasks,
        "swarm_preview": {
            "complexity_score": 0.4,
            "candidate_count": 2,
            "max_parallel_agents": 2,
            "candidates": [
                {
                    "agent_id": "agent-research",
                    "task_id": "smtask_research",
                    "engine_id": "content_intelligence",
                    "capability": "research.analyze",
                    "role": "Researcher",
                    "priority": 10,
                    "estimated_tokens": 1000,
                },
                {
                    "agent_id": "agent-health",
                    "task_id": "smtask_health",
                    "engine_id": "condition_engine",
                    "capability": "calculate_brand_health",
                    "role": "Health assessor",
                    "priority": 8,
                    "estimated_tokens": 900,
                },
            ],
        },
        "resource_limits": {
            "max_agents_per_mission": 8,
            "max_concurrent_agents": 4,
            "max_agents_per_task": 3,
            "max_estimated_tokens": 12000,
            "max_tasks": 6,
        },
        "authority": "none",
        "advisory_only": True,
        "execution_started": False,
        "tasks_created": False,
        "mission_admitted": False,
        "agents_spawned": False,
        "external_actions_authorized": False,
        "requires_human_review": True,
        "publishing_route": "existing_action_kernel_only",
    }
    admission_decision = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a",
        proposal=proposal,
        policy=policy,
        action_type="scheduled_content_research",
    )
    assert admission_decision["decision"] == "auto_admit"
    plan = build_workspace_mission_plan(
        workspace_id="workspace-a",
        proposal=proposal,
        admission_decision=admission_decision,
    )
    mission_id = plan["mission_id"]
    canonical_task_ids = [
        "task_" + hashlib.md5(
            f"workspace-a|{mission_id}|{item['task_id']}".encode("utf-8")
        ).hexdigest()
        for item in plan["tasks"]
    ]
    plan_id = "wplan_" + hashlib.md5(
        f"workspace-a|{proposal['proposal_id']}".encode("utf-8")
    ).hexdigest()
    admission_key = "wadmit_" + hashlib.md5(
        f"workspace-a|{proposal['proposal_id']}".encode("utf-8")
    ).hexdigest()
    stored_proposal = {
        **proposal,
        "mission_admitted": True,
        "mission_id": mission_id,
        "admission_decision": "auto_admit",
        "admission_policy_revision": 1,
        "requires_human_review": False,
        "admission_receipt_idempotency_key": admission_key,
        "execution_started": False,
        "agents_spawned": False,
        "external_actions_authorized": False,
        "execution_authority_granted": False,
        "external_action_authority_granted": False,
    }
    mission = {
        "mission_id": mission_id,
        "scope_type": "workspace",
        "workspace_id": "workspace-a",
        "status": "admitted",
        "task_ids": canonical_task_ids,
        "workspace_plan_id": plan_id,
        "workspace_admission_idempotency_key": admission_key,
        "state_snapshot": {
            "task_ids": canonical_task_ids,
            "task_status": {task_id: "planned" for task_id in canonical_task_ids},
            "task_assignments": {},
            "engine_progress": {},
            "task_results": {},
            "task_reconciliations": {},
            "evidence_refs": [],
            "unresolved_disagreements": [],
            "pending_handoffs": {},
            "pending_questions": {},
            "reconciled_questions": [],
            "agents": {},
            "active_reasoning_round": 0,
            "selected_engines": [],
            "budget": {
                "max_tokens": 12000,
                "max_estimated_tokens": 12000,
                "estimated_tokens": 1900,
            },
            "authority": "none",
            "advisory_only": True,
            "execution_started": False,
            "agents_spawned": False,
            "external_actions_authorized": False,
        },
    }
    admission = {
        "workspace_id": "workspace-a",
        "idempotency_key": admission_key,
        "plan_id": plan_id,
        "mission_id": mission_id,
        "proposal_id": proposal["proposal_id"],
        "request_fingerprint": request["request_fingerprint"],
        "policy_revision": 1,
        "decision": "auto_admit",
        "approval_mode": "none",
        "provenance": {
            "source": "workspace_policy",
            "policy_revision": 1,
            "action_type": "scheduled_content_research",
        },
        "task_ids": canonical_task_ids,
    }
    plan_row = {
        "workspace_id": "workspace-a",
        "plan_id": plan_id,
        "proposal_id": proposal["proposal_id"],
        "request_id": request["request_id"],
        "brand_id": "brand-a",
        "schema_version": "kdo.director.workspace-mission-plan.v1",
        "plan_fingerprint": plan["plan_fingerprint"],
        "plan_payload": {**plan, "canonical_task_ids": canonical_task_ids},
    }
    task_rows = []
    for canonical_id, plan_task in zip(canonical_task_ids, plan["tasks"]):
        task_rows.append({
            "id": canonical_id,
            "workspace_id": "workspace-a",
            "scope_type": "workspace",
            "status": "planned",
            "payload": {
                "id": canonical_id,
                "workspace_id": "workspace-a",
                "scope_type": "workspace",
                "mission_id": mission_id,
                "brand_id": "brand-a",
                "status": "planned",
                "title": plan_task["title"],
                "description": plan_task["description"],
                "engine_id": plan_task["engine_id"],
                "capability": plan_task["capability"],
                "estimated_tokens": plan_task["estimated_tokens"],
                "allowed_specialists": plan_task["allowed_specialists"],
                "acceptance_criteria": plan_task["acceptance_criteria"],
                "depends_on": [
                    "task_" + hashlib.md5(
                        f"workspace-a|{mission_id}|{dependency}".encode("utf-8")
                    ).hexdigest()
                    for dependency in plan_task["depends_on"]
                ],
                "authority": "none",
                "advisory_only": True,
                "execution_authority_granted": False,
                "external_actions_authorized": False,
            },
        })
    return {
        "workspace_id": "workspace-a",
        "request": request,
        "policy": policy,
        "proposal": proposal,
        "stored_proposal": stored_proposal,
        "mission_id": mission_id,
        "mission": mission,
        "admission": admission,
        "plan": plan_row,
        "plan_id": plan_id,
        "admission_key": admission_key,
        "canonical_task_ids": canonical_task_ids,
        "task_rows": task_rows,
        "policy_record": {
            "workspace_id": "workspace-a",
            "policy": policy,
            "revision": 1,
            "updated_by": "owner",
            "updated_at": "2026-12-15T10:00:00Z",
        },
    }


async def _evaluate_dispatch(fixture, **overrides):
    arguments = {
        "workspace_id": fixture["workspace_id"],
        "mission_id": fixture["mission_id"],
        "proposal": fixture["stored_proposal"],
        "mission": fixture["mission"],
        "admission": fixture["admission"],
        "plan": fixture["plan"],
        "policy_record": fixture["policy_record"],
        "task_rows": fixture["task_rows"],
        "action_type": "scheduled_content_research",
    }
    arguments.update(overrides)
    return await evaluate_scheduled_dispatch_authority(**arguments)


class _DispatchSupabase:
    def __init__(self, fixture, *, policy_result=None, tables=None):
        self.fixture = fixture
        self.policy_result = (
            policy_result
            if policy_result is not None
            else {
                "found": True,
                "policy": fixture["policy_record"]["policy"],
                "revision": fixture["policy_record"]["revision"],
                "updated_by": "owner",
                "updated_at": "2026-12-15T10:00:00Z",
            }
        )
        self.tables = dict(tables or {})
        self.rpc_calls = []

    def _rows(self, name):
        if name in self.tables:
            return list(self.tables[name])
        fixture = self.fixture
        if name == "director_scheduled_mission_proposals":
            return [{
                "proposal_id": fixture["stored_proposal"]["proposal_id"],
                "workspace_id": fixture["workspace_id"],
                "request_id": fixture["stored_proposal"]["request_id"],
                "request_fingerprint": fixture["stored_proposal"]["request_fingerprint"],
                "status": "admitted",
                "payload": fixture["stored_proposal"],
            }]
        if name == "director_missions":
            return [fixture["mission"]]
        if name == "director_workspace_mission_admissions":
            return [fixture["admission"]]
        if name == "director_workspace_mission_plans":
            return [fixture["plan"]]
        if name == "director_tasks":
            return list(fixture["task_rows"])
        raise AssertionError(f"unexpected table: {name}")

    def table(self, name):
        return _FakeQuery(self._rows(name))

    def rpc(self, name, params):
        self.rpc_calls.append((name, params))
        if name == "get_director_workspace_admission_policy":
            return SimpleNamespace(
                execute=lambda: SimpleNamespace(data=self.policy_result)
            )
        raise AssertionError(f"unexpected rpc: {name}")


def _dispatch_processor(client):
    return ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=client,
        gateway=object(),
    )


class _DispatchFakeClient:
    calls = []

    def __init__(self, *, workspace_id):
        self.workspace_id = workspace_id

    @classmethod
    def from_environment(cls, *, workspace_id):
        return cls(workspace_id=workspace_id)

    def verify_dispatch_authority(self):
        return {
            "identity_verified": True,
            "workspace_id": self.workspace_id,
            "agent_id": "director-workload",
            "verified_scope": "director:swarm",
            "token_type": "DPoP",
        }

    def dispatch_mission(self, **kwargs):
        self.calls.append(kwargs)
        return {"status": "dispatched", "worker_waves": [{"status": "completed"}]}


@pytest.mark.asyncio
async def test_scheduled_advisory_mission_with_matching_receipt_dispatches(monkeypatch):
    from services import director_workload_identity_client as client_module

    fixture = _dispatch_fixture()
    _DispatchFakeClient.calls = []
    monkeypatch.setattr(client_module, "DirectorWorkloadClient", _DispatchFakeClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST", raising=False)

    processor = _dispatch_processor(_DispatchSupabase(fixture))
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id=fixture["mission_id"],
        proposal=fixture["stored_proposal"],
        action_type="scheduled_content_research",
    ) is True

    assert len(_DispatchFakeClient.calls) == 1
    call = _DispatchFakeClient.calls[0]
    research_id, health_id = fixture["canonical_task_ids"]
    assert call["mission_id"] == fixture["mission_id"]
    assert call["task_ids"] == fixture["canonical_task_ids"]
    assert call["task_dependencies"] == {
        research_id: [],
        health_id: [research_id],
    }
    assert [item["task_id"] for item in call["candidate_assignments"]] == [
        research_id, health_id,
    ]
    assert call["correlation_id"] == fixture["stored_proposal"]["correlation_id"]
    assert call["request_id"] == fixture["stored_proposal"]["request_id"]
    assert call["complexity_score"] == 0.4


@pytest.mark.asyncio
async def test_dispatch_held_without_workspace_policy(monkeypatch):
    from services import director_workload_identity_client as client_module

    fixture = _dispatch_fixture()
    _DispatchFakeClient.calls = []
    monkeypatch.setattr(client_module, "DirectorWorkloadClient", _DispatchFakeClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")

    processor = _dispatch_processor(
        _DispatchSupabase(fixture, policy_result={"found": False})
    )
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id=fixture["mission_id"],
        proposal=fixture["stored_proposal"],
        action_type="scheduled_content_research",
    ) is True
    assert _DispatchFakeClient.calls == []

    decision = await _evaluate_dispatch(fixture, policy_record=None)
    assert decision["decision"] == "hold"
    assert decision["reason"] == "workspace_admission_policy_missing"


@pytest.mark.asyncio
async def test_dispatch_held_when_policy_revision_is_stale():
    fixture = _dispatch_fixture()
    fixture["policy_record"]["revision"] = 2

    decision = await _evaluate_dispatch(fixture)

    assert decision["decision"] == "hold"
    assert decision["reason"] == "admission_policy_revision_stale"


@pytest.mark.asyncio
async def test_dispatch_held_for_manual_source_or_manual_action():
    fixture = _dispatch_fixture()
    manual_proposal = {
        **fixture["stored_proposal"],
        "trigger_source": "manual",
        "source_job": None,
    }
    source_decision = await _evaluate_dispatch(fixture, proposal=manual_proposal)
    assert source_decision["decision"] == "hold"
    assert source_decision["reason"] == "proposal_not_scheduled"

    action_decision = await _evaluate_dispatch(
        fixture, action_type="manual_content_research"
    )
    assert action_decision["decision"] == "hold"
    assert action_decision["reason"] == "dispatch_action_not_scheduled_content_research"


@pytest.mark.asyncio
async def test_dispatch_held_when_policy_requires_approval():
    fixture = _dispatch_fixture()
    fixture["policy_record"]["policy"] = _dispatch_policy(
        approval_modes={"scheduled_content_research": "single"}
    )

    decision = await _evaluate_dispatch(fixture)

    assert decision["decision"] == "hold"
    assert decision["reason"] == "scheduled_content_research_approval_required"


@pytest.mark.asyncio
async def test_dispatch_held_when_task_capability_is_outside_policy_allowlist():
    fixture = _dispatch_fixture()
    fixture["policy_record"]["policy"] = _dispatch_policy(
        allowed_specialists=[
            {"engine_id": "content_intelligence", "capability": "research.analyze"}
        ]
    )

    decision = await _evaluate_dispatch(fixture)

    assert decision["decision"] == "hold"
    assert decision["reason"] == "current_policy_does_not_authorise_dispatch"


@pytest.mark.asyncio
async def test_dispatch_held_for_wrong_workspace():
    fixture = _dispatch_fixture()
    fixture["mission"]["workspace_id"] = "workspace-b"

    decision = await _evaluate_dispatch(fixture)

    assert decision["decision"] == "hold"
    assert decision["reason"] == "mission_receipt_identity_mismatch"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "expected_reason"),
    [
        ("proposal", "proposal_authority_contract_invalid"),
        ("mission", "mission_authority_contract_invalid"),
        ("task", "task_authority_contract_invalid"),
    ],
)
async def test_dispatch_requires_external_action_authority_to_be_false(
    target, expected_reason
):
    fixture = _dispatch_fixture()
    if target == "proposal":
        fixture["stored_proposal"]["external_actions_authorized"] = True
    elif target == "mission":
        fixture["mission"]["state_snapshot"]["external_actions_authorized"] = True
    else:
        fixture["task_rows"][0]["payload"]["external_actions_authorized"] = True

    decision = await _evaluate_dispatch(fixture)

    assert decision["decision"] == "hold"
    assert decision["reason"] == expected_reason


@pytest.mark.asyncio
async def test_terminal_mission_skips_dispatch(monkeypatch):
    from services import director_workload_identity_client as client_module

    fixture = _dispatch_fixture()
    fixture["mission"]["status"] = "completed"
    _DispatchFakeClient.calls = []
    monkeypatch.setattr(client_module, "DirectorWorkloadClient", _DispatchFakeClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")

    processor = _dispatch_processor(_DispatchSupabase(fixture))
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id=fixture["mission_id"],
        proposal=fixture["stored_proposal"],
        action_type="scheduled_content_research",
    ) is True
    assert _DispatchFakeClient.calls == []

    decision = await _evaluate_dispatch(fixture)
    assert decision["decision"] == "skip"
    assert decision["reason"] == "mission_terminal"


@pytest.mark.asyncio
async def test_prior_handoff_is_held_and_not_blindly_retried(monkeypatch):
    from services import director_workload_identity_client as client_module

    fixture = _dispatch_fixture()
    fixture["mission"]["status"] = "running"
    fixture["mission"]["state_snapshot"]["agents"] = {"agent-research": {"status": "running"}}
    _DispatchFakeClient.calls = []
    monkeypatch.setattr(client_module, "DirectorWorkloadClient", _DispatchFakeClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")

    processor = _dispatch_processor(_DispatchSupabase(fixture))
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id=fixture["mission_id"],
        proposal=fixture["stored_proposal"],
        action_type="scheduled_content_research",
    ) is True
    assert _DispatchFakeClient.calls == []

    decision = await _evaluate_dispatch(fixture)
    assert decision["decision"] == "hold"
    assert decision["reason"] == "prior_handoff_ambiguous"


@pytest.mark.asyncio
async def test_dispatch_held_without_live_director_swarm_grant(monkeypatch):
    from services import director_workload_identity_client as client_module

    fixture = _dispatch_fixture()
    calls = []

    class NoGrantClient(_DispatchFakeClient):
        def verify_dispatch_authority(self):
            raise RuntimeError(
                "director_workload_http_rejected:/director/workload/token:"
                "403:no_active_registered_workload_grant"
            )

        def dispatch_mission(self, **kwargs):
            calls.append(kwargs)
            return {"status": "dispatched", "worker_waves": [{"status": "completed"}]}

    monkeypatch.setattr(client_module, "DirectorWorkloadClient", NoGrantClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")

    processor = _dispatch_processor(_DispatchSupabase(fixture))
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id=fixture["mission_id"],
        proposal=fixture["stored_proposal"],
        action_type="scheduled_content_research",
    ) is False
    assert calls == []


@pytest.mark.asyncio
async def test_already_completed_receipt_is_reused_without_duplicate_wave(monkeypatch):
    from services import director_workload_identity_client as client_module

    fixture = _dispatch_fixture()
    calls = []

    class CompletedClient(_DispatchFakeClient):
        def dispatch_mission(self, **kwargs):
            calls.append(kwargs)
            return {"status": "already_completed", "worker_waves": []}

    monkeypatch.setattr(client_module, "DirectorWorkloadClient", CompletedClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")

    processor = _dispatch_processor(_DispatchSupabase(fixture))
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id=fixture["mission_id"],
        proposal=fixture["stored_proposal"],
        action_type="scheduled_content_research",
    ) is True
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_ambiguous_dispatch_exception_is_held_not_retried(monkeypatch):
    from services import director_workload_identity_client as client_module

    fixture = _dispatch_fixture()
    calls = []

    class AmbiguousClient(_DispatchFakeClient):
        def dispatch_mission(self, **kwargs):
            calls.append(kwargs)
            raise RuntimeError(
                "director_workload_endpoint_unavailable:/director/missions/"
                "mission-a/orchestration/worker-wave:TimeoutError"
            )

    monkeypatch.setattr(client_module, "DirectorWorkloadClient", AmbiguousClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")

    processor = _dispatch_processor(_DispatchSupabase(fixture))
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id=fixture["mission_id"],
        proposal=fixture["stored_proposal"],
        action_type="scheduled_content_research",
    ) is True
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_manual_action_is_held_even_when_receipts_match(monkeypatch):
    from services import director_workload_identity_client as client_module

    fixture = _dispatch_fixture()
    _DispatchFakeClient.calls = []
    monkeypatch.setattr(client_module, "DirectorWorkloadClient", _DispatchFakeClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")

    processor = _dispatch_processor(_DispatchSupabase(fixture))
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id=fixture["mission_id"],
        proposal=fixture["stored_proposal"],
        action_type="manual_content_research",
    ) is True
    assert _DispatchFakeClient.calls == []


@pytest.mark.asyncio
async def test_missing_admission_receipt_is_held(monkeypatch):
    from services import director_workload_identity_client as client_module

    fixture = _dispatch_fixture()
    _DispatchFakeClient.calls = []
    monkeypatch.setattr(client_module, "DirectorWorkloadClient", _DispatchFakeClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")

    processor = _dispatch_processor(_DispatchSupabase(
        fixture,
        tables={"director_workspace_mission_admissions": []},
    ))
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id=fixture["mission_id"],
        proposal=fixture["stored_proposal"],
        action_type="scheduled_content_research",
    ) is True
    assert _DispatchFakeClient.calls == []


@pytest.mark.parametrize("mission_status", ["completed", "partial", "failed", "cancelled"])
@pytest.mark.asyncio
async def test_terminal_admitted_mission_replay_is_acknowledged_without_dispatch(
    monkeypatch, mission_status
):
    from services import director_workload_identity_client as client_module

    request = _request()
    dispatch_calls = []

    class FakeClient:
        @classmethod
        def from_environment(cls, *, workspace_id):
            return cls()

        def dispatch_mission(self, **kwargs):
            dispatch_calls.append(kwargs)
            return {"status": "dispatched"}

    monkeypatch.setattr(client_module, "DirectorWorkloadClient", FakeClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    client = _FakeSupabase(proposals=[{
        "proposal_id": "sched_prop_terminal",
        "workspace_id": "workspace-a",
        "request_id": request["request_id"],
        "request_fingerprint": request["request_fingerprint"],
        "status": "admitted",
        "payload": {
            "proposal_id": "sched_prop_terminal",
            "request_id": request["request_id"],
            "correlation_id": "correlation-a",
            "mission_id": "mission-a",
            "tasks": [{"task_id": "smtask-research", "depends_on": []}],
        },
    }], missions=[{
        "mission_id": "mission-a",
        "workspace_id": "workspace-a",
        "status": mission_status,
        "task_ids": ["task-canonical-research"],
    }])
    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=client,
        gateway=object(),
    )

    assert await processor.process(request) is True
    assert dispatch_calls == []
    assert client.rpc_calls == []


@pytest.mark.asyncio
async def test_dispatch_held_when_canonical_task_is_already_approved_or_completed():
    fixture = _dispatch_fixture()
    fixture["task_rows"][0]["status"] = "approved"

    decision = await _evaluate_dispatch(fixture)

    assert decision["decision"] == "hold"
    assert decision["reason"] == "task_hydration_not_planned"


@pytest.mark.asyncio
async def test_dispatch_held_when_roster_injects_engineering_worker():
    fixture = _dispatch_fixture()
    fixture["stored_proposal"]["swarm_preview"]["candidates"][0].update({
        "engine_id": "engineering_worker",
        "capability": "engineering.build",
    })

    decision = await _evaluate_dispatch(fixture)

    assert decision["decision"] == "hold"
    assert decision["reason"] == "specialist_roster_task_pair_mismatch"


@pytest.mark.asyncio
async def test_dispatch_held_when_workspace_policy_is_invalid():
    fixture = _dispatch_fixture()
    fixture["policy_record"]["policy"] = {"schema_version": "invalid"}

    decision = await _evaluate_dispatch(fixture)

    assert decision["decision"] == "hold"
    assert decision["reason"] == "workspace_admission_policy_invalid"



@pytest.mark.asyncio
async def test_dispatch_held_when_running_mission_has_no_handoff_receipt():
    fixture = _dispatch_fixture()
    fixture["mission"]["status"] = "running"

    decision = await _evaluate_dispatch(fixture)

    assert decision["decision"] == "hold"
    assert decision["reason"] == "mission_running_without_handoff_receipt"
