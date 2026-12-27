from types import SimpleNamespace
import hashlib
import json

import pytest

from services.director.scheduled_mission_processor import (
    ScheduledMissionProposalProcessor,
    ScheduledProposalValidationError,
    _safe_brand_profile,
    _validate_plan,
)
from services.director.scheduled_mission_requests import build_scheduled_mission_request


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
        "slug": "brand-a",
        "tone": "friendly",
        "language": "en",
        "audience_description": "Existing customers",
        "status": "active",
    }


def _adapters():
    return [{
        "engine_id": "knowledge_base",
        "scope_type": "workspace",
        "authority": "none",
        "capabilities": ["knowledge.retrieve_brand_material"],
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
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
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
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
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



@pytest.mark.asyncio
async def test_manual_publication_intent_is_preserved_in_director_proposal():
    from uuid import uuid4
    from services.director.scheduled_mission_requests import build_manual_mission_request

    request = build_manual_mission_request(
        workspace_id="workspace-a",
        brand_id="brand-a",
        platform="facebook",
        objective="Create a fresh Facebook post from the brand Knowledge Base.",
        expected_outcome="A governed post handoff after all Director checks.",
        request_nonce=str(uuid4()),
        publication_intent=True,
    )
    processor = object.__new__(ScheduledMissionProposalProcessor)
    proposal = await processor._proposal_payload(
        request=request,
        brand=_brand(),
        status="review_required",
    )

    assert proposal["trigger_source"] == "manual"
    assert proposal["publication_intent"] is True
    assert "source_job" not in proposal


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
        "engine_id": "knowledge_base",
        "capability": "knowledge.retrieve_brand_material",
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
        "brand_id": "brand-a",
        "brand_slug": "brand-a",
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


@pytest.mark.asyncio
async def test_scheduled_planner_does_not_expose_internet_research_specialist():
    class FakeGateway:
        def __init__(self):
            self.prompt = ""

        async def complete_async_structured(self, prompt, **_kwargs):
            self.prompt = prompt
            return SimpleNamespace(
                ok=True,
                data=_plan(),
                provider="test-provider",
                model="test-model",
                request_id="test-request",
            )

    gateway = FakeGateway()
    processor = object.__new__(ScheduledMissionProposalProcessor)
    processor.gateway = gateway
    adapters = [
        *_adapters(),
        {
            "engine_id": "content_intelligence",
            "scope_type": "workspace",
            "authority": "none",
            "capabilities": ["research.analyze"],
        },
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
        await processor._create_plan(
            request=_request(),
            brand=_brand(),
            workspace_adapters=adapters,
        )
    prompt_payload = json.loads(gateway.prompt.split("INPUT JSON:\n", 1)[1])
    registered = prompt_payload["registered_workspace_advisory_adapters"]
    assert all(item["engine_id"] != "content_intelligence" for item in registered)
    assert all("research.analyze" not in item["capabilities"] for item in registered)
    assert any(item["engine_id"] == "knowledge_base" for item in registered)


def test_plan_validator_rejects_internet_research_even_if_registered():
    invalid = _plan()
    invalid["tasks"][0]["engine_id"] = "content_intelligence"
    invalid["tasks"][0]["capability"] = "research.analyze"
    adapters = [
        *_adapters(),
        {
            "engine_id": "content_intelligence",
            "scope_type": "workspace",
            "authority": "none",
            "capabilities": ["research.analyze"],
        },
    ]
    with pytest.raises(
        ScheduledProposalValidationError,
        match="internet_research_forbidden",
    ):
        _validate_plan(
            invalid, request=_request(), brand=_brand(),
            workspace_adapters=adapters,
        )


def test_plan_validator_requires_brand_knowledge_retrieval():
    invalid = _plan()
    for task in invalid["tasks"]:
        task["engine_id"] = "content_drafting"
        task["capability"] = "content.draft_text"
    adapters = [{
        "engine_id": "content_drafting",
        "scope_type": "workspace",
        "authority": "none",
        "capabilities": ["content.draft_text"],
    }]
    with pytest.raises(
        ScheduledProposalValidationError,
        match="brand_knowledge_task_required",
    ):
        _validate_plan(
            invalid, request=_request(), brand=_brand(),
            workspace_adapters=adapters,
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
    assert result["slug"] == "brand-a"
    assert result["custom_style_guide"] == "Use the approved editorial voice."
    assert "access_token" not in result
    assert "metadata" not in result
    assert "social_accounts" not in result


@pytest.mark.asyncio
async def test_brand_query_projection_includes_the_stable_slug():
    class ProjectingBrandsSupabase:
        def table(self, name):
            assert name == "brands"
            return _ProjectingQuery([{
                "id": "brand-ships",
                "workspace_id": "workspace-a",
                "name": "Ships & Shrugs",
                "slug": "ships-and-shrugs",
                "tone": "technical",
                "language": "en",
                "audience_description": "Software engineers and SREs",
                "status": "active",
            }])

    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=ProjectingBrandsSupabase(),
        gateway=object(),
    )

    row = await processor._load_brand(
        workspace_id="workspace-a",
        brand_id="brand-ships",
    )

    assert row["slug"] == "ships-and-shrugs"
    assert _safe_brand_profile(row)["slug"] == "ships-and-shrugs"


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


class _ProjectingQuery:
    """Fake Supabase query that honours the selected column projection."""

    def __init__(self, rows):
        self.rows = rows
        self.filters = {}
        self.columns = None

    def select(self, columns="*", **_kwargs):
        stripped = str(columns).strip()
        self.columns = (
            None
            if stripped == "*"
            else [column.strip() for column in stripped.split(",") if column.strip()]
        )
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
        if self.columns is not None:
            rows = [
                {column: row[column] for column in self.columns if column in row}
                for row in rows
            ]
        return SimpleNamespace(data=rows)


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
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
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
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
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
                    "engine_id": "knowledge_base",
                    "capabilities": ["knowledge.retrieve_brand_material"],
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
                "knowledge_base": {"knowledge.retrieve_brand_material"},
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
                                {"engine_id": "knowledge_base", "capability": "knowledge.retrieve_brand_material"},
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
async def test_scheduled_ships_and_shrugs_slug_reaches_the_drafting_task(monkeypatch):
    from services.director.scheduled_mission_requests import build_scheduled_mission_request
    from services.director import workspace_mission_admission_store as admission_module

    request = build_scheduled_mission_request(
        workspace_id="workspace-a",
        brand_id="brand-ships",
        automation_job_id="job_ships",
        job_id="pub_20261220_abcdef12",
        automation_job_idempotency_key="ships-2026-12-20-7-content",
        slot_date="2026-12-20",
        slot_hour=7,
        timezone_name="Africa/Blantyre",
        platform="facebook",
        source="scheduled",
    )
    research_id = "smtask_" + hashlib.sha256(
        f"workspace-a|{request['request_id']}|research".encode("utf-8")
    ).hexdigest()[:20]
    draft_id = "smtask_" + hashlib.sha256(
        f"workspace-a|{request['request_id']}|draft".encode("utf-8")
    ).hexdigest()[:20]

    plan_data = {
        "summary": "Retrieve brand knowledge and draft one Ships & Shrugs caption.",
        "rationale": "The draft must be grounded in approved brand knowledge.",
        "success_criteria": ["Brand-scoped sources are returned", "One text-only caption is drafted"],
        "tasks": [
            {
                "step_id": "research",
                "title": "Retrieve brand knowledge",
                "objective": "Retrieve approved brand knowledge for the scheduled post.",
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
                "sector": "research",
                "depends_on": [],
                "acceptance_criteria": ["Brand-scoped sources are returned"],
                "rationale": "Ground the draft in approved brand knowledge.",
                "estimated_tokens": 1000,
            },
            {
                "step_id": "draft",
                "title": "Draft the Ships & Shrugs caption",
                "objective": "Write one engineering short-form caption from approved brand knowledge.",
                "engine_id": "content_drafting",
                "capability": "content.draft_text",
                "sector": "content",
                "depends_on": ["research"],
                "acceptance_criteria": ["One text-only caption is returned"],
                "rationale": "Produce the advisory draft.",
                "estimated_tokens": 900,
            },
        ],
    }
    swarm_data = {
        "complexity_score": 0.7,
        "rationale": "Research and drafting are complementary advisory tasks.",
        "spawn_recommended": True,
        "assignments": [
            {
                "task_id": research_id,
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
                "role": "Evidence researcher",
                "priority": 10,
                "estimated_tokens": 1000,
            },
            {
                "task_id": draft_id,
                "engine_id": "content_drafting",
                "capability": "content.draft_text",
                "role": "Editorial drafter",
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
                    "engine_id": "knowledge_base",
                    "capabilities": ["knowledge.retrieve_brand_material"],
                    "scope_type": "workspace",
                    "authority": "none",
                },
                {
                    "engine_id": "content_drafting",
                    "capabilities": ["content.draft_text"],
                    "scope_type": "workspace",
                    "authority": "none",
                },
            ]

        def get(self, engine_id):
            capabilities = {
                "knowledge_base": {"knowledge.retrieve_brand_material"},
                "content_drafting": {"content.draft_text"},
            }
            return SimpleNamespace(capabilities=capabilities[engine_id])

    class FakeSupabase:
        def __init__(self):
            self.rpc_calls = []

        def table(self, name):
            if name == "brands":
                return _ProjectingQuery([{
                    "id": "brand-ships",
                    "workspace_id": "workspace-a",
                    "name": "Ships & Shrugs",
                    "slug": "ships-and-shrugs",
                    "tone": "technical",
                    "language": "en",
                    "audience_description": "Software engineers, SREs and infrastructure practitioners",
                    "status": "active",
                }])
            if name == "director_scheduled_mission_proposals":
                return _ProjectingQuery([])
            raise AssertionError(f"unexpected table: {name}")

        def rpc(self, name, params):
            self.rpc_calls.append((name, params))

            def execute():
                if name == "claim_director_scheduled_mission_request":
                    return SimpleNamespace(data={
                        "claimed": True,
                        "request_id": request["request_id"],
                        "workspace_id": "workspace-a",
                        "brand_id": "brand-ships",
                        "request_fingerprint": request["request_fingerprint"],
                        "processing_token": "00000000-0000-4000-8000-000000000002",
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
                                {"engine_id": "knowledge_base", "capability": "knowledge.retrieve_brand_material"},
                                {"engine_id": "content_drafting", "capability": "content.draft_text"},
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
                pytest.fail(f"Unexpected RPC: {name}")

            return SimpleNamespace(execute=execute)

    class ReviewOnlyAdmissionStore:
        def __init__(self, _supabase):
            pass

        async def admit_if_pre_authorised(self, **_kwargs):
            return {"persisted": False, "decision": "review_required"}

    monkeypatch.setattr(
        admission_module, "WorkspaceMissionAdmissionStore", ReviewOnlyAdmissionStore
    )
    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", raising=False)

    client = FakeSupabase()
    gateway = FakeGateway()
    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=client,
        gateway=gateway,
        registry_factory=lambda **_kwargs: FakeRegistry(),
    )

    assert await processor.process(request) is True

    stored = next(
        params for name, params in client.rpc_calls
        if name == "record_director_scheduled_mission_proposal"
    )
    proposal = stored["p_payload"]
    assert proposal["brand_profile"]["slug"] == "ships-and-shrugs"
    draft = next(
        task for task in proposal["tasks"] if task["capability"] == "content.draft_text"
    )
    assert draft["depends_on_steps"] == ["research"]
    assert draft["inputs_preview"]["brand_slug"] == "ships-and-shrugs"
    assert draft["inputs_preview"]["brand_name"] == "Ships & Shrugs"
    assert proposal["authority"] == "none"
    assert proposal["advisory_only"] is True
    assert proposal["execution_started"] is False
    assert proposal["mission_admitted"] is False
    assert proposal["agents_spawned"] is False
    assert proposal["external_actions_authorized"] is False
    assert proposal["swarm_preview"]["runtime_spawned"] is False
    assert not any(
        name == "persist_director_workspace_mission_admission"
        for name, _ in client.rpc_calls
    )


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


@pytest.mark.asyncio
async def test_auto_admitted_mission_uses_director_workload_client_when_explicitly_enabled(monkeypatch):
    from services.director import workspace_mission_admission_store as admission_module
    from services import director_workload_identity_client as client_module

    admission_calls = []
    dispatch_calls = []

    class FakeAdmissionStore:
        def __init__(self, _supabase):
            pass

        async def admit_if_pre_authorised(self, **kwargs):
            admission_calls.append(kwargs)
            return {
                "decision": "auto_admit",
                "persisted": True,
                "mission_id": "mission-a",
                "task_ids": ["task-a", "task-b"],
            }

    class FakeClient:
        @classmethod
        def from_environment(cls, *, workspace_id):
            assert workspace_id == "workspace-a"
            return cls()

        def dispatch_mission(self, **kwargs):
            dispatch_calls.append(kwargs)
            return {"status": "dispatched", "worker_waves": [{"status": "completed"}]}

    monkeypatch.setattr(admission_module, "WorkspaceMissionAdmissionStore", FakeAdmissionStore)
    monkeypatch.setattr(client_module, "DirectorWorkloadClient", FakeClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST", "mission-a")

    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=object(),
    )
    proposal = {
        "proposal_id": "proposal-a",
        "request_id": "request-a",
        "correlation_id": "correlation-a",
        "tasks": [{"task_id": "task-a", "depends_on": []}, {"task_id": "task-b", "depends_on": ["task-a"]}],
        "swarm_preview": {
            "complexity_score": 0.4,
            "candidates": [
                {"agent_id": "agent-a", "task_id": "task-a", "engine_id": "content_intelligence", "capability": "research.analyze", "role": "Researcher", "priority": 10, "estimated_tokens": 500},
                {"agent_id": "agent-b", "task_id": "task-b", "engine_id": "content_drafting", "capability": "content.draft_text", "role": "Drafter", "priority": 8, "estimated_tokens": 500},
            ],
        },
    }

    assert await processor._try_auto_admit_proposal(
        workspace_id="workspace-a",
        proposal=proposal,
        action_type="manual_content_research",
    ) is True
    assert admission_calls[0]["action_type"] == "manual_content_research"
    assert dispatch_calls == [{
        "mission_id": "mission-a",
        "task_ids": ["task-a", "task-b"],
        "correlation_id": "correlation-a",
        "request_id": "request-a",
        "task_dependencies": {"task-a": [], "task-b": ["task-a"]},
        "candidate_assignments": [
            {"agent_id": "agent-a", "task_id": "task-a", "engine_id": "content_intelligence", "capability": "research.analyze", "role": "Researcher", "priority": 10, "estimated_tokens": 500},
            {"agent_id": "agent-b", "task_id": "task-b", "engine_id": "content_drafting", "capability": "content.draft_text", "role": "Drafter", "priority": 8, "estimated_tokens": 500},
        ],
        "complexity_score": 0.4,
    }]


@pytest.mark.asyncio
async def test_auto_admitted_mission_does_not_dispatch_when_feature_flag_is_off(monkeypatch):
    from services.director import workspace_mission_admission_store as admission_module

    class FakeAdmissionStore:
        def __init__(self, _supabase):
            pass

        async def admit_if_pre_authorised(self, **kwargs):
            return {
                "decision": "auto_admit",
                "persisted": True,
                "mission_id": "mission-a",
                "task_ids": ["task-a"],
            }

    monkeypatch.setattr(admission_module, "WorkspaceMissionAdmissionStore", FakeAdmissionStore)
    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", raising=False)

    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=object(),
    )
    assert await processor._try_auto_admit_proposal(
        workspace_id="workspace-a",
        proposal={"proposal_id": "proposal-a"},
        action_type="manual_content_research",
    ) is True


@pytest.mark.parametrize("mission_status", ["admitted", "running"])
@pytest.mark.asyncio
async def test_admitted_mission_replay_retries_idempotent_workload_dispatch(monkeypatch, mission_status):
    from services import director_workload_identity_client as client_module

    request = _request()
    dispatch_calls = []

    class FakeClient:
        @classmethod
        def from_environment(cls, *, workspace_id):
            assert workspace_id == "workspace-a"
            return cls()

        def dispatch_mission(self, **kwargs):
            dispatch_calls.append(kwargs)
            return {"status": "already_completed", "worker_waves": [], "canonical_task_state_changed": False}

    monkeypatch.setattr(client_module, "DirectorWorkloadClient", FakeClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST", "mission-a")
    client = _FakeSupabase(proposals=[{
        "proposal_id": "sched_prop_admitted",
        "workspace_id": "workspace-a",
        "request_id": request["request_id"],
        "request_fingerprint": request["request_fingerprint"],
        "status": "admitted",
        "payload": {
            "proposal_id": "sched_prop_admitted",
            "request_id": request["request_id"],
            "correlation_id": "correlation-a",
            "mission_id": "mission-a",
            "tasks": [
                {"task_id": "smtask-research", "depends_on": []},
                {"task_id": "smtask-draft", "depends_on": ["smtask-research"]},
            ],
            "swarm_preview": {
                "complexity_score": 0.55,
                "candidates": [
                    {"agent_id": "agent-research", "task_id": "smtask-research", "engine_id": "content_intelligence", "capability": "research.analyze", "role": "Researcher", "priority": 10, "estimated_tokens": 500},
                    {"agent_id": "agent-draft", "task_id": "smtask-draft", "engine_id": "content_drafting", "capability": "content.draft_text", "role": "Drafter", "priority": 8, "estimated_tokens": 500},
                ],
            },
        },
    }], missions=[{
        "mission_id": "mission-a",
        "workspace_id": "workspace-a",
        "status": mission_status,
        "task_ids": ["task-canonical-research", "task-canonical-draft"],
    }])
    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=client,
        gateway=object(),
    )

    assert await processor.process(request) is True
    assert client.rpc_calls == []
    assert dispatch_calls == [{
        "mission_id": "mission-a",
        "task_ids": ["task-canonical-research", "task-canonical-draft"],
        "correlation_id": "correlation-a",
        "request_id": request["request_id"],
        "task_dependencies": {
            "task-canonical-research": [],
            "task-canonical-draft": ["task-canonical-research"],
        },
        "candidate_assignments": [
            {"agent_id": "agent-research", "task_id": "task-canonical-research", "engine_id": "content_intelligence", "capability": "research.analyze", "role": "Researcher", "priority": 10, "estimated_tokens": 500},
            {"agent_id": "agent-draft", "task_id": "task-canonical-draft", "engine_id": "content_drafting", "capability": "content.draft_text", "role": "Drafter", "priority": 8, "estimated_tokens": 500},
        ],
        "complexity_score": 0.55,
    }]



@pytest.mark.asyncio
async def test_workload_dispatch_requires_exact_mission_allowlist_even_when_enabled(monkeypatch):
    from services.director import workspace_mission_admission_store as admission_module
    from services import director_workload_identity_client as client_module

    dispatch_calls = []

    class FakeAdmissionStore:
        def __init__(self, _supabase):
            pass

        async def admit_if_pre_authorised(self, **_kwargs):
            return {
                "decision": "auto_admit",
                "persisted": True,
                "mission_id": "mission-not-allowlisted",
                "task_ids": ["task-a"],
            }

    class FakeClient:
        @classmethod
        def from_environment(cls, *, workspace_id):
            return cls()

        def dispatch_mission(self, **kwargs):
            dispatch_calls.append(kwargs)
            return {"status": "dispatched", "worker_waves": [{"status": "completed"}]}

    monkeypatch.setattr(admission_module, "WorkspaceMissionAdmissionStore", FakeAdmissionStore)
    monkeypatch.setattr(client_module, "DirectorWorkloadClient", FakeClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST", "mission-approved")

    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=object(),
    )
    assert await processor._try_auto_admit_proposal(
        workspace_id="workspace-a",
        proposal={
            "proposal_id": "proposal-a",
            "request_id": "request-a",
            "correlation_id": "correlation-a",
            "tasks": [{"task_id": "task-a"}],
        },
        action_type="manual_content_research",
    ) is True
    assert dispatch_calls == []


@pytest.mark.asyncio
async def test_workload_dispatch_fails_closed_without_mission_allowlist(monkeypatch):
    from services.director import workspace_mission_admission_store as admission_module
    from services import director_workload_identity_client as client_module

    dispatch_calls = []

    class FakeAdmissionStore:
        def __init__(self, _supabase):
            pass

        async def admit_if_pre_authorised(self, **_kwargs):
            return {
                "decision": "auto_admit",
                "persisted": True,
                "mission_id": "mission-a",
                "task_ids": ["task-a"],
            }

    class FakeClient:
        @classmethod
        def from_environment(cls, *, workspace_id):
            return cls()

        def dispatch_mission(self, **kwargs):
            dispatch_calls.append(kwargs)
            return {"status": "dispatched", "worker_waves": [{"status": "completed"}]}

    monkeypatch.setattr(admission_module, "WorkspaceMissionAdmissionStore", FakeAdmissionStore)
    monkeypatch.setattr(client_module, "DirectorWorkloadClient", FakeClient)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST", raising=False)

    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=object(),
    )
    assert await processor._try_auto_admit_proposal(
        workspace_id="workspace-a",
        proposal={
            "proposal_id": "proposal-a",
            "request_id": "request-a",
            "correlation_id": "correlation-a",
            "tasks": [{"task_id": "task-a"}],
        },
        action_type="manual_content_research",
    ) is True
    assert dispatch_calls == []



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
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST", "mission-a")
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
async def test_scheduled_dispatch_uses_workspace_scoped_active_brand_not_retired_allowlists(monkeypatch):
    from services.director import workspace_mission_admission_store as admission_module
    from services import director_workload_identity_client as client_module

    dispatch_calls = []
    lookups = []

    class FakeAdmissionStore:
        def __init__(self, _supabase):
            pass

        async def admit_if_pre_authorised(self, **_kwargs):
            return {
                "decision": "auto_admit",
                "persisted": True,
                "mission_id": "mission-generated-at-runtime",
                "task_ids": ["task-kb", "task-draft"],
            }

    class BrandQuery:
        def __init__(self):
            self.filters = {}

        def select(self, _fields):
            return self

        def eq(self, key, value):
            self.filters[key] = value
            return self

        def limit(self, _count):
            return self

        def execute(self):
            lookups.append(dict(self.filters))
            if self.filters == {"id": "brand-a", "workspace_id": "workspace-a"}:
                return SimpleNamespace(data=[{
                    "id": "brand-a",
                    "workspace_id": "workspace-a",
                    "name": "Brand A",
                    "slug": "brand-a",
                    "status": "active",
                }])
            return SimpleNamespace(data=[])

    class FakeSupabase:
        def table(self, name):
            assert name == "brands"
            return BrandQuery()

    class FakeClient:
        def dispatch_mission(self, **kwargs):
            dispatch_calls.append(kwargs)
            return {"status": "dispatched", "worker_waves": [{"status": "completed"}]}

    class FakeSessionManager:
        def __init__(self):
            self.client = FakeClient()

        def ensure_session(self):
            return None

    monkeypatch.setattr(admission_module, "WorkspaceMissionAdmissionStore", FakeAdmissionStore)
    monkeypatch.setattr(
        client_module,
        "get_director_workload_session_manager",
        lambda *, workspace_id: FakeSessionManager(),
    )
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    # A retired rollout list that excludes brand-a must not block an active
    # workspace-registry brand. The generated mission id is not a brand id.
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", "brand-b")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST", "some-other-mission")

    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=FakeSupabase(),
    )
    proposal = {
        "proposal_id": "proposal-scheduled",
        "request_id": "request-scheduled",
        "correlation_id": "correlation-scheduled",
        "trigger_source": "scheduled",
        "brand_id": "brand-a",
        "tasks": [
            {
                "task_id": "proposal-kb",
                "depends_on": [],
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
            },
            {
                "task_id": "proposal-draft",
                "depends_on": ["proposal-kb"],
                "engine_id": "content_drafting",
                "capability": "content.draft_text",
            },
        ],
        "swarm_preview": {
            "complexity_score": 0.4,
            "candidates": [
                {
                    "agent_id": "agent-kb",
                    "task_id": "proposal-kb",
                    "engine_id": "knowledge_base",
                    "capability": "knowledge.retrieve_brand_material",
                    "role": "Researcher",
                    "priority": 10,
                    "estimated_tokens": 500,
                },
                {
                    "agent_id": "agent-draft",
                    "task_id": "proposal-draft",
                    "engine_id": "content_drafting",
                    "capability": "content.draft_text",
                    "role": "Drafter",
                    "priority": 8,
                    "estimated_tokens": 500,
                },
            ],
        },
    }

    assert await processor._try_auto_admit_proposal(
        workspace_id="workspace-a",
        proposal=proposal,
        action_type="scheduled_content_research",
    ) is True
    assert lookups == [{"id": "brand-a", "workspace_id": "workspace-a"}]
    assert len(dispatch_calls) == 1
    assert dispatch_calls[0]["mission_id"] == "mission-generated-at-runtime"
    assert dispatch_calls[0]["task_ids"] == ["task-kb", "task-draft"]
    assert dispatch_calls[0]["publish_handoff"] is True


@pytest.mark.asyncio
async def test_scheduled_dispatch_holds_when_brand_is_not_in_requested_workspace_registry(monkeypatch):
    from services.director import workspace_mission_admission_store as admission_module
    from services import director_workload_identity_client as client_module

    dispatch_calls = []

    class FakeAdmissionStore:
        def __init__(self, _supabase):
            pass

        async def admit_if_pre_authorised(self, **_kwargs):
            return {
                "decision": "auto_admit",
                "persisted": True,
                "mission_id": "mission-generated-at-runtime",
                "task_ids": ["task-kb", "task-draft"],
            }

    class BrandQuery:
        def select(self, _fields):
            return self

        def eq(self, _key, _value):
            return self

        def limit(self, _count):
            return self

        def execute(self):
            return SimpleNamespace(data=[])

    class FakeSupabase:
        def table(self, name):
            assert name == "brands"
            return BrandQuery()

    class FakeClient:
        def dispatch_mission(self, **kwargs):
            dispatch_calls.append(kwargs)
            return {"status": "dispatched", "worker_waves": [{"status": "completed"}]}

    class FakeSessionManager:
        def __init__(self):
            self.client = FakeClient()

        def ensure_session(self):
            return None

    monkeypatch.setattr(admission_module, "WorkspaceMissionAdmissionStore", FakeAdmissionStore)
    monkeypatch.setattr(
        client_module,
        "get_director_workload_session_manager",
        lambda *, workspace_id: FakeSessionManager(),
    )
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    # Even an allowlisted generated mission id cannot substitute for the
    # authoritative brand/workspace binding.
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST", "mission-generated-at-runtime")
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", "brand-a")

    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=FakeSupabase(),
    )
    proposal = {
        "proposal_id": "proposal-scheduled",
        "request_id": "request-scheduled",
        "correlation_id": "correlation-scheduled",
        "trigger_source": "scheduled",
        "brand_id": "brand-a",
        "tasks": [
            {
                "task_id": "proposal-kb",
                "depends_on": [],
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
            },
            {
                "task_id": "proposal-draft",
                "depends_on": ["proposal-kb"],
                "engine_id": "content_drafting",
                "capability": "content.draft_text",
            },
        ],
        "swarm_preview": {
            "complexity_score": 0.4,
            "candidates": [
                {
                    "agent_id": "agent-kb",
                    "task_id": "proposal-kb",
                    "engine_id": "knowledge_base",
                    "capability": "knowledge.retrieve_brand_material",
                    "role": "Researcher",
                    "priority": 10,
                    "estimated_tokens": 500,
                },
                {
                    "agent_id": "agent-draft",
                    "task_id": "proposal-draft",
                    "engine_id": "content_drafting",
                    "capability": "content.draft_text",
                    "role": "Drafter",
                    "priority": 8,
                    "estimated_tokens": 500,
                },
            ],
        },
    }

    assert await processor._try_auto_admit_proposal(
        workspace_id="workspace-a",
        proposal=proposal,
        action_type="scheduled_content_research",
    ) is True
    assert dispatch_calls == []
