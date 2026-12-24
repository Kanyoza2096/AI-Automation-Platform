"""Phase 5 — one complete multi-agent organism mission.

This is the system-level spine proof. It composes the real Director
decomposition, admission, bounded advisory colony, governed Action Kernel,
canonical evidence, signed independent verification, terminal state and OODA
feedback on deterministic in-process doubles.

It does **not** prove production readiness. It proves that the local composition
preserves the KDO authority boundaries:

- planning and colony execution are advisory only and never publish;
- admission is required before any handler or adapter;
- the governed action executes exactly once and replay never repeats the side
  effect;
- a task may complete only after an independent, signed PASS over canonical
  evidence, and producer self-attestation is structurally impossible;
- execution receipts update the decision but are never promoted to verified
  business outcomes.
"""
from __future__ import annotations

import pytest

from core.autonomous_loop import AutonomousLoop
from core.outcome_feedback import record_action_outcome
from services.director.evidence_verification import (
    VerificationContractError,
    build_verification_record,
    evidence_hashes_for_refs,
    verification_allows_completion,
)
from services.director.models import Status
from services.director.orchestration.swarm_planning import SwarmLimits

from tests.system.organism_harness import (
    ORGANISM_ACTION,
    SPINE_STAGES,
    StageLedger,
    assemble_mission_receipt,
    build_governed_mission,
    build_strategic_plan,
    colony_assignments,
    deliver_verified_outcome,
    execute_governed_task,
    issue_independent_verification,
    run_colony,
    seed_ooda_decision,
    verified_outcome_from_kernel_result,
)


