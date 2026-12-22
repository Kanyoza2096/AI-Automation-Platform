"""Advisory runtime additions: upstream evidence passing + advisory outcomes.

``wave_integration`` selects and orders skills; this module proves the two
caller-side responsibilities are real and never authority:

* a downstream agent actually receives an upstream task's completed summary and
  evidence as bounded context in its dispatched inputs;
* a finished wave's skill lineage is recorded as advisory-only outcomes and is
  offered to OODA as explicitly inadmissible candidates.

The live tests drive the real ``run_coordinated_wave`` and the real worker loop;
only the durable store and provider adapters are in-memory doubles.
"""
from __future__ import annotations

import pytest

from services.director.orchestration.colony import run_coordinated_wave
from services.director.skills.wave_advisory import (
    inject_upstream_task_evidence,
    record_wave_skill_advisory,
)
from tests.test_director_skill_wave_integration import (
    SkillAwareRuntime,
    _agents,
    _inputs,
    _plan,
    _runtime,
    _wave_registry,
    _wave_service,
)
from tests.system.colony_integration_harness import InMemoryDurableColonyStore


def _snapshot(agents):
    from types import SimpleNamespace

    return SimpleNamespace(state_snapshot={"agents": agents})


def _completed(task_id: str, summary: str, ref: str = "kb:doc-1") -> dict:
    return {
        "task_id": task_id,
        "capability": "wave.kb",
        "status": "completed",
        "contribution": {
            "status": "completed",
            "summary": summary,
            "evidence": [{"ref": ref}],
        },
    }


# ---------------------------------------------------------------------------
# Evidence passing
# ---------------------------------------------------------------------------

def test_upstream_task_evidence_reaches_downstream_agent():
    snapshot = _snapshot(
        {
            "agent-prior": _completed("task-kb", "prior brand material about grace"),
            "agent-draft": {"task_id": "task-draft", "status": "spawned"},
        }
    )
    dispatch_inputs = {
        "agent-draft": {"task_id": "task-draft", "depends_on": ["task-kb"], "topic": "grace"},
    }

    injected = inject_upstream_task_evidence(
        dispatch_inputs, {"agent-draft": {"depends_on": ["task-kb"]}}, snapshot
    )

    assert injected == {"agent-draft": ["task-kb"]}
    material = dispatch_inputs["agent-draft"]["source_material"]
    assert "KDO_SKILL_EVIDENCE_JSON" in material
    assert "prior brand material about grace" in material
    assert "not raw source or independent verification" in material


def test_no_upstream_evidence_when_dependencies_are_empty():
    snapshot = _snapshot({"agent-prior": _completed("task-kb", "prior")})
    dispatch_inputs = {"agent-draft": {"task_id": "task-draft", "depends_on": [], "topic": "x"}}

    injected = inject_upstream_task_evidence(
        dispatch_inputs, {"agent-draft": {"depends_on": []}}, snapshot
    )

    assert injected == {}
    assert "source_material" not in dispatch_inputs["agent-draft"]


def test_failed_upstream_contribution_is_not_used():
    failed = {
        "task_id": "task-kb",
        "status": "failed",
        "contribution": {"status": "failed", "summary": "boom", "evidence": []},
    }
    snapshot = _snapshot({"agent-prior": failed})
    dispatch_inputs = {"agent-draft": {"task_id": "task-draft", "depends_on": ["task-kb"]}}

    injected = inject_upstream_task_evidence(
        dispatch_inputs, {"agent-draft": {"depends_on": ["task-kb"]}}, snapshot
    )

    assert injected == {}
    assert "source_material" not in dispatch_inputs["agent-draft"]


def test_existing_source_material_is_preserved_and_evidence_is_bounded():
    snapshot = _snapshot({"agent-prior": _completed("task-kb", "x" * 5000)})
    dispatch_inputs = {
        "agent-draft": {
            "task_id": "task-draft",
            "depends_on": ["task-kb"],
            "source_material": "task brief",
        }
    }

    inject_upstream_task_evidence(
        dispatch_inputs,
        {"agent-draft": {"depends_on": ["task-kb"]}},
        snapshot,
        max_chars=200,
    )

    material = dispatch_inputs["agent-draft"]["source_material"]
    assert material.startswith("task brief")
    assert len(material) <= 2000


# ---------------------------------------------------------------------------
# Advisory outcome recording
# ---------------------------------------------------------------------------

def _wave_result(*, replayed: bool = False):
    return {
        "wave_id": "wave-1",
        "replayed": replayed,
        "results": [
            {"agent_id": "agent-kb", "status": "completed", "summary": "knowledge"},
            {"agent_id": "agent-draft", "status": "completed", "summary": "draft"},
        ],
    }