async def test_admitted_mission_with_missing_specialist_is_acknowledged_without_replay(
    monkeypatch,
):
    from services import director_workload_identity_client as client_module

    class FakeManager:
        def __init__(self):
            self.client = self

        def ensure_session(self):
            return True

        def dispatch_mission(self, **_kwargs):
            return {
                "status": "blocked_no_active_specialist",
                "stop_reason": "director_workload_task_without_active_specialist",
                "blocked_task_ids": ["task-a"],
                "worker_waves": [],
                "external_actions_permitted": False,
                "canonical_task_state_changed": False,
            }

    monkeypatch.setattr(
        client_module,
        "get_director_workload_session_manager",
        lambda **_kwargs: FakeManager(),
    )
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST", "mission-a")

    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=object(),
    )
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id="mission-a",
        task_ids=["task-a"],
        proposal={
            "trigger_source": "manual",
            "proposal_id": "proposal-a",
            "request_id": "request-a",
            "correlation_id": "correlation-a",
            "tasks": [{"task_id": "task-a", "depends_on": []}],
            "swarm_preview": {
                "complexity_score": 0.4,
                "candidates": [{
                    "agent_id": "agent-a",
                    "task_id": "task-a",
                    "engine_id": "content_drafting",
                    "capability": "content.draft_text",
                    "role": "Drafter",
                    "priority": 8,
                    "estimated_tokens": 500,
                }],
            },
        },
    ) is True



@pytest.mark.asyncio
async def test_scheduled_post_source_record_survives_into_durable_director_proposal():
    request = build_scheduled_mission_request(
        workspace_id="workspace-a",
        brand_id="brand-a",
        automation_job_id="job_scheduled_post_42",
        job_id="pub_scheduled_post_42",
        automation_job_idempotency_key="brand-a-scheduled-post-row-42",
        slot_date="2026-12-27",
        slot_hour=16,
        timezone_name="Africa/Blantyre",
        platform="facebook",
        source="scheduled",
        scheduled_post_id="scheduled-row-42",
        scheduled_post_caption="Draft a post about the approved campaign topic.",
        scheduled_post_scheduled_for="2026-12-27T18:30:00+02:00",
    )
    processor = object.__new__(ScheduledMissionProposalProcessor)
    proposal = await processor._proposal_payload(
        request=request,
        brand=_brand(),
        status="review_required",
    )
    assert proposal["source_record"] == request["source_record"]
    assert proposal["source_job"]["automation_job_id"] == "job_scheduled_post_42"
    assert proposal["source_record"]["id"] == "scheduled-row-42"
