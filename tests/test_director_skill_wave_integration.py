"""Live bounded-wave integration for the dynamic skill ecosystem.

These tests close the gap between "the planner can produce a SkillPlan" and
"the Director's actual worker wave consumes it". They use the real colony
wrapper and the real worker loop; only the durable store and provider adapters
are in-memory doubles.
"""
from __future__ import annotations

import pytest

from services.director.orchestration.colony import run_coordinated_wave
from services.director.orchestration.contracts import MissionTaskContext
from services.director.orchestration.state_machine import MissionTransitionRejected
from services.director.orchestration.worker_loop import run_spawned_wave
from services.director.skills.contracts import (
    MAX_SKILL_WAVE_SECONDS,
    SkillField,
    SkillIOSchema,
)
from services.director.skills.service import SkillService
from services.director.skills.wave_integration import (
    SkillWaveHold,
    build_wave_skill_plan,
)
from tests.skill_support import FakeAdapter, FakeAdapterRegistry, tenant_manifest
from tests.system.colony_integration_harness import (
    DeterministicColonyRuntime,
    InMemoryDurableColonyStore,
)


def _wave_registry() -> FakeAdapterRegistry:
    return FakeAdapterRegistry(
        [
            FakeAdapter("fake_kb", "wave.kb"),
            FakeAdapter("fake_draft", "wave.draft"),
            FakeAdapter("fake_unknown", "unregistered.capability"),
            FakeAdapter("content_intelligence", "research.analyze"),
            FakeAdapter("action_kernel", "publish.handoff"),
        ]
    )


def _wave_service(registry: FakeAdapterRegistry | None = None) -> SkillService:
    service = SkillService(adapter_registry=registry or _wave_registry())
    for manifest in (
        tenant_manifest(
            skill_id="tenant.wave.kb",
            capability="wave.kb",
            engine_id="fake_kb",
            lifecycle="VALIDATED",
            workspace_id="workspace-a",
            timeout_seconds=5.0,
            inputs=SkillIOSchema(
                fields=(SkillField("topic", "string", required=True, max_length=300),)
            ),
            produces=("wave_knowledge",),
        ),
        tenant_manifest(
            skill_id="tenant.wave.draft",
            capability="wave.draft",
            engine_id="fake_draft",
            lifecycle="VALIDATED",
            workspace_id="workspace-a",
            timeout_seconds=5.0,
            inputs=SkillIOSchema(
                fields=(
                    SkillField("topic", "string", required=True, max_length=300),
                    SkillField("source_material", "string", required=False, max_length=6000),
                )
            ),
            consumes=("wave_knowledge",),
            produces=("wave_draft",),
        ),
    ):
        service.register_tenant_skill(manifest, workspace_id="workspace-a", actor_id="operator")
        service.transition_skill(
            manifest.skill_id,
            manifest.version,
            "ACTIVE",
            workspace_id="workspace-a",
            actor_id="operator",
            reason="test_activation",
        )
    return service


def _agents() -> dict[str, dict[str, str]]:
    return {
        "agent-kb": {
            "task_id": "task-kb",
            "engine_id": "fake_kb",
            "capability": "wave.kb",
            "status": "spawned",
        },
        "agent-draft": {
            "task_id": "task-draft",
            "engine_id": "fake_draft",
            "capability": "wave.draft",
            "status": "spawned",
        },
    }


def _inputs() -> dict[str, dict[str, object]]:
    return {
        "agent-kb": {"task_id": "task-kb", "capability": "wave.kb", "depends_on": [], "topic": "grace"},
        "agent-draft": {
            "task_id": "task-draft",
            "capability": "wave.draft",
            "depends_on": ["task-kb"],
            "topic": "grace",
        },
    }


def _plan(service: SkillService, *, budget_seconds: float = 60.0):
    return build_wave_skill_plan(
        service,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agents=_agents(),
        objectives={"agent-kb": "retrieve brand material", "agent-draft": "draft the post"},
        inputs_by_agent=_inputs(),
        tasks=[
            {"task_id": "task-kb", "depends_on": []},
            {"task_id": "task-draft", "depends_on": ["task-kb"]},
        ],
        budget_seconds=budget_seconds,
    )


