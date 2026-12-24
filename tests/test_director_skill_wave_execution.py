"""Execution-time proof that selected dynamic skills run on the live Director path.

The planner is not the integration. These tests drive the real
``MissionOrchestrationRuntime`` (durable store, workspace authorization,
execution authority, agent claim, adapter registry) with the real
``WaveSkillExecutionGuard``, and assert that the selected ACTIVE/trusted manifest
governs the adapter call: identity, typed inputs, typed outputs, lineage,
single invocation, replay and advisory-only authority.
"""
from __future__ import annotations

import pytest

from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.state_machine import MissionTransitionRejected
from services.director.orchestration.worker_loop import run_spawned_wave
from services.director.skills.contracts import SkillField, SkillIOSchema
from services.director.skills.registry import SkillRegistry
from services.director.skills.service import SkillService
from services.director.skills.wave_integration import build_wave_skill_plan
from tests.skill_support import tenant_manifest
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore

WORKSPACE = "workspace-runtime-test"
MISSION = "mission-runtime-test"
TASK = "task-runtime-test"
ENGINE = "content_drafting"
CAPABILITY = "content.draft_text"


class WaveMemoryStore(MemoryMissionStore):
    """Mission store plus the durable worker-wave receipt contract.

    ``MemoryMissionStore`` already models mission events and agent snapshots. It
    has no wave tables, so this subclass adds only the receipt/claim methods the
    real worker loop calls, preserving the same replay semantics.
    """

    def __init__(self) -> None:
        super().__init__()
        self.waves: dict[tuple[str, str, str], dict[str, object]] = {}
        self.wave_agents: dict[tuple[str, str], dict[str, object]] = {}

    async def find_worker_wave_by_idempotency_key(
        self, *, workspace_id: str, mission_id: str, idempotency_key: str
    ):
        return self.waves.get((workspace_id, mission_id, idempotency_key))

    async def admit_worker_wave(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        idempotency_key: str,
        request_fingerprint: str,
        correlation_id: str,
        agents,
    ):
        key = (workspace_id, mission_id, idempotency_key)
        existing = self.waves.get(key)
        if existing is not None:
            return {"wave_id": existing["wave_id"], "replayed": True, "status": existing["status"]}
        wave = {
            "wave_id": f"wave-{len(self.waves) + 1}",
            "status": "running",
            "result_summary": None,
            "request_fingerprint": request_fingerprint,
            "agents": list(agents),
        }
        self.waves[key] = wave
        return {"wave_id": wave["wave_id"], "replayed": False}

    async def get_worker_wave(self, *, workspace_id: str, mission_id: str, wave_id: str):
        for wave in self.waves.values():
            if wave["wave_id"] == wave_id:
                return {"status": wave["status"], "result_summary": wave["result_summary"]}
        return None

    async def claim_worker_wave_agent(
        self, *, workspace_id: str, mission_id: str, wave_id: str, agent_id: str
    ):
        return {"claimed": True}

    async def finish_worker_wave_agent(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        wave_id: str,
        agent_id: str,
        status: str,
        result_summary=None,
        stop_reason=None,
    ):
        self.wave_agents[(wave_id, agent_id)] = {
            "status": status,
            "result_summary": dict(result_summary or {}),
            "stop_reason": stop_reason,
        }
        return {"status": status}

    async def finalize_worker_wave(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        wave_id: str,
        result_summary=None,
        stop_reason=None,
    ):
        for wave in self.waves.values():
            if wave["wave_id"] == wave_id:
                wave["status"] = "completed"
                wave["result_summary"] = dict(result_summary or {})
        return {"status": "completed"}


def _adapter(summary: str = "A graceful draft of the gospel post.") -> FakeNativeAdapter:
    return FakeNativeAdapter(ENGINE, summary, capability=CAPABILITY)


def _typed_service(registry: AdapterRegistry, store: MemoryMissionStore) -> SkillService:
    """A tenant skill whose output contract the fake adapter cannot satisfy.

    The registry is intentionally empty so the planner must select this manifest
    rather than a built-in with the same capability.
    """
    service = SkillService(adapter_registry=registry, registry=SkillRegistry())
    manifest = tenant_manifest(
        skill_id="tenant.draft.typed",
        capability=CAPABILITY,
        engine_id=ENGINE,
        workspace_id=WORKSPACE,
        lifecycle="VALIDATED",
        timeout_seconds=30.0,
        inputs=SkillIOSchema(
            fields=(SkillField("topic", "string", required=True, max_length=300),)
        ),
        outputs=SkillIOSchema(
            fields=(
                SkillField("summary", "string", required=True, max_length=5000),
                SkillField("draft_id", "string", required=True, max_length=100),
            )
        ),
    )
    service.register_tenant_skill(manifest, workspace_id=WORKSPACE, actor_id="operator")
    service.transition_skill(
        manifest.skill_id,
        manifest.version,
        "ACTIVE",
        workspace_id=WORKSPACE,
        actor_id="operator",
        reason="test_activation",
    )
    return service


