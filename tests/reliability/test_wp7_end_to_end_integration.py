"""WP7 — governed end-to-end integration proof.

This is a local deterministic proof, not a production or live-provider
acceptance claim. It exercises the real AI Brain evidence/policy path, the real
Director admission and orchestration path, the real bounded swarm runner, the
real engineering-worker handoff contract, the canonical DecisionGate and the
Action Kernel outbox boundary on local fakes only.
"""
from __future__ import annotations

import pytest

from core.autonomous_loop import AutonomousLoop
from core.decision_gate import decision_gate
from core.outcome_feedback import record_action_outcome
from core.request_context import RequestContext
from services.director import Director
from services.director.execution_authority import (
    InMemoryMissionAuthorityStore,
    MissionExecutionAuthority,
)
from services.director.models import Status
from services.director.orchestration.worker_loop import run_spawned_wave
from services.intelligence_action_kernel_handoff import IntelligenceActionKernelHandoff
from services.intelligence_governed_capability import build_intelligence_action_capability
from services.intelligence_policy_governance import GovernanceDisposition
from tests.reliability.wp5_mission_proof_harness import (
    deliver_verified_outcome,
    seed_ooda_decision,
    verified_outcome_from_kernel_result,
)
from tests.reliability.wp7_integration_harness import (
    WP7OutboxSubstrate,
    WP7SwarmRuntime,
    build_ai_brain_action,
    build_director_task,
    build_director_with_mission_admission,
    build_engineering_worker_handoff,
    build_intelligence_capability,
    build_receipt,
    build_wp7_kernel,
)

ACTION = "wp7_governed_action"


def _request_context(workspace_id: str) -> RequestContext:
    return RequestContext(
        principal_id="operator-wp7",
        workspace_id=workspace_id,
        role="owner",
        permissions=("write",),
        correlation_id="corr-wp7",
    )