class SkillAwareRuntime(DeterministicColonyRuntime):
    """Real colony runtime with a real AdapterRegistry and recorded invocation order."""

    def __init__(self, store, *, adapters, **kwargs):
        super().__init__(store, **kwargs)
        self.adapters = adapters
        self.invoked: list[str] = []

    async def execute_agent(self, **kwargs):
        agent_id = str(kwargs["agent_id"])
        row = self.snapshot_agents[agent_id]
        self.invoked.append(agent_id)
        return await self.adapters.invoke(
            str(row["engine_id"]),
            MissionTaskContext(
                task_id=str(row["task_id"]),
                mission_id=self.mission_id,
                workspace_id=self.workspace_id,
                capability=str(row["capability"]),
                objective=str(kwargs.get("objective") or "objective"),
                inputs=dict(kwargs.get("inputs") or {}),
                correlation_id=str(kwargs.get("correlation_id") or "correlation"),
                attempt_id=str(kwargs.get("idempotency_prefix") or "attempt"),
                timeout_seconds=float(kwargs.get("timeout_seconds") or 1.0),
            ),
        )


def _runtime(store: InMemoryDurableColonyStore, agents: dict[str, dict[str, str]]):
    registry = _wave_registry()
    return (
        SkillAwareRuntime(
            store,
            adapters=registry,
            mission_id="mission-a",
            workspace_id="workspace-a",
            agents=agents,
            task_status={"task-kb": "approved", "task-draft": "approved"},
            task_ids=["task-kb", "task-draft"],
        ),
        registry,
    )


# ---------------------------------------------------------------------------
# Planner projection
# ---------------------------------------------------------------------------

def test_wave_plan_selects_active_native_skills_for_selected_agents():
    plan = _plan(_wave_service())
    assert plan.plan.status == "READY"
    assert plan.groups == (("agent-kb",), ("agent-draft",))
    assert plan.step_by_agent["agent-kb"].skill_id == "tenant.wave.kb"
    assert plan.step_by_agent["agent-draft"].skill_id == "tenant.wave.draft"
    assert plan.step_by_agent["agent-draft"].depends_on == (
        plan.step_by_agent["agent-kb"].step_id,
    )
    assert plan.to_operator_view()["publish_permitted"] is False


def test_wave_plan_is_deterministic_for_replay():
    service = _wave_service()
    first = _plan(service)
    second = _plan(service)
    assert first.plan.plan_id == second.plan.plan_id
    assert first.groups == second.groups


def test_wave_plan_uses_internal_brand_kb_skill_for_kb_only_task():
    service = SkillService(
        adapter_registry=FakeAdapterRegistry(
            [
                FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material"),
                FakeAdapter("content_intelligence", "research.analyze"),
            ]
        )
    )
    plan = build_wave_skill_plan(
        service,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agents={
            "agent-kb": {
                "task_id": "task-kb",
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
            }
        },
        objectives={"agent-kb": "retrieve the brand source material"},
        inputs_by_agent={"agent-kb": {"brand_id": "brand-a"}},
        tasks=[{"task_id": "task-kb", "depends_on": []}],
        budget_seconds=60,
    )
    step = plan.step_by_agent["agent-kb"]
    assert step.skill_id == "kdo.skill.knowledge.brand_retrieval"
    assert step.engine_id == "knowledge_base"
    assert all(item.engine_id != "content_intelligence" for item in plan.plan.steps)


def test_wave_plan_does_not_see_another_workspaces_tenant_skill():
    service = SkillService(adapter_registry=_wave_registry())
    manifest = tenant_manifest(
        skill_id="tenant.wave.kb",
        capability="wave.kb",
        engine_id="fake_kb",
        lifecycle="VALIDATED",
        workspace_id="workspace-b",
        timeout_seconds=5.0,
        inputs=SkillIOSchema(
            fields=(SkillField("topic", "string", required=True, max_length=300),)
        ),
        produces=("wave_knowledge",),
    )
    service.register_tenant_skill(manifest, workspace_id="workspace-b", actor_id="operator")
    service.transition_skill(
        manifest.skill_id,
        manifest.version,
        "ACTIVE",
        workspace_id="workspace-b",
        actor_id="operator",
        reason="test_activation",
    )
    with pytest.raises(SkillWaveHold) as raised:
        build_wave_skill_plan(
            service,
            mission_id="mission-a",
            workspace_id="workspace-a",
            agents={
                "agent-kb": {
                    "task_id": "task-kb",
                    "engine_id": "fake_kb",
                    "capability": "wave.kb",
                }
            },
            objectives={"agent-kb": "retrieve"},
            inputs_by_agent={"agent-kb": {"topic": "grace"}},
            tasks=[{"task_id": "task-kb", "depends_on": []}],
            budget_seconds=60,
        )
    assert raised.value.to_operator_view()["gaps"][0]["kind"] == "no_active_skill"