def _builtin_service(registry: AdapterRegistry) -> SkillService:
    return SkillService(adapter_registry=registry)


def _plan(service: SkillService, *, agent_id: str = "agent-1", inputs=None):
    return build_wave_skill_plan(
        service,
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        agents={
            agent_id: {
                "task_id": TASK,
                "engine_id": ENGINE,
                "capability": CAPABILITY,
            }
        },
        objectives={agent_id: "draft the gospel post"},
        inputs_by_agent={agent_id: inputs or {"topic": "grace", "brand_id": "brand-1"}},
        tasks=[{"task_id": TASK, "depends_on": []}],
        budget_seconds=300.0,
    )


async def _runtime_with_agent(
    store: MemoryMissionStore,
    registry: AdapterRegistry,
    *,
    agent_id: str = "agent-1",
    engine_id: str = ENGINE,
    capability: str = CAPABILITY,
) -> MissionOrchestrationRuntime:
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    await runtime.spawn_agent(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        task_id=TASK,
        agent_id=agent_id,
        engine_id=engine_id,
        capability=capability,
        role="writer",
        idempotency_key=f"spawn:{agent_id}",
        correlation_id="corr-1",
        estimated_tokens=500,
    )
    return runtime


# ---------------------------------------------------------------------------
# Identity: the selected manifest, not the agent label, governs execution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_selected_skill_identity_and_engine_are_enforced_and_recorded():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    adapter = _adapter()
    registry.register(adapter)
    service = _builtin_service(registry)
    plan = _plan(service)
    step = plan.step_by_agent["agent-1"]
    assert plan.plan.status == "READY"
    assert step.skill_id == "kdo.skill.content.text_draft"
    assert step.skill_version == "1.0.0"
    assert step.engine_id == ENGINE

    runtime = await _runtime_with_agent(store, registry)
    contribution = await runtime.execute_agent(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        agent_id="agent-1",
        objective="draft the gospel post",
        inputs={"topic": "grace", "brand_id": "brand-1"},
        idempotency_prefix="run-1",
        correlation_id="corr-1",
        skill_guard=plan.execution_guard,
    )

    assert len(adapter.calls) == 1
    execution = contribution.source_metadata["skill_execution"]
    assert execution["skill_id"] == step.skill_id
    assert execution["skill_version"] == step.skill_version
    assert execution["engine_id"] == step.engine_id
    assert execution["capability"] == step.capability
    assert execution["output_valid"] is True
    assert execution["attempts"] == 1
    assert execution["authority"] == "advisory_only"
    assert execution["publish_permitted"] is False
    assert any(ref.startswith("skill-step:") for ref in execution["evidence_refs"])
    assert any(ref.startswith("skill-manifest:sha256:") for ref in execution["evidence_refs"])
    assert any(
        str(item.get("ref", "")).startswith("skill-manifest:sha256:")
        for item in contribution.evidence
    )

    recorded = [
        event for event in store.events if event["event_type"] == "agent.contribution.recorded"
    ]
    assert len(recorded) == 1
    payload = recorded[0]["payload"]
    assert payload["skill_execution"]["skill_id"] == step.skill_id
    assert payload["skill_execution"]["skill_version"] == step.skill_version
    assert payload["skill_execution"]["publish_permitted"] is False
    assert payload["request_fingerprint"]


@pytest.mark.asyncio
async def test_plan_binding_rejects_an_agent_or_engine_outside_the_plan():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(_adapter())
    registry.register(
        FakeNativeAdapter("content_intelligence", "Research.", capability="research.analyze")
    )
    service = _builtin_service(registry)
    plan = _plan(service)
    runtime = await _runtime_with_agent(store, registry)

    # The plan only contains agent-1. A different agent cannot borrow its skill.
    with pytest.raises(MissionTransitionRejected, match="skill_execution_step_missing"):
        plan.execution_guard.identity_for(
            "agent-2", task_id=TASK, engine_id=ENGINE, capability=CAPABILITY
        )

    # The selected step is bound to content_drafting. A different engine cannot
    # execute it even if the capability name is accepted by the adapter registry.
    with pytest.raises(MissionTransitionRejected, match="skill_execution_engine_mismatch"):
        plan.execution_guard.identity_for(
            "agent-1",
            task_id=TASK,
            engine_id="content_intelligence",
            capability=CAPABILITY,
        )


