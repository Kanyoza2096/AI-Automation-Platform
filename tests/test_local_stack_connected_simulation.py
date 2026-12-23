"""Connected local simulation: admission -> real worker wave -> sink boundary.

This is the connected proof the staged script points to. It is deliberately
labelled stage by stage: the durable outbox drain is NOT run here (it needs the
full governed kernel tables), so this is a connected admission/wave/connector
simulation, not a full end-to-end publish.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from domain.publishing.canonical_pipeline import _connector_execute
from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.worker_loop import run_spawned_wave
from services.director.scheduled_mission_admission import (
    build_workspace_mission_plan,
    evaluate_scheduled_mission_admission,
)
from services.local_publish_sink import build_local_sink_container
from tests.test_director_mission_runtime import FakeNativeAdapter
from tests.test_director_skill_wave_execution import WaveMemoryStore

ROOT = Path(__file__).resolve().parents[1]

WORKSPACE = "workspace-runtime-test"
MISSION = "mission-runtime-test"
TASK = "task-runtime-test"
ENGINE = "content_drafting"
CAPABILITY = "content.draft_text"
DRAFT = "Grace draft body produced by the local engine double."


def _load_simulation_module():
    path = ROOT / "scripts" / "local_mission_simulation.py"
    spec = importlib.util.spec_from_file_location("kdo_local_mission_simulation", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    # Dataclasses resolve annotations via sys.modules[cls.__module__].
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_admission_plans_without_execution_or_external_authority():
    sim = _load_simulation_module()
    proposal = sim._proposal("manual")
    decision = evaluate_scheduled_mission_admission(
        workspace_id=sim.WORKSPACE_ID, proposal=proposal, policy=sim._policy()
    )
    plan = build_workspace_mission_plan(
        workspace_id=sim.WORKSPACE_ID, proposal=proposal, admission_decision=decision
    )

    assert sim.stage_admission("manual").status == "passed"
    assert decision["decision"] == "auto_admit"
    assert decision["execution_authority_granted"] is False
    assert decision["external_action_authority_granted"] is False
    assert plan["external_actions_authorized"] is False
    assert plan["execution_started"] is False
    assert plan["agents_spawned"] is False
    assert len(plan["tasks"]) >= 1


@pytest.mark.asyncio
async def test_connected_admission_wave_and_sink_are_labelled_simulated():
    store = WaveMemoryStore()
    registry = AdapterRegistry()
    adapter = FakeNativeAdapter(ENGINE, DRAFT, capability=CAPABILITY)
    registry.register(adapter)

    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    await runtime.spawn_agent(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        task_id=TASK,
        agent_id="agent-draft",
        engine_id=ENGINE,
        capability=CAPABILITY,
        role="writer",
        idempotency_key="spawn:connected:agent-draft",
        correlation_id="corr-connected",
        estimated_tokens=500,
    )

    # Stage: real worker-wave execution (legacy, non-skill path).
    wave = await run_spawned_wave(
        runtime,
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        agent_ids=["agent-draft"],
        objectives={"agent-draft": "draft a short devotional"},
        inputs_by_agent={
            "agent-draft": {"task_id": TASK, "capability": CAPABILITY, "depends_on": [], "topic": "grace"}
        },
        idempotency_prefix="connected-wave-1",
        correlation_id="corr-connected",
        timeout_seconds=30.0,
    )
    assert len(adapter.calls) == 1
    assert wave["authority"] == "advisory_only"
    assert wave["external_actions_permitted"] is False
    assert wave["task_approval_or_verification_performed"] is False
    completed = wave["results"][0]
    assert completed["status"] == "completed"
    draft = completed.get("summary") or DRAFT
    assert draft

    # Stage: real connector boundary with the non-delivering sink only.
    container = build_local_sink_container()
    receipt = await _connector_execute(
        container=container,
        workspace_id=WORKSPACE,
        brand_id=None,
        platform="facebook",
        caption=draft,
        topic="local connected simulation",
        decision_id="decision-connected",
        idempotency_key="connected:sink:1",
        allow_simulate=False,
        execution_managed=True,
    )
    sink = container.local_sink
    replay = await _connector_execute(
        container=container,
        workspace_id=WORKSPACE,
        brand_id=None,
        platform="facebook",
        caption=draft,
        topic="local connected simulation",
        decision_id="decision-connected",
        idempotency_key="connected:sink:1",
        allow_simulate=False,
        execution_managed=True,
    )

    assert receipt["status"] == "succeeded"
    assert receipt["platform_post_id"].startswith("local-sink-")
    assert receipt["mode"] == "local_sink"
    assert receipt["simulated"] is True
    assert replay["platform_post_id"] == receipt["platform_post_id"]
    assert sink.network_calls == 0