def test_wave_plan_holds_kb_only_task_that_needs_external_research():
    service = _wave_service()
    with pytest.raises(SkillWaveHold) as raised:
        build_wave_skill_plan(
            service,
            mission_id="mission-a",
            workspace_id="workspace-a",
            agents={
                "agent-research": {
                    "task_id": "task-research",
                    "engine_id": "content_intelligence",
                    "capability": "research.analyze",
                }
            },
            objectives={"agent-research": "search the web"},
            inputs_by_agent={"agent-research": {"topic": "grace"}},
            tasks=[{"task_id": "task-research", "depends_on": []}],
            budget_seconds=60,
        )
    view = raised.value.to_operator_view()
    assert view["status"] == "skill_gap_hold"
    assert view["gaps"][0]["kind"] == "skill_constraint_violation"
    assert view["publish_permitted"] is False
    assert view["execution_authority_granted"] is False


def test_wave_plan_holds_unregistered_capability_without_inventing_an_agent():
    with pytest.raises(SkillWaveHold) as raised:
        build_wave_skill_plan(
            _wave_service(),
            mission_id="mission-a",
            workspace_id="workspace-a",
            agents={
                "agent-x": {
                    "task_id": "task-x",
                    "engine_id": "fake_unknown",
                    "capability": "unregistered.capability",
                }
            },
            objectives={"agent-x": "do something"},
            inputs_by_agent={"agent-x": {"topic": "x"}},
            tasks=[{"task_id": "task-x", "depends_on": []}],
            budget_seconds=60,
        )
    assert raised.value.to_operator_view()["gaps"][0]["kind"] == "no_active_skill"


def test_wave_plan_holds_governed_handoff_step():
    with pytest.raises(SkillWaveHold) as raised:
        build_wave_skill_plan(
            _wave_service(),
            mission_id="mission-a",
            workspace_id="workspace-a",
            agents={
                "agent-publish": {
                    "task_id": "task-publish",
                    "engine_id": "action_kernel",
                    "capability": "publish.handoff",
                }
            },
            objectives={"agent-publish": "publish"},
            inputs_by_agent={"agent-publish": {"topic": "x"}},
            tasks=[{"task_id": "task-publish", "depends_on": []}],
            budget_seconds=60,
        )
    assert raised.value.to_operator_view()["publish_permitted"] is False
    assert raised.value.to_operator_view()["gaps"]


def _kb_draft_plan_kwargs() -> dict:
    return dict(
        mission_id="mission-a",
        workspace_id="workspace-a",
        agents={
            "agent-kb": {
                "task_id": "task-kb",
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
            },
            "agent-draft": {
                "task_id": "task-draft",
                "engine_id": "content_drafting",
                "capability": "content.draft_text",
            },
        },
        objectives={"agent-kb": "kb", "agent-draft": "draft"},
        inputs_by_agent={
            "agent-kb": {"brand_id": "brand-a"},
            "agent-draft": {"brand_id": "brand-a", "topic": "grace"},
        },
        tasks=[
            {"task_id": "task-kb", "depends_on": []},
            {"task_id": "task-draft", "depends_on": ["task-kb"]},
        ],
    )


def _kb_draft_service() -> SkillService:
    return SkillService(
        adapter_registry=FakeAdapterRegistry(
            [
                FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material"),
                FakeAdapter("content_drafting", "content.draft_text"),
            ]
        )
    )


def test_wave_plan_extends_budget_for_the_kb_draft_pair():
    kwargs = _kb_draft_plan_kwargs()
    plan = build_wave_skill_plan(
        _kb_draft_service(),
        budget_seconds=120,
        max_budget_seconds=MAX_SKILL_WAVE_SECONDS,
        **kwargs,
    )
    # The declared chain (45s KB + 120s draft) exceeds the legacy 120s budget, so
    # the wave extends to a bounded effective budget instead of truncating a step.
    assert plan.requested_budget_seconds == 120
    assert plan.budget_source == "plan_critical_path"
    assert 120 < plan.effective_budget_seconds <= MAX_SKILL_WAVE_SECONDS
    assert plan.plan.critical_path_seconds <= plan.effective_budget_seconds