# ---------------------------------------------------------------------------
# Typed inputs and outputs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_typed_inputs_are_validated_before_the_adapter_is_invoked():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    adapter = _adapter()
    registry.register(adapter)
    service = _builtin_service(registry)
    plan = _plan(service)
    runtime = await _runtime_with_agent(store, registry)

    with pytest.raises(MissionTransitionRejected, match="skill_input_schema_invalid"):
        await runtime.execute_agent(
            mission_id=MISSION,
            workspace_id=WORKSPACE,
            agent_id="agent-1",
            objective="draft the gospel post",
            # brand_id is required by the selected manifest.
            inputs={"topic": "grace"},
            idempotency_prefix="run-bad-input",
            correlation_id="corr-1",
            skill_guard=plan.execution_guard,
        )

    assert len(adapter.calls) == 0
    assert store.row["state_snapshot"]["agents"]["agent-1"]["status"] == "spawned"


@pytest.mark.asyncio
async def test_typed_outputs_are_validated_and_invalid_output_is_never_usable():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    adapter = _adapter("A draft with no draft id.")
    registry.register(adapter)
    service = _typed_service(registry, store)
    plan = _plan(service)
    assert plan.step_by_agent["agent-1"].skill_id == "tenant.draft.typed"
    runtime = await _runtime_with_agent(store, registry)

    contribution = await runtime.execute_agent(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        agent_id="agent-1",
        objective="draft the gospel post",
        inputs={"topic": "grace"},
        idempotency_prefix="run-bad-output",
        correlation_id="corr-1",
        skill_guard=plan.execution_guard,
    )

    assert len(adapter.calls) == 1
    execution = contribution.source_metadata["skill_execution"]
    assert execution["output_valid"] is False
    assert "output_schema_invalid:draft_id:missing" in execution["reason_codes"]
    assert execution["publish_permitted"] is False
    assert execution["authority"] == "advisory_only"
    # The contribution is recorded for lineage, but the skill output is flagged
    # invalid. The wave below is what turns that into a failed step.
    assert store.row["state_snapshot"]["agents"]["agent-1"]["status"] == "completed"


# ---------------------------------------------------------------------------
# Single invocation and replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replay_returns_the_recorded_contribution_without_a_second_invocation():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    adapter = _adapter()
    registry.register(adapter)
    service = _builtin_service(registry)
    plan = _plan(service)
    runtime = await _runtime_with_agent(store, registry)

    kwargs = dict(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        agent_id="agent-1",
        objective="draft the gospel post",
        inputs={"topic": "grace", "brand_id": "brand-1"},
        idempotency_prefix="run-replay",
        correlation_id="corr-1",
        skill_guard=plan.execution_guard,
    )
    first = await runtime.execute_agent(**kwargs)
    second = await runtime.execute_agent(**kwargs)

    assert len(adapter.calls) == 1
    assert second.source_metadata["replayed"] is True
    assert (
        second.source_metadata["skill_execution"]["step_id"]
        == first.source_metadata["skill_execution"]["step_id"]
    )
    assert (
        second.source_metadata["skill_execution"]["started_at"]
        == first.source_metadata["skill_execution"]["started_at"]
    )


@pytest.mark.asyncio
async def test_durable_event_replay_does_not_invoke_the_adapter_again():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    first_adapter = _adapter()
    registry.register(first_adapter)
    service = _builtin_service(registry)
    plan = _plan(service)
    runtime = await _runtime_with_agent(store, registry)

    kwargs = dict(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        agent_id="agent-1",
        objective="draft the gospel post",
        inputs={"topic": "grace", "brand_id": "brand-1"},
        idempotency_prefix="run-durable-replay",
        correlation_id="corr-1",
    )
    first = await runtime.execute_agent(**kwargs, skill_guard=plan.execution_guard)
    assert len(first_adapter.calls) == 1

    # New process-equivalent: new registry, new service, new guard, same store.
    second_registry = AdapterRegistry()
    second_adapter = _adapter()
    second_registry.register(second_adapter)
    second_plan = _plan(_builtin_service(second_registry))
    second_runtime = MissionOrchestrationRuntime(store=store, adapters=second_registry)

    replayed = await second_runtime.execute_agent(
        **kwargs, skill_guard=second_plan.execution_guard
    )

    assert len(second_adapter.calls) == 0
    assert replayed.source_metadata["replayed"] is True
    assert (
        replayed.source_metadata["skill_execution"]["skill_id"]
        == first.source_metadata["skill_execution"]["skill_id"]
    )
    assert replayed.source_metadata["skill_execution"]["publish_permitted"] is False