@pytest.mark.asyncio
async def test_ai_brain_to_director_to_action_kernel_outbox_and_ooda(tmp_path):
    workspace_id = "ws-wp7"
    mission_id = "mission-wp7"
    task_id = "task-wp7"

    ai = build_ai_brain_action(
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
        action_type=ACTION,
    )
    assert ai.evaluation.disposition is GovernanceDisposition.APPROVED
    assert ai.action_intent is not None
    assert ai.admission is not None

    outbox = WP7OutboxSubstrate()
    calls: list[int] = []
    kernel = build_wp7_kernel(outbox=outbox, calls=calls, action_type=ACTION)
    context = _request_context(workspace_id)

    director = build_director_with_mission_admission(
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
    )
    capability = build_intelligence_action_capability(
        kernel=kernel,
        graph=ai.graph,
        admission=ai.admission,
        action_intent_node_id=ai.action_intent.node_id,
        policy=ai.policy,
        evaluation=ai.evaluation,
        request_context=context,
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
        outbox_reader=outbox.get_outbox,
        process_outbox=kernel.process_outbox_row,
    )
    task = build_director_task(
        director=director,
        capability=capability,
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
        action_type=ACTION,
        idempotency_key=ai.idempotency_key,
    )

    # Real bounded swarm runtime: only the persisted specialist runs, and the
    # wave is advisory only.
    runtime = WP7SwarmRuntime()
    wave = await run_spawned_wave(
        runtime,
        mission_id=mission_id,
        workspace_id=workspace_id,
        agent_ids=["eng-specialist"],
        objectives={"eng-specialist": "Review the governed request."},
        idempotency_prefix="wave-wp7",
        correlation_id="corr-wp7",
    )
    assert wave["status"] == "completed"
    assert wave["authority"] == "advisory_only"
    assert wave["external_actions_permitted"] is False
    assert len(runtime.calls) == 1

    # Engineering-worker handoff is coordination evidence, not execution
    # authority.
    handoff, assignment = build_engineering_worker_handoff(tmp_path, workspace_id)
    handoff.offer(handoff_id="handoff-wp7", assignment_id=assignment.assignment_id)
    acknowledged = handoff.acknowledge(
        handoff_id="handoff-wp7-ack", assignment_id=assignment.assignment_id
    )
    assert acknowledged.state.value == "acknowledged"
    assert acknowledged.coordination_only is True
    assert acknowledged.authorization_granted is False
    assert acknowledged.execution_requested is False
    assert acknowledged.provider_called is False
    handoff_context = handoff.context(assignment.assignment_id)
    assert handoff_context["authorization_granted"] is False
    assert handoff_context["execution_requested"] is False

    executed = await director._execute_async(task.id)
    assert executed.status is Status.COMPLETED, (
        executed.status,
        executed.error,
        executed.result,
    )
    assert calls == [1], "the governed outbox worker must run exactly once"
    kernel_result = executed.result
    assert kernel_result["status"] == "succeeded"
    assert kernel_result["intent_id"].startswith("act_")
    assert kernel_result["execution_id"].startswith("exe_")
    assert kernel_result["mission_id"] == mission_id
    assert kernel_result["task_id"] == task_id
    assert kernel_result["workspace_id"] == workspace_id
    assert kernel_result["decision_id"]

    gate_decision = decision_gate.get(kernel_result["decision_id"])
    assert gate_decision is not None
    assert gate_decision.approved is True
    assert gate_decision.workspace_id == workspace_id
    assert gate_decision.action_name == ACTION

    outbox_row = outbox.get_outbox(kernel_result["intent_id"])
    assert outbox_row["status"] == "succeeded"
    assert outbox_row["workspace_id"] == workspace_id
    assert outbox_row["decision_id"] == kernel_result["decision_id"]
    assert outbox_row["parameters"]["mission_id"] == mission_id
    assert outbox_row["parameters"]["task_id"] == task_id

    ledger_record = kernel.executor.ledger._memory[ai.idempotency_key]
    receipt = build_receipt(
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
        decision_id=kernel_result["decision_id"],
        kernel_result=kernel_result,
        outbox_row=outbox_row,
        ledger_record=ledger_record,
    )
    assert receipt["mission_id"] == mission_id
    assert receipt["task_id"] == task_id
    assert receipt["workspace_id"] == workspace_id
    assert receipt["decision_id"] == kernel_result["decision_id"]
    assert receipt["intent_id"] == kernel_result["intent_id"]
    assert receipt["outbox_intent_id"] == kernel_result["intent_id"]
    assert receipt["outbox_mission_id"] == mission_id
    assert receipt["outbox_task_id"] == task_id
    assert receipt["outbox_workspace_id"] == workspace_id
    assert receipt["outbox_decision_id"] == kernel_result["decision_id"]
    assert receipt["ledger_workspace_id"] == workspace_id
    assert receipt["ledger_idempotency_key"] == ai.idempotency_key
    assert receipt["provider_object_id"] == "obj-wp7"

    # Replay must not repeat the handler side effect.
    task.status = Status.APPROVED
    replayed = await director._execute_async(task.id)
    assert replayed.status is Status.COMPLETED
    assert replayed.result["replayed"] is True
    assert calls == [1], "replay must not repeat the handler side effect"

    verified = verified_outcome_from_kernel_result(kernel_result)
    assert verified.verified is True
    assert verified.outcome == "success"

    loop = AutonomousLoop(workspace_id=workspace_id)
    seed_ooda_decision(
        loop, kernel_result["decision_id"], action=ACTION, workspace_id=workspace_id
    )
    feedback = await record_action_outcome(
        outcome="success",
        decision_id=kernel_result["decision_id"],
        workspace_id=workspace_id,
        score=None,
        source="server_execution_receipt_verifier",
        outcome_kind="execution_receipt",
        metadata={
            "mission_id": mission_id,
            "task_id": task_id,
            "intent_id": kernel_result["intent_id"],
            "execution_id": kernel_result["execution_id"],
        },
        verified=True,
        evidence_refs=[f"outbox:{receipt['outbox_intent_id']}"],
        provenance={
            "verified_by": "server_execution_receipt_verifier",
            "execution_id": kernel_result["execution_id"],
        },
    )
    assert feedback["ok"] is True
    assert feedback["verified"] is True
    assert feedback["outcome_kind"] == "execution_receipt"
    assert feedback["business_outcome_verified"] is False
    learned = await deliver_verified_outcome(
        loop,
        decision_id=kernel_result["decision_id"],
        verified=verified,
        correlation_id=f"corr-{task_id}",
    )
    assert learned is False
    assert loop._metrics.verified_outcomes_learned == 0


def test_denied_governance_creates_no_action_intent_or_side_effect():
    ai = build_ai_brain_action(
        workspace_id="ws-wp7-denied",
        action_type=ACTION,
        confidence=0.10,
    )
    assert ai.evaluation.disposition is GovernanceDisposition.REJECTED
    assert ai.action_intent is None
    assert ai.admission is None

    outbox = WP7OutboxSubstrate()
    calls: list[int] = []
    build_wp7_kernel(outbox=outbox, calls=calls, action_type=ACTION)
    assert calls == []
    assert outbox.outbox == {}


@pytest.mark.asyncio
async def test_cross_workspace_ai_action_is_denied_before_handler():
    ai = build_ai_brain_action(
        workspace_id="ws-wp7-a",
        mission_id="mission-wp7-a",
        task_id="task-wp7-a",
        action_type=ACTION,
    )
    assert ai.action_intent is not None
    assert ai.admission is not None

    outbox = WP7OutboxSubstrate()
    calls: list[int] = []
    kernel = build_wp7_kernel(outbox=outbox, calls=calls, action_type=ACTION)
    foreign_context = _request_context("ws-wp7-b")

    with pytest.raises(PermissionError):
        await IntelligenceActionKernelHandoff(kernel=kernel).handoff(
            graph=ai.graph,
            admission=ai.admission,
            action_intent_node_id=ai.action_intent.node_id,
            policy=ai.policy,
            evaluation=ai.evaluation,
            request_context=foreign_context,
        )

    assert calls == []
    assert outbox.outbox == {}