def test_wave_plan_holds_when_chain_exceeds_the_ceiling():
    kwargs = _kb_draft_plan_kwargs()
    with pytest.raises(SkillWaveHold) as raised:
        build_wave_skill_plan(
            _kb_draft_service(),
            budget_seconds=120,
            max_budget_seconds=100,
            **kwargs,
        )
    view = raised.value.to_operator_view()
    assert view["status"] == "skill_gap_hold"
    assert any(gap["kind"] == "skill_deadline_exceeded" for gap in view["gaps"])


# ---------------------------------------------------------------------------
# Worker loop
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_worker_loop_invokes_skill_groups_in_dependency_order():
    registry = _wave_registry()
    service = _wave_service(registry)
    runtime = SkillAwareRuntime(
        InMemoryDurableColonyStore(),
        adapters=registry,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agents=_agents(),
        task_status={"task-kb": "approved", "task-draft": "approved"},
        task_ids=["task-kb", "task-draft"],
    )
    result = await run_spawned_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-kb", "agent-draft"],
        objectives={"agent-kb": "retrieve", "agent-draft": "draft"},
        inputs_by_agent=_inputs(),
        idempotency_prefix="wave-skill-01",
        correlation_id="correlation-skill-01",
        timeout_seconds=60,
        skill_wave_plan=_plan(service),
    )
    assert runtime.invoked == ["agent-kb", "agent-draft"]
    assert result["status"] == "completed"
    assert result["skill_plan"]["groups"] == [["agent-kb"], ["agent-draft"]]
    assert result["skill_plan"]["publish_permitted"] is False
    assert [item["skill_id"] for item in result["results"]] == [
        "tenant.wave.kb",
        "tenant.wave.draft",
    ]
    assert all(item["skill_step_id"] for item in result["results"])


@pytest.mark.asyncio
async def test_worker_loop_rejects_plan_that_does_not_cover_selected_agents():
    plan = _plan(_wave_service())
    runtime = SkillAwareRuntime(
        InMemoryDurableColonyStore(),
        adapters=_wave_registry(),
        mission_id="mission-a",
        workspace_id="workspace-a",
        agents=_agents(),
        task_status={"task-kb": "approved", "task-draft": "approved"},
        task_ids=["task-kb", "task-draft"],
    )
    with pytest.raises(MissionTransitionRejected, match="worker_wave_skill_plan_agent_coverage_invalid"):
        await run_spawned_wave(
            runtime,
            mission_id="mission-a",
            workspace_id="workspace-a",
            agent_ids=["agent-kb"],
            objectives={"agent-kb": "retrieve"},
            inputs_by_agent={"agent-kb": _inputs()["agent-kb"]},
            idempotency_prefix="wave-skill-02",
            correlation_id="correlation-skill-02",
            skill_wave_plan=plan,
        )
    assert runtime.invoked == []