def test_records_advisory_outcomes_that_are_never_ooda_admissible():
    service = _wave_service()
    plan = _plan(service)

    report = record_wave_skill_advisory(
        service, plan, _wave_result(), mission_id="mission-a", workspace_id="workspace-a"
    )

    assert report is not None
    assert report["available"] is True
    assert report["status"] == "completed"
    assert report["publish_permitted"] is False
    assert report["execution_authority_granted"] is False
    assert report["task_approval_or_verification_performed"] is False
    assert len(report["advisory_candidates"]) == 2
    for candidate in report["advisory_candidates"]:
        assert candidate["advisory_only"] is True
        assert candidate["verified"] is False
        assert candidate["grants_publish_authority"] is False
        assert candidate["admissible_for_ooda"] is False
        assert candidate["publish_permitted"] is False
    assert len(service.executions("workspace-a", plan.plan.plan_id)) == 1


def test_recording_is_idempotent_for_the_same_wave():
    service = _wave_service()
    plan = _plan(service)

    first = record_wave_skill_advisory(
        service, plan, _wave_result(), mission_id="mission-a", workspace_id="workspace-a"
    )
    second = record_wave_skill_advisory(
        service, plan, _wave_result(), mission_id="mission-a", workspace_id="workspace-a"
    )

    assert first["execution_id"] == second["execution_id"]
    assert len(service.executions("workspace-a", plan.plan.plan_id)) == 1


def test_replayed_wave_is_not_recorded():
    service = _wave_service()
    plan = _plan(service)

    report = record_wave_skill_advisory(
        service,
        plan,
        _wave_result(replayed=True),
        mission_id="mission-a",
        workspace_id="workspace-a",
    )

    assert report is None
    assert service.executions("workspace-a", plan.plan.plan_id) == ()


def test_ooda_sink_receives_inadmissible_candidates():
    service = _wave_service()
    plan = _plan(service)
    seen: list = []

    record_wave_skill_advisory(
        service,
        plan,
        _wave_result(),
        mission_id="mission-a",
        workspace_id="workspace-a",
        ooda_sink=seen.append,
    )

    assert len(seen) == 1
    assert seen[0]
    assert all(item["admissible_for_ooda"] is False for item in seen[0])


def test_ooda_sink_failure_does_not_fail_recording():
    service = _wave_service()
    plan = _plan(service)

    def _boom(_candidates):
        raise RuntimeError("sink down")

    report = record_wave_skill_advisory(
        service,
        plan,
        _wave_result(),
        mission_id="mission-a",
        workspace_id="workspace-a",
        ooda_sink=_boom,
    )

    assert report is not None
    assert report["available"] is True


# ---------------------------------------------------------------------------
# Live runtime consumption
# ---------------------------------------------------------------------------

class _RecordingRuntime(SkillAwareRuntime):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.dispatched: dict[str, dict] = {}

    async def execute_agent(self, **kwargs):
        self.dispatched[str(kwargs["agent_id"])] = dict(kwargs.get("inputs") or {})
        return await super().execute_agent(**kwargs)


@pytest.mark.asyncio
async def test_live_wave_passes_evidence_and_records_advisory(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = InMemoryDurableColonyStore()
    registry = _wave_registry()
    runtime = _RecordingRuntime(
        store,
        adapters=registry,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agents=_agents(),
        task_status={"task-kb": "approved", "task-draft": "approved"},
        task_ids=["task-kb", "task-draft"],
    )
    # A prior step already produced knowledge for task-kb (different agent, so
    # the current wave's selected set is unchanged).
    runtime.snapshot_agents["agent-prior"] = _completed(
        "task-kb", "prior brand material about grace"
    )
    service = _wave_service(registry)

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-kb", "agent-draft"],
        objectives={"agent-kb": "retrieve", "agent-draft": "draft"},
        inputs_by_agent=_inputs(),
        idempotency_prefix="colony-skill-advisory-01",
        correlation_id="correlation-colony-skill-advisory-01",
        timeout_seconds=60,
        skill_service=service,
    )

    assert result["status"] == "completed"
    # Evidence was reported and actually delivered to the downstream adapter.
    assert result["skill_evidence"] == {"agent-draft": ["task-kb"]}
    delivered = runtime.dispatched["agent-draft"].get("source_material") or ""
    assert "prior brand material about grace" in delivered
    assert "KDO_SKILL_EVIDENCE_JSON" in delivered
    # Advisory outcomes are recorded and never grant anything.
    advisory = result["skill_advisory"]
    assert advisory is not None and advisory["available"] is True
    assert advisory["publish_permitted"] is False
    assert all(item["admissible_for_ooda"] is False for item in advisory["advisory_candidates"])
    # Durable claims were still taken and released: dispatch is unchanged.
    assert store.admissions
    assert store.release_attempts


@pytest.mark.asyncio
async def test_live_wave_without_skill_plan_keeps_the_plain_path(monkeypatch):
    monkeypatch.delenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", raising=False)
    store = InMemoryDurableColonyStore()
    runtime, registry = _runtime(store, _agents())

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-kb", "agent-draft"],
        objectives={"agent-kb": "retrieve", "agent-draft": "draft"},
        inputs_by_agent=_inputs(),
        idempotency_prefix="colony-plain-01",
        correlation_id="correlation-colony-plain-01",
        timeout_seconds=60,
        skill_service=_wave_service(registry),
    )

    assert result["status"] == "completed"
    assert "skill_advisory" not in result
    assert "skill_evidence" not in result