@pytest.mark.asyncio
async def test_denied_mission_admission_blocks_director_handler(tmp_path):
    workspace_id = "ws-wp7-no-admission"
    mission_id = "mission-wp7-no-admission"
    task_id = "task-wp7-no-admission"
    ai = build_ai_brain_action(
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
        action_type=ACTION,
    )
    outbox = WP7OutboxSubstrate()
    calls: list[int] = []
    kernel = build_wp7_kernel(outbox=outbox, calls=calls, action_type=ACTION)
    context = _request_context(workspace_id)
    capability = build_intelligence_action_capability(
        kernel=kernel,
        graph=ai.graph,
        admission=ai.admission,
        action_intent_node_id=ai.action_intent.node_id,
        policy=ai.policy,
        evaluation=ai.evaluation,
        request_context=context,
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
    )

    director = Director(supabase_client=None)
    director.set_execution_authority(
        MissionExecutionAuthority(InMemoryMissionAuthorityStore())
    )
    task = build_director_task(
        director=director,
        capability=capability,
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
        action_type=ACTION,
        idempotency_key=ai.idempotency_key,
    )

    result = await director._execute_async(task.id)

    assert result.status is Status.FLAGGED
    assert result.error == "mission_authority_denied:mission_admission_required"
    assert calls == []
    assert outbox.outbox == {}


def test_engineering_worker_handoff_tamper_fails_closed(tmp_path):
    handoff, assignment = build_engineering_worker_handoff(tmp_path, "ws-wp7-worker")
    offered = handoff.offer(handoff_id="handoff-wp7-tamper", assignment_id=assignment.assignment_id)
    tampered = type(offered)(**{**offered.__dict__, "worker_id": "evil"})
    with pytest.raises(ValueError):
        handoff.assert_integrity(tampered)


@pytest.mark.asyncio
async def test_terminal_execution_failure_is_truthful_but_not_business_failure(tmp_path):
    workspace_id = "ws-wp7-failure"
    mission_id = "mission-wp7-failure"
    task_id = "task-wp7-failure"
    ai = build_ai_brain_action(
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
        action_type=ACTION,
    )
    outbox = WP7OutboxSubstrate()
    calls: list[int] = []
    kernel = build_wp7_kernel(
        outbox=outbox,
        calls=calls,
        action_type=ACTION,
        handler_result={"ok": False, "error": "provider rejected the action"},
    )
    context = _request_context(workspace_id)
    director = build_director_with_mission_admission(
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
    )
    capability = build_intelligence_action_capability(
        kernel=kernel,
        graph=ai.graph,
        admission=ai.admission,
        action_intent_node_id=ai.action_intent.node_id,
        policy=ai.policy,
        evaluation=ai.evaluation,
        request_context=context,
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
        outbox_reader=outbox.get_outbox,
        process_outbox=kernel.process_outbox_row,
    )
    task = build_director_task(
        director=director,
        capability=capability,
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
        action_type=ACTION,
        idempotency_key=ai.idempotency_key,
    )

    executed = await director._execute_async(task.id)
    assert executed.status is Status.FAILED
    assert calls == [1]
    kernel_result = executed.result
    assert kernel_result["status"] == "failed"
    assert kernel_result["output"]["error"] == "provider rejected the action"

    verified = verified_outcome_from_kernel_result(kernel_result)
    assert verified.verified is True
    assert verified.outcome == "failure"

    loop = AutonomousLoop(workspace_id=workspace_id)
    seed_ooda_decision(
        loop, kernel_result["decision_id"], action=ACTION, workspace_id=workspace_id
    )
    feedback = await record_action_outcome(
        outcome="failure",
        decision_id=kernel_result["decision_id"],
        workspace_id=workspace_id,
        score=0.0,
        source="action_kernel_terminal_failure",
        verified=False,
        outcome_kind="decision_outcome",
        evidence_refs=[f"decision:{kernel_result['decision_id']}"],
    )
    assert feedback["ok"] is False
    assert feedback["verified"] is False
    assert feedback["learning_eligible"] is False
    learned = await deliver_verified_outcome(
        loop,
        decision_id=kernel_result["decision_id"],
        verified=verified,
    )
    assert learned is False
    assert loop._metrics.verified_outcomes_learned == 0
    assert loop.intelligence._decision_history[-1].get("outcome") is None


@pytest.mark.asyncio
async def test_unverified_outcome_is_not_learned():
    verified = verified_outcome_from_kernel_result(
        {
            "status": "uncertain",
            "intent_id": "act_wp7_uncertain",
            "execution_id": "exe_wp7_uncertain",
        }
    )
    assert verified.verified is False
    assert verified.outcome is None

    loop = AutonomousLoop()
    seed_ooda_decision(loop, "dec-wp7-unverified", action=ACTION)
    learned = await deliver_verified_outcome(
        loop,
        decision_id="dec-wp7-unverified",
        verified=verified,
    )
    assert learned is False
    assert loop._metrics.verified_outcomes_learned == 0
