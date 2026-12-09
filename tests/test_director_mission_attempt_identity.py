"""Canonical task results must belong to the attempt that owns the executing claim.

Phase 1 requires duplicate execution to be controlled and task evidence to stay
attributable. ``task.started`` records the owning attempt on the durable
assignment; a result that does not carry that attempt identity is refused so a
superseded attempt cannot overwrite the canonical outcome of the current one.
"""
import asyncio
from datetime import datetime, timezone

import pytest

from services.director.orchestration import (
    AdapterRegistry,
    EngineContribution,
    MissionEventCommand,
    MissionOrchestrationRuntime,
    MissionRuntimeSnapshot,
    MissionStateMachine,
    MissionTransitionRejected,
)
from tests.test_director_mission_runtime import MemoryMissionStore


def _snapshot(*, status="admitted", version=0, state=None):
    return MissionRuntimeSnapshot(
        mission_id="mission-attempt-test",
        scope_type="workspace",
        workspace_id="workspace-attempt-test",
        version=version,
        status=status,
        phase="admission",
        task_ids=("task-a",),
        state_snapshot=state or MissionStateMachine.initial_state(["task-a"]),
    )


def _command(event_type, *, actor_type="director", actor_id="director",
             key=None, task_id=None, payload=None, **kwargs):
    return MissionEventCommand(
        event_type=event_type,
        idempotency_key=key or f"key-{event_type}",
        actor_type=actor_type,
        actor_id=actor_id,
        correlation_id="corr-attempt-test",
        task_id=task_id,
        payload=payload or {},
        **kwargs,
    )


def _advance(machine, snapshot, command):
    return machine.prepare(snapshot, command).next_snapshot


def _assigned(machine, current=None):
    return _advance(machine, current or _snapshot(), _command(
        "task.assigned", task_id="task-a",
        payload={"engine_id": "content_intelligence", "capability": "research.analyze"},
    ))


def _approved(machine, current):
    return _advance(machine, current, _command(
        "task.approved", actor_type="operator", actor_id="operator-1", task_id="task-a",
    ))


def _started(machine, current, attempt_id):
    return _advance(machine, current, _command(
        "task.started", actor_type="operator", actor_id="operator-1", task_id="task-a",
        payload={
            "attempt_id": attempt_id,
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
        },
    ))


def test_task_start_records_the_owning_attempt_on_the_assignment():
    machine = MissionStateMachine()
    current = _started(machine, _approved(machine, _assigned(machine)), "attempt-one")

    assignment = current.state_snapshot["task_assignments"]["task-a"]
    assert assignment["engine_id"] == "content_intelligence"
    assert assignment["attempt_id"] == "attempt-one"
    assert current.state_snapshot["task_status"]["task-a"] == "executing"


def test_result_without_attempt_identity_is_refused_while_executing():
    machine = MissionStateMachine()
    current = _started(machine, _approved(machine, _assigned(machine)), "attempt-one")

    with pytest.raises(MissionTransitionRejected, match="task_result_attempt_identity_mismatch"):
        machine.prepare(current, _command(
            "task.completed", actor_type="engine", actor_id="content_intelligence",
            task_id="task-a", payload={"summary": "Unattributed result"},
        ))


def test_superseded_attempt_cannot_complete_a_restarted_task():
    machine = MissionStateMachine()
    current = _started(machine, _approved(machine, _assigned(machine)), "attempt-one")

    current = _advance(machine, current, _command(
        "task.handoff.requested", actor_type="operator", actor_id="operator-1",
        task_id="task-a", recipient_type="engine", recipient_id="meta_engine",
        payload={"from_engine": "content_intelligence", "to_engine": "meta_engine"},
    ))
    current = _advance(machine, current, _command(
        "task.handoff.accepted", actor_type="operator", actor_id="operator-1",
        task_id="task-a", recipient_type="engine", recipient_id="meta_engine",
        payload={"engine_id": "meta_engine"},
    ))
    assert current.state_snapshot["task_assignments"]["task-a"]["engine_id"] == "meta_engine"
    assert current.state_snapshot["task_status"]["task-a"] == "approval_required"

    current = _approved(machine, current)
    current = _advance(machine, current, _command(
        "task.started", actor_type="operator", actor_id="operator-1", task_id="task-a",
        payload={
            "attempt_id": "attempt-two",
            "engine_id": "meta_engine",
            "capability": "research.analyze",
        },
    ))
    assert current.state_snapshot["task_assignments"]["task-a"]["attempt_id"] == "attempt-two"

    with pytest.raises(MissionTransitionRejected, match="task_result_attempt_identity_mismatch"):
        machine.prepare(current, _command(
            "task.completed", actor_type="engine", actor_id="meta_engine",
            task_id="task-a", payload={"summary": "Abandoned attempt result", "attempt_id": "attempt-one"},
        ))

    current = _advance(machine, current, _command(
        "task.completed", actor_type="engine", actor_id="meta_engine",
        task_id="task-a", payload={"summary": "Current attempt result", "attempt_id": "attempt-two"},
    ))
    assert current.state_snapshot["task_status"]["task-a"] == "completed"
    assert current.state_snapshot["task_results"]["task-a"]["summary"] == "Current attempt result"


def test_legacy_executing_assignment_without_attempt_identity_still_accepts_a_result():
    state = MissionStateMachine.initial_state(["task-a"])
    state["task_status"]["task-a"] = "executing"
    state["task_assignments"]["task-a"] = {
        "engine_id": "content_intelligence", "capability": "research.analyze",
    }
    current = _snapshot(status="running", version=3, state=state)

    updated = _advance(MissionStateMachine(), current, _command(
        "task.completed", actor_type="engine", actor_id="content_intelligence",
        task_id="task-a", payload={"summary": "Persisted before attempt binding"},
    ))
    assert updated.state_snapshot["task_status"]["task-a"] == "completed"