@pytest.mark.asyncio
async def test_one_organism_mission_spans_request_to_ooda():
    ledger = StageLedger()

    workspace_id = "ws-organism-e2e"
    mission_id = "mission-organism-e2e"
    task_id = "task-organism-e2e"

    # 1. Organisational request -> advisory strategic decomposition.
    plan = build_strategic_plan()
    assert plan["schema_version"] == "kdo.director.strategic-plan.v1"
    assert plan["advisory_only"] is True
    assert plan["execution_started"] is False
    assert plan["tasks_created"] is False
    assert [step["step_id"] for step in plan["steps"]] == ["review", "recommend"]
    assert plan["steps"][1]["depends_on"] == ["review"]
    assert all(step["authority"] == "none" for step in plan["steps"])
    ledger.record("request", steps=[step["step_id"] for step in plan["steps"]])

    # 2. Mission admission and the exact Director-bound approval.
    governed = build_governed_mission(
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
    )
    admission = await governed.authority.require_task(
        task=governed.task,
        capability=governed.director.capabilities[ORGANISM_ACTION],
    )
    assert admission.allowed is True
    assert admission.owner == "legacy_director"
    assert admission.mission_id == mission_id
    assert admission.task_id == task_id
    ledger.record("admission", owner=admission.owner, source=admission.admission_source)

    # 3. Colony decomposition: the planner bounds a specialist roster per step.
    colony = await run_colony(
        plan=plan,
        limits=SwarmLimits(
            max_agents=4,
            max_parallel_agents=2,
            max_agents_per_task=1,
            max_total_estimated_tokens=4000,
        ),
        mission_id=mission_id,
        workspace_id=workspace_id,
        assignments=colony_assignments(plan, roles={"review": "Theologian", "recommend": "Writer"}),
    )
    assert colony.plan is not None
    assert len(colony.plan.selected) == 2
    selected_task_ids = sorted(candidate.task_id for candidate in colony.plan.selected)
    assert selected_task_ids == ["recommend", "review"]
    assert colony.plan.estimated_tokens == 1200
    ledger.record("decomposition", selected=selected_task_ids)

    # 4. Concurrent claims: every selected agent is claimed exactly once and the
    #    wave stays advisory only.
    assert colony.wave is not None
    assert colony.wave["status"] == "completed"
    assert colony.wave["authority"] == "advisory_only"
    assert colony.wave["external_actions_permitted"] is False
    assert colony.wave["task_approval_or_verification_performed"] is False
    assert colony.runtime is not None
    claimed = sorted(colony.runtime.store.claims)
    assert claimed == sorted(candidate.agent_id for candidate in colony.plan.selected)
    assert sorted(colony.runtime.executed_agent_ids) == claimed
    assert len(colony.runtime.calls) == 2
    ledger.record("claims", claimed=len(claimed))

    # 5. Native-engine action through the governed Action Kernel.
    executed = await execute_governed_task(governed)
    assert executed.status is Status.COMPLETED
    assert executed.error is None
    assert governed.calls == [1], "the governed handler must run exactly once"
    kernel_result = executed.result
    assert kernel_result["status"] == "succeeded"
    assert kernel_result["replayed"] is False
    assert kernel_result["intent_id"].startswith("act_")
    assert kernel_result["execution_id"].startswith("exe_")
    ledger.record("action", intent_id=kernel_result["intent_id"])

    # 6. Evidence capture: mission, task, decision, intent, outbox and ledger
    #    receipt are bound in one canonical record.
    outbox_row = governed.outbox.get_outbox(kernel_result["intent_id"])
    ledger_record = governed.kernel.executor.ledger._memory[f"idem-{task_id}"]
    receipt = assemble_mission_receipt(
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
        decision_id=governed.decision.decision_id,
        kernel_result=kernel_result,
        outbox_row=outbox_row,
        ledger_record=ledger_record,
    )
    assert receipt["mission_id"] == mission_id
    assert receipt["task_id"] == task_id
    assert receipt["workspace_id"] == workspace_id
    assert receipt["decision_id"] == governed.decision.decision_id
    assert receipt["intent_id"] == receipt["outbox_intent_id"] == kernel_result["intent_id"]
    assert receipt["execution_id"] == receipt["outbox_execution_id"] == receipt["ledger_execution_id"]
    assert receipt["outbox_status"] == "succeeded"
    assert receipt["outbox_mission_id"] == mission_id
    assert receipt["outbox_task_id"] == task_id
    assert receipt["ledger_workspace_id"] == workspace_id
    ledger.record("evidence", receipt_status=receipt["outbox_status"])

    # 7. Independent verification: only a signed PASS from a verifier that is
    #    distinct from the producer permits completion.
    verified = issue_independent_verification(
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
        producer_id="writer-engine",
    )
    assert verification_allows_completion(verified.verification) is True
    assert verified.authority.completion_allowed(verified.verification) is True

    # Producer self-attestation cannot even be constructed, let alone issued.
    with pytest.raises(VerificationContractError, match="independent_verifier_matches_producer"):
        build_verification_record(
            verification_id="self-attested",
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            verifier_id="writer-engine",
            producer_id="writer-engine",
            method="self_review",
            independent=True,
            evidence_refs=verified.evidence_refs,
            checked_evidence_hashes=evidence_hashes_for_refs(verified.evidence_refs),
            result="PASS",
            reason="producer_self_attestation",
        )

    non_independent = build_verification_record(
        verification_id="operator-attested",
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
        verifier_id="independent-reviewer",
        producer_id="writer-engine",
        method="operator_attestation",
        independent=False,
        evidence_refs=verified.evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(verified.evidence_refs),
        result="PASS",
        reason="not_independent",
    )
    assert verification_allows_completion(non_independent) is False
    assert verified.authority.completion_allowed(non_independent) is False
    ledger.record("verification", verifier=verified.verification.verifier_id)

    # 8. Terminal state: replay is idempotent and never repeats the side effect.
    governed.task.status = Status.APPROVED
    replayed = await governed.director._execute_async(governed.task.id)
    assert replayed.status is Status.COMPLETED
    assert replayed.result["replayed"] is True
    assert governed.calls == [1]
    assert governed.task.status is Status.COMPLETED
    ledger.record("terminal", status=governed.task.status.value)

    # 9. OODA feedback: the verified execution receipt updates the decision, but
    #    it is telemetry, not a verified business outcome.
    verified_outcome = verified_outcome_from_kernel_result(kernel_result)
    assert verified_outcome.verified is True
    assert verified_outcome.outcome == "success"

    loop = AutonomousLoop(workspace_id=workspace_id)
    seed_ooda_decision(
        loop,
        governed.decision.decision_id,
        action=ORGANISM_ACTION,
        workspace_id=workspace_id,
    )
    feedback = await record_action_outcome(
        outcome="success",
        decision_id=governed.decision.decision_id,
        workspace_id=workspace_id,
        score=None,
        source="server_execution_receipt_verifier",
        verified=True,
        outcome_kind="execution_receipt",
        evidence_refs=(f"action_kernel:{kernel_result['execution_id']}",),
        provenance={
            "verified_by": "server_execution_receipt_verifier",
            "mission_id": mission_id,
            "task_id": task_id,
            "intent_id": kernel_result["intent_id"],
            "execution_id": kernel_result["execution_id"],
        },
        metadata={
            "mission_id": mission_id,
            "task_id": task_id,
            "intent_id": kernel_result["intent_id"],
            "execution_id": kernel_result["execution_id"],
        },
    )
    assert feedback["ok"] is True
    assert feedback["verified"] is True
    assert feedback["outcome_kind"] == "execution_receipt"
    assert feedback["business_outcome_verified"] is False

    learned = await deliver_verified_outcome(
        loop,
        decision_id=governed.decision.decision_id,
        verified=verified_outcome,
        correlation_id=f"corr-{task_id}",
    )
    assert learned is False
    assert loop._metrics.verified_outcomes_learned == 0
    ledger.record("ooda", learned_business_outcome=False)

    # The ledger proves every spine stage ran, in order.
    assert ledger.names == list(SPINE_STAGES)
    ledger.require_complete()