# ---------------------------------------------------------------------------
# Live worker wave
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_live_wave_executes_the_selected_skill_once_and_keeps_publish_denied():
    store = WaveMemoryStore()
    registry = AdapterRegistry()
    adapter = _adapter()
    registry.register(adapter)
    service = _builtin_service(registry)
    plan = _plan(service)
    runtime = await _runtime_with_agent(store, registry)

    kwargs = dict(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        agent_ids=["agent-1"],
        objectives={"agent-1": "draft the gospel post"},
        inputs_by_agent={"agent-1": {"topic": "grace", "brand_id": "brand-1"}},
        idempotency_prefix="wave-1",
        correlation_id="corr-1",
        timeout_seconds=60.0,
        skill_wave_plan=plan,
    )
    first = await run_spawned_wave(runtime, **kwargs)

    assert first["replayed"] is False
    assert len(adapter.calls) == 1
    assert first["results"][0]["status"] == "completed"
    execution = first["results"][0]["skill_execution"]
    assert execution["skill_id"] == plan.step_by_agent["agent-1"].skill_id
    assert execution["output_valid"] is True
    assert first["authority"] == "advisory_only"
    assert first["external_actions_permitted"] is False
    assert first["task_approval_or_verification_performed"] is False
    assert first["skill_plan"]["publish_permitted"] is False
    assert first["skill_plan"]["execution_authority_granted"] is False
    assert store.wave_agents[("wave-1", "agent-1")]["status"] == "completed"

    replay = await run_spawned_wave(runtime, **kwargs)
    assert replay["replayed"] is True
    assert len(adapter.calls) == 1
    assert replay["results"][0]["skill_execution"]["skill_id"] == execution["skill_id"]


@pytest.mark.asyncio
async def test_live_wave_marks_invalid_skill_output_failed_without_retry():
    store = WaveMemoryStore()
    registry = AdapterRegistry()
    adapter = _adapter("A draft with no draft id.")
    registry.register(adapter)
    service = _typed_service(registry, store)
    plan = _plan(service)
    runtime = await _runtime_with_agent(store, registry)

    result = await run_spawned_wave(
        runtime,
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        agent_ids=["agent-1"],
        objectives={"agent-1": "draft the gospel post"},
        inputs_by_agent={"agent-1": {"topic": "grace"}},
        idempotency_prefix="wave-invalid-output",
        correlation_id="corr-1",
        timeout_seconds=60.0,
        skill_wave_plan=plan,
    )

    assert len(adapter.calls) == 1
    assert result["results"][0]["status"] == "failed"
    assert result["results"][0]["skill_execution"]["output_valid"] is False
    finished = next(
        value
        for (wave_id, agent_id), value in store.wave_agents.items()
        if agent_id == "agent-1"
    )
    assert finished["status"] == "failed"
    assert str(finished["stop_reason"]).startswith("skill_output_schema_invalid:")
    assert result["authority"] == "advisory_only"
    assert result["external_actions_permitted"] is False


@pytest.mark.asyncio
async def test_wave_plan_without_an_execution_guard_is_rejected():
    from dataclasses import replace

    store = WaveMemoryStore()
    registry = AdapterRegistry()
    adapter = _adapter()
    registry.register(adapter)
    service = _builtin_service(registry)
    plan = replace(_plan(service), execution_guard=None)
    runtime = await _runtime_with_agent(store, registry)

    with pytest.raises(MissionTransitionRejected, match="worker_wave_skill_guard_required"):
        await run_spawned_wave(
            runtime,
            mission_id=MISSION,
            workspace_id=WORKSPACE,
            agent_ids=["agent-1"],
            objectives={"agent-1": "draft the gospel post"},
            inputs_by_agent={"agent-1": {"topic": "grace", "brand_id": "brand-1"}},
            idempotency_prefix="wave-no-guard",
            correlation_id="corr-1",
            timeout_seconds=60.0,
            skill_wave_plan=plan,
        )

    assert len(adapter.calls) == 0