def test_blocked_task_without_a_start_needs_no_attempt_identity():
    machine = MissionStateMachine()
    current = _assigned(machine)

    updated = _advance(machine, current, _command(
        "task.blocked", actor_type="engine", actor_id="content_intelligence",
        task_id="task-a", payload={"reason": "Prerequisite evidence missing"},
    ))
    assert updated.state_snapshot["task_status"]["task-a"] == "blocked"


class GatedNativeAdapter:
    """Adapter whose every invocation waits on its own gate."""

    max_concurrency = 4
    timeout_seconds = 10.0

    def __init__(self, engine_id, capability="research.analyze"):
        self.engine_id = engine_id
        self.capabilities = frozenset({capability})
        self.calls = []
        self.gates = []

    async def invoke(self, context):
        gate = asyncio.Event()
        self.gates.append(gate)
        self.calls.append(context)
        await gate.wait()
        return EngineContribution(
            engine_id=self.engine_id,
            capability=context.capability,
            task_id=context.task_id,
            mission_id=context.mission_id,
            workspace_id=context.workspace_id,
            status="completed",
            summary=f"Result for {context.attempt_id}",
            confidence=0.7,
            source_metadata={"providers": ["test-provider"], "usage_tokens": 10},
            correlation_id=context.correlation_id,
        )

    async def wait_for_call(self, count, timeout=5):
        for _ in range(200):
            if len(self.calls) >= count:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"adapter {self.engine_id} did not reach {count} invocations")


@pytest.mark.asyncio
async def test_abandoned_attempt_result_is_refused_and_the_current_attempt_completes():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    first_engine = GatedNativeAdapter("content_intelligence")
    second_engine = GatedNativeAdapter("meta_engine")
    registry.register(first_engine)
    registry.register(second_engine)
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        default_timeout_seconds=10.0,
    )

    async def assign(engine_id, key):
        await runtime.assign_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id=engine_id,
            capability="research.analyze",
            idempotency_key=key,
            correlation_id="corr-attempt-test",
        )

    async def approve(hour, key):
        await runtime.approve_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-1",
            approved_at=datetime(2026, 12, 9, hour, 0, tzinfo=timezone.utc),
            idempotency_key=key,
            correlation_id=f"corr-{key}",
        )

    def execute(engine_id, attempt_id):
        return asyncio.create_task(runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id=engine_id,
            objective="Research the approved task.",
            inputs={"topic": "attempt identity"},
            operator_id="operator-1",
            idempotency_prefix=attempt_id,
            correlation_id=f"corr-{attempt_id}",
        ))

    async def handoff(from_engine, to_engine, key):
        await runtime.request_handoff(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-1",
            actor_engine_id=from_engine,
            to_engine_id=to_engine,
            reason="The assigned engine stopped responding.",
            idempotency_key=f"{key}-request",
            correlation_id=f"corr-{key}",
        )
        await runtime.accept_handoff(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-1",
            actor_engine_id=to_engine,
            idempotency_key=f"{key}-accept",
            correlation_id=f"corr-{key}",
        )

    await assign("content_intelligence", "assign-attempt-test")
    await approve(9, "approval-attempt-one")
    abandoned = execute("content_intelligence", "attempt-one")
    await first_engine.wait_for_call(1)

    # The abandoned attempt is re-armed to the other engine and then back, so the
    # superseded attempt and the live attempt share the same engine assignment.
    await handoff("content_intelligence", "meta_engine", "handoff-out")
    await approve(10, "approval-attempt-two")
    handoff_attempt = execute("meta_engine", "attempt-two")
    await second_engine.wait_for_call(1)
    await handoff("meta_engine", "content_intelligence", "handoff-back")
    await approve(11, "approval-attempt-three")
    live_execution = execute("content_intelligence", "attempt-three")
    await first_engine.wait_for_call(2)

    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert snapshot.state_snapshot["task_assignments"][store.task_id]["attempt_id"] == "attempt-three"
    assert snapshot.state_snapshot["task_status"][store.task_id] == "executing"

    first_engine.gates[0].set()
    with pytest.raises(MissionTransitionRejected, match="task_result_attempt_identity_mismatch"):
        await asyncio.wait_for(abandoned, timeout=5)

    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert snapshot.state_snapshot["task_status"][store.task_id] == "executing"
    assert "attempt-one" not in str(snapshot.state_snapshot.get("task_results") or {})
    assert store.task["status"] == "executing"
    assert not [
        event for event in store.events
        if event["event_type"] == "task.completed"
        and event["payload"].get("attempt_id") == "attempt-one"
    ]

    first_engine.gates[1].set()
    contribution = await asyncio.wait_for(live_execution, timeout=5)
    assert contribution.summary == "Result for attempt-three"

    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert snapshot.state_snapshot["task_status"][store.task_id] == "completed"
    assert snapshot.state_snapshot["task_results"][store.task_id]["summary"] == "Result for attempt-three"
    completions = [
        event for event in store.events if event["event_type"] == "task.completed"
    ]
    assert len(completions) == 1
    assert completions[0]["idempotency_key"] == "attempt-three:completed"
    assert completions[0]["payload"]["attempt_id"] == "attempt-three"
    # The intermediate handed-off attempt is superseded as well: releasing it now
    # cannot rewrite the canonical result or revive a closed task.
    assert handoff_attempt.done() is False
    second_engine.gates[0].set()
    with pytest.raises(MissionTransitionRejected, match="task_must_be_executing_before_result"):
        await asyncio.wait_for(handoff_attempt, timeout=5)
    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert snapshot.state_snapshot["task_results"][store.task_id]["summary"] == "Result for attempt-three"
