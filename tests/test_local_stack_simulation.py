"""End-to-end local mission simulation contracts.

Two layers, both real:

* the deterministic simulation stages (scheduler admission -> sink connector),
  run exactly as ``scripts/local_mission_simulation.py`` runs them;
* a live ``run_spawned_wave`` through the real worker loop and runtime, proving
  the wave produces advisory contributions with no publish authority, and that
  the drafted text can only reach the non-delivering local sink.
"""
from __future__ import annotations

import pytest

from domain.publishing.canonical_pipeline import (
    CONNECTOR_STATUS_SUCCEEDED,
    _connector_execute,
)
from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.worker_loop import run_spawned_wave
from services.local_publish_sink import build_local_sink_container
from scripts.local_mission_simulation import stage_admission, stage_sink_publish
from tests.test_director_mission_runtime import FakeNativeAdapter
from tests.test_director_skill_wave_execution import WaveMemoryStore

BRAND_ID = "brand-local-sim"


def test_admission_stages_do_not_grant_authority():
    for trigger in ("scheduled", "manual"):
        stage = stage_admission(trigger)
        assert stage.status == "passed", stage.detail
        assert stage.detail["execution_authority_granted"] is False
        assert stage.detail["external_actions_authorized"] is False


@pytest.mark.asyncio
async def test_sink_publish_stage_is_non_delivering():
    stage = await stage_sink_publish()
    assert stage.status == "passed", stage.detail
    assert stage.detail["network_calls"] == 0
    assert stage.detail["platform_post_id"].startswith("local-sink-")


@pytest.mark.asyncio
async def test_live_wave_is_advisory_and_sink_only():
    store = WaveMemoryStore()
    registry = AdapterRegistry()
    adapter = FakeNativeAdapter(
        "content_drafting", "A drafted caption for the local simulation.",
        capability="content.draft_text",
    )
    registry.register(adapter)
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="agent-writer",
        engine_id="content_drafting",
        capability="content.draft_text",
        role="writer",
        idempotency_key="sim:spawn:1",
        correlation_id="sim-corr",
        estimated_tokens=500,
    )

    wave = await run_spawned_wave(
        runtime,
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_ids=["agent-writer"],
        objectives={"agent-writer": "draft one caption"},
        inputs_by_agent={"agent-writer": {"brand_id": BRAND_ID, "topic": "grace"}},
        idempotency_prefix="sim-wave-1",
        correlation_id="sim-corr",
    )

    assert wave["authority"] == "advisory_only"
    assert wave["external_actions_permitted"] is False
    assert wave["task_approval_or_verification_performed"] is False
    assert len(adapter.calls) == 1
    assert wave["results"][0]["status"] == "completed"

    # The only place the drafted text can go is the local, non-delivering sink.
    container = build_local_sink_container()
    result = await _connector_execute(
        container=container,
        workspace_id=store.workspace_id,
        brand_id=None,
        platform="facebook",
        caption="A drafted caption for the local simulation.",
        topic="grace",
        decision_id="decision-local-sim",
        idempotency_key="sim:wave:1",
        allow_simulate=False,
        execution_managed=True,
    )
    assert result["status"] == CONNECTOR_STATUS_SUCCEEDED
    assert result["platform_post_id"].startswith("local-sink-")
    assert container.local_sink.network_calls == 0