@pytest.mark.asyncio
async def test_worker_loop_rejects_unguarded_wave_when_flag_enabled(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    runtime = SkillAwareRuntime(
        InMemoryDurableColonyStore(),
        adapters=_wave_registry(),
        mission_id="mission-a",
        workspace_id="workspace-a",
        agents=_agents(),
        task_status={"task-kb": "approved", "task-draft": "approved"},
        task_ids=["task-kb", "task-draft"],
    )
    with pytest.raises(MissionTransitionRejected, match="worker_wave_skill_plan_required"):
        await run_spawned_wave(
            runtime,
            mission_id="mission-a",
            workspace_id="workspace-a",
            agent_ids=["agent-kb", "agent-draft"],
            objectives={"agent-kb": "retrieve", "agent-draft": "draft"},
            inputs_by_agent=_inputs(),
            idempotency_prefix="wave-skill-03",
            correlation_id="correlation-skill-03",
            timeout_seconds=60,
            skill_wave_plan=None,
        )
    assert runtime.invoked == []


# ---------------------------------------------------------------------------
# Live colony path
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_live_colony_wave_plans_and_invokes_supported_skills(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = InMemoryDurableColonyStore()
    runtime, registry = _runtime(store, _agents())
    service = _wave_service(registry)

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-kb", "agent-draft"],
        objectives={"agent-kb": "retrieve", "agent-draft": "draft"},
        inputs_by_agent=_inputs(),
        idempotency_prefix="colony-skill-01",
        correlation_id="correlation-colony-skill-01",
        timeout_seconds=60,
        skill_service=service,
    )

    assert result["status"] == "completed"
    assert runtime.invoked == ["agent-kb", "agent-draft"]
    assert result["skill_plan"]["groups"] == [["agent-kb"], ["agent-draft"]]
    assert result["skill_plan"]["publish_permitted"] is False
    assert result["authority"] == "advisory_only"
    assert result["task_approval_or_verification_performed"] is False
    assert store.admissions
    assert store.release_attempts


@pytest.mark.asyncio
async def test_live_colony_wave_holds_unsupported_capability_before_claims(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = InMemoryDurableColonyStore()
    agents = {
        "agent-x": {
            "task_id": "task-x",
            "engine_id": "fake_unknown",
            "capability": "unregistered.capability",
            "status": "spawned",
        }
    }
    runtime, registry = _runtime(store, agents)
    runtime.task_status = {"task-x": "approved"}
    runtime.task_ids = ["task-x"]

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-x"],
        objectives={"agent-x": "do something"},
        inputs_by_agent={
            "agent-x": {
                "task_id": "task-x",
                "capability": "unregistered.capability",
                "depends_on": [],
                "topic": "x",
            }
        },
        idempotency_prefix="colony-skill-02",
        correlation_id="correlation-colony-skill-02",
        timeout_seconds=60,
        skill_service=_wave_service(registry),
    )

    assert result["status"] == "skill_gap_hold"
    assert result["requires_operator_attention"] is True
    assert result["skill_wave"]["gaps"][0]["kind"] == "no_active_skill"
    assert store.claim_attempts == []
    assert runtime.invoked == []
    assert result["skill_wave"]["publish_permitted"] is False


@pytest.mark.asyncio
async def test_live_colony_wave_holds_external_research_before_claims(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = InMemoryDurableColonyStore()
    agents = {
        "agent-research": {
            "task_id": "task-research",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "status": "spawned",
        }
    }
    runtime, registry = _runtime(store, agents)
    runtime.task_status = {"task-research": "approved"}
    runtime.task_ids = ["task-research"]

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-research"],
        objectives={"agent-research": "search the web"},
        inputs_by_agent={
            "agent-research": {
                "task_id": "task-research",
                "capability": "research.analyze",
                "depends_on": [],
                "topic": "grace",
            }
        },
        idempotency_prefix="colony-skill-03",
        correlation_id="correlation-colony-skill-03",
        timeout_seconds=60,
        skill_service=_wave_service(registry),
    )

    assert result["status"] == "skill_gap_hold"
    assert result["skill_wave"]["gaps"][0]["kind"] == "skill_constraint_violation"
    assert store.claim_attempts == []
    assert runtime.invoked == []


class _BrokenSkillService:
    def plan(self, **_kwargs):
        raise RuntimeError("simulated_planner_failure")


@pytest.mark.asyncio
async def test_live_colony_wave_holds_when_skill_planning_raises(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = InMemoryDurableColonyStore()
    runtime, _registry = _runtime(store, _agents())

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-kb", "agent-draft"],
        objectives={"agent-kb": "retrieve", "agent-draft": "draft"},
        inputs_by_agent=_inputs(),
        idempotency_prefix="colony-skill-04",
        correlation_id="correlation-colony-skill-04",
        timeout_seconds=60,
        skill_service=_BrokenSkillService(),
    )

    assert result["status"] == "skill_gap_hold"
    assert result["requires_operator_attention"] is True
    assert result["skill_wave"]["reason_codes"] == ["skill_wave_planning_failed"]
    assert result["skill_wave"]["publish_permitted"] is False
    assert "skill_plan" not in result
    assert store.claim_attempts == []
    assert runtime.invoked == []


class _CountingSkillService:
    def __init__(self, inner: SkillService) -> None:
        self.inner = inner
        self.plan_calls = 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def plan(self, *args, **kwargs):
        self.plan_calls += 1
        return self.inner.plan(*args, **kwargs)


@pytest.mark.asyncio
async def test_live_colony_wave_holds_when_skill_service_is_missing(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = InMemoryDurableColonyStore()
    runtime, _registry = _runtime(store, _agents())

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-kb", "agent-draft"],
        objectives={"agent-kb": "retrieve", "agent-draft": "draft"},
        inputs_by_agent=_inputs(),
        idempotency_prefix="colony-skill-07",
        correlation_id="correlation-colony-skill-07",
        timeout_seconds=60,
        skill_service=None,
    )

    assert result["status"] == "skill_gap_hold"
    assert result["requires_operator_attention"] is True
    assert result["skill_wave"]["reason_codes"] == ["skill_wave_service_unavailable"]
    assert result["skill_wave"]["publish_permitted"] is False
    assert "skill_plan" not in result
    assert store.claim_attempts == []
    assert runtime.invoked == []


@pytest.mark.asyncio
async def test_live_colony_wave_holds_when_adapter_registry_is_missing(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = InMemoryDurableColonyStore()
    runtime, registry = _runtime(store, _agents())
    runtime.adapters = None

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-kb", "agent-draft"],
        objectives={"agent-kb": "retrieve", "agent-draft": "draft"},
        inputs_by_agent=_inputs(),
        idempotency_prefix="colony-skill-08",
        correlation_id="correlation-colony-skill-08",
        timeout_seconds=60,
        skill_service=_wave_service(registry),
    )

    assert result["status"] == "skill_gap_hold"
    assert result["requires_operator_attention"] is True
    assert result["skill_wave"]["reason_codes"] == ["skill_wave_service_unavailable"]
    assert result["skill_wave"]["publish_permitted"] is False
    assert store.claim_attempts == []
    assert runtime.invoked == []


@pytest.mark.asyncio
async def test_live_colony_wave_flag_off_uses_legacy_path(monkeypatch):
    monkeypatch.delenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", raising=False)
    store = InMemoryDurableColonyStore()
    runtime, registry = _runtime(store, _agents())
    service = _CountingSkillService(_wave_service(registry))

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-kb", "agent-draft"],
        objectives={"agent-kb": "retrieve", "agent-draft": "draft"},
        inputs_by_agent=_inputs(),
        idempotency_prefix="colony-skill-09",
        correlation_id="correlation-colony-skill-09",
        timeout_seconds=60,
        skill_service=service,
    )

    # Flag off: the planner is never consulted and the existing worker path runs
    # exactly as before the integration existed.
    assert service.plan_calls == 0
    assert result["status"] == "completed"
    assert "skill_plan" not in result
    assert sorted(runtime.invoked) == ["agent-draft", "agent-kb"]
    assert store.admissions


@pytest.mark.asyncio
async def test_live_colony_wave_replay_does_not_replan(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = InMemoryDurableColonyStore()
    runtime, registry = _runtime(store, _agents())
    service = _CountingSkillService(_wave_service(registry))

    first = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-kb", "agent-draft"],
        objectives={"agent-kb": "retrieve", "agent-draft": "draft"},
        inputs_by_agent=_inputs(),
        idempotency_prefix="colony-skill-05",
        correlation_id="correlation-colony-skill-05",
        timeout_seconds=60,
        skill_service=service,
    )
    second = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-kb", "agent-draft"],
        objectives={"agent-kb": "retrieve", "agent-draft": "draft"},
        inputs_by_agent=_inputs(),
        idempotency_prefix="colony-skill-05",
        correlation_id="correlation-colony-skill-05",
        timeout_seconds=60,
        skill_service=service,
    )

    assert first["replayed"] is False
    assert second["replayed"] is True
    assert service.plan_calls == 1
    assert runtime.invoked == ["agent-kb", "agent-draft"]
    assert second["skill_plan"]["publish_permitted"] is False


@pytest.mark.asyncio
async def test_live_colony_wave_never_executes_governed_publish_handoff(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = InMemoryDurableColonyStore()
    agents = {
        "agent-publish": {
            "task_id": "task-publish",
            "engine_id": "action_kernel",
            "capability": "publish.handoff",
            "status": "spawned",
        }
    }
    runtime, registry = _runtime(store, agents)
    runtime.task_status = {"task-publish": "approved"}
    runtime.task_ids = ["task-publish"]

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-publish"],
        objectives={"agent-publish": "publish the post"},
        inputs_by_agent={
            "agent-publish": {
                "task_id": "task-publish",
                "capability": "publish.handoff",
                "depends_on": [],
                "topic": "grace",
            }
        },
        idempotency_prefix="colony-skill-06",
        correlation_id="correlation-colony-skill-06",
        timeout_seconds=60,
        skill_service=_wave_service(registry),
    )

    assert result["status"] == "skill_gap_hold"
    assert result["skill_wave"]["publish_permitted"] is False
    assert store.claim_attempts == []
    assert runtime.invoked == []
