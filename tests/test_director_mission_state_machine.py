import pytest

from services.director.evidence_verification import (
    build_verification_record,
    evidence_hashes_for_refs,
)
from services.director.orchestration.state_machine import (
    MissionEventCommand,
    MissionRuntimeSnapshot,
    MissionRuntimeConflict,
    MissionStateMachine,
    MissionTransitionRejected,
)
from tests.verification_support import issue_with_authority_key, trusted_authority


def _snapshot(*, status="admitted", version=0, state=None):
    return MissionRuntimeSnapshot(
        mission_id="mission-state-test",
        scope_type="workspace",
        workspace_id="workspace-state-test",
        version=version,
        status=status,
        phase="admission",
        task_ids=("task-a",),
        state_snapshot=state or MissionStateMachine.initial_state(
            ["task-a"], max_tokens=1000, max_provider_calls=8, max_reasoning_rounds=3
        ),
    )


def _command(event_type, *, actor_type="director", actor_id="director",
             key=None, task_id=None, payload=None, **kwargs):
    return MissionEventCommand(
        event_type=event_type,
        idempotency_key=key or f"key-{event_type}",
        actor_type=actor_type,
        actor_id=actor_id,
        correlation_id="corr-state-test",
        task_id=task_id,
        payload=payload or {},
        **kwargs,
    )


def _advance(machine, snapshot, command):
    return machine.prepare(snapshot, command).next_snapshot


@pytest.mark.asyncio
async def test_exact_engine_question_retry_replays_before_duplicate_message_validation():
    from dataclasses import asdict

    machine = MissionStateMachine()
    assigned = _advance(machine, _snapshot(), _command(
        "task.assigned", task_id="task-a",
        payload={"engine_id": "content_intelligence", "capability": "research.analyze"},
    ))
    command = _command(
        "engine.question.asked",
        actor_type="engine",
        actor_id="content_intelligence",
        key="question-retry-key",
        task_id="task-a",
        recipient_type="engine",
        recipient_id="meta_engine",
        message_id="question-retry-1",
        thread_id="task:task-a",
        round_number=1,
        payload={
            "question": "Challenge the evidence.",
            "context": "Compare source provenance.",
            "recipient_capability": "review.analyze",
        },
    )
    original = machine.prepare(assigned, command)
    existing_event = asdict(original.event)

    class ReplayStore:
        async def find_event(self, **kwargs):
            assert kwargs == {
                "mission_id": assigned.mission_id,
                "scope_type": assigned.scope_type,
                "workspace_id": assigned.workspace_id,
                "idempotency_key": command.idempotency_key,
                "event_type": command.event_type,
                "task_id": command.task_id,
            }
            return existing_event

        async def get_mission(self, **kwargs):
            return {
                "mission_id": original.next_snapshot.mission_id,
                "scope_type": original.next_snapshot.scope_type,
                "workspace_id": original.next_snapshot.workspace_id,
                "version": original.next_snapshot.version,
                "status": original.next_snapshot.status,
                "phase": original.next_snapshot.phase,
                "task_ids": list(original.next_snapshot.task_ids),
                "state_snapshot": dict(original.next_snapshot.state_snapshot),
            }

        async def append_event(self, event):
            raise AssertionError("an exact event retry must not append again")

    replayed = await machine.commit(ReplayStore(), original.next_snapshot, command)
    assert replayed.version == original.next_snapshot.version
    assert replayed.state_snapshot["pending_questions"]["question-retry-1"]["to_engine"] == "meta_engine"

    conflicting = _command(
        "engine.question.asked",
        actor_type="engine",
        actor_id="content_intelligence",
        key="question-retry-key",
        task_id="task-a",
        recipient_type="engine",
        recipient_id="meta_engine",
        message_id="question-retry-1",
        thread_id="task:task-a",
        round_number=1,
        payload={
            "question": "A different question under the same key.",
            "context": "Compare source provenance.",
            "recipient_capability": "review.analyze",
        },
    )
    with pytest.raises(MissionRuntimeConflict, match="mission_event_idempotency_conflict"):
        await machine.commit(ReplayStore(), original.next_snapshot, conflicting)


def test_operator_handoff_journal_records_human_actor_and_engine_participants():
    machine = MissionStateMachine()
    state = MissionStateMachine.initial_state(["task-a"])
    state["task_status"]["task-a"] = "executing"
    state["task_assignments"]["task-a"] = {
        "engine_id": "content_intelligence",
        "capability": "research.analyze",
        "attempt": 1,
    }
    current = _snapshot(status="running", state=state)

    requested = machine.prepare(current, _command(
        "task.handoff.requested",
        actor_type="operator",
        actor_id="trusted-operator",
        task_id="task-a",
        recipient_type="engine",
        recipient_id="meta_engine",
        payload={
            "from_engine": "content_intelligence",
            "to_engine": "meta_engine",
            "reason": "Specialist review required",
        },
    )).next_snapshot

    assert requested.state_snapshot["pending_handoffs"]["task-a"] == "meta_engine"
    assert requested.state_snapshot["task_assignments"]["task-a"]["engine_id"] == "content_intelligence"

    accepted = machine.prepare(requested, _command(
        "task.handoff.accepted",
        actor_type="operator",
        actor_id="trusted-operator",
        task_id="task-a",
        recipient_type="engine",
        recipient_id="meta_engine",
        payload={"engine_id": "meta_engine"},
    )).next_snapshot

    assert accepted.state_snapshot["task_assignments"]["task-a"]["engine_id"] == "meta_engine"
    assert accepted.state_snapshot["task_status"]["task-a"] == "approval_required"
    assert accepted.state_snapshot["pending_handoffs"] == {}


def test_operator_handoff_rejects_source_engine_not_matching_assignment():
    machine = MissionStateMachine()
    state = MissionStateMachine.initial_state(["task-a"])
    state["task_status"]["task-a"] = "executing"
    state["task_assignments"]["task-a"] = {
        "engine_id": "content_intelligence",
        "capability": "research.analyze",
        "attempt": 1,
    }
    current = _snapshot(status="running", state=state)

    with pytest.raises(MissionTransitionRejected, match="handoff_operator_source_engine_mismatch"):
        machine.prepare(current, _command(
            "task.handoff.requested",
            actor_type="operator",
            actor_id="trusted-operator",
            task_id="task-a",
            recipient_type="engine",
            recipient_id="meta_engine",
            payload={
                "from_engine": "meta_engine",
                "to_engine": "meta_engine",
                "reason": "Forged source identity",
            },
        ))


def test_mission_requires_operator_approval_and_verification_before_completion():
    machine = MissionStateMachine()
    current = _snapshot()

    with pytest.raises(MissionTransitionRejected, match="task_approval_required_before_start"):
        machine.prepare(current, _command("task.started", task_id="task-a"))

    current = _advance(machine, current, _command(
        "task.assigned", task_id="task-a",
        payload={"engine_id": "content_intelligence", "capability": "research.analyze"},
    ))
    assert current.state_snapshot["task_status"]["task-a"] == "approval_required"

    with pytest.raises(MissionTransitionRejected, match="task_approval_requires_governed_actor"):
        machine.prepare(current, _command("task.approved", task_id="task-a"))

    current = _advance(machine, current, _command(
        "task.approved", actor_type="operator", actor_id="operator-1", task_id="task-a"
    ))
    current = _advance(machine, current, _command(
        "task.started", actor_type="operator", actor_id="operator-1", task_id="task-a",
        payload={"attempt_id": "attempt-state-test", "engine_id": "content_intelligence", "capability": "research.analyze"},
    ))
    with pytest.raises(MissionTransitionRejected, match="task_result_engine_assignment_mismatch"):
        machine.prepare(current, _command(
            "task.completed", actor_type="engine", actor_id="meta_engine",
            task_id="task-a", payload={"summary": "Wrong engine result"},
        ))

    current = _advance(machine, current, _command(
        "task.completed", actor_type="engine", actor_id="content_intelligence",
        task_id="task-a", payload={
            "summary": "Research completed",
            "findings": ["Finding A"],
            "recommendations": ["Recommendation A"],
            "confidence": 0.8,
        },
    ))
    assert current.state_snapshot["task_results"]["task-a"]["summary"] == "Research completed"

    with pytest.raises(MissionTransitionRejected, match="task_verification_evidence_required"):
        machine.prepare(current, _command("task.verified", task_id="task-a"))

    with pytest.raises(MissionTransitionRejected, match="task_verification_operator_attestation_invalid"):
        machine.prepare(current, _command(
            "task.verified", actor_type="operator", actor_id="operator-1", task_id="task-a",
            payload={
                "verification_ref": "verification-1",
                "verification_provenance": "operator_attested",
                "verification_attested_by": "caller-forged-actor",
            },
        ))

    evidence_refs = ("evidence-a",)
    record = build_verification_record(
        verification_id="verification-record-1",
        workspace_id="workspace-state-test",
        mission_id="mission-state-test",
        task_id="task-a",
        verifier_id="independent-reviewer",
        producer_id="content_intelligence",
        method="independent_review",
        independent=True,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        result="PASS",
        reason="Independent review passed.",
    )
    authority, _, _ = trusted_authority("independent-reviewer")
    record = issue_with_authority_key(authority, record)
    verification_payload = {
        "verification_ref": "verification-1",
        "verification_provenance": "independent_verifier",
        "verification_attested_by": "operator-1",
        "verification_verifier_id": record.verifier_id,
        "verification_producer_id": record.producer_id,
        "verification_independent": True,
        "verification_record": record.to_dict(),
    }
    with pytest.raises(
        MissionTransitionRejected, match="task_verification_authority_unavailable"
    ):
        machine.prepare(current, _command(
            "task.verified", actor_type="operator", actor_id="operator-1",
            task_id="task-a", payload=verification_payload,
        ))

    machine.verification_authority = authority
    current = _advance(machine, current, _command(
        "task.verified", actor_type="operator", actor_id="operator-1", task_id="task-a",
        payload=verification_payload,
    ))
    assert current.state_snapshot["task_status"]["task-a"] == "verified"
    verified_result = current.state_snapshot["task_results"]["task-a"]
    assert verified_result["verification_provenance"] == "independent_verifier"
    assert verified_result["verification_ref"] == "verification-1"
    assert verified_result["verification_attested_by"] == "operator-1"
    assert verified_result["verification_verifier_id"] == "independent-reviewer"
    assert verified_result["summary"] == "Research completed"

    current = _advance(machine, current, _command("mission.completed"))
    assert current.status == "completed"
    assert current.phase == "completed"


def test_engine_question_requires_correlated_answer_and_bounded_rounds():
    machine = MissionStateMachine(max_reasoning_rounds=2)
    current = _snapshot()

    question = _command(
        "engine.question.asked",
        actor_type="engine", actor_id="content_intelligence",
        recipient_type="engine", recipient_id="meta_engine",
        message_id="question-1", round_number=1,
        payload={"question": "Challenge the source quality.", "recipient_capability": "review.analyze"},
    )
    current = _advance(machine, current, question)
    assert "question-1" in current.state_snapshot["pending_questions"]

    bad_answer = _command(
        "engine.answer.received",
        actor_type="engine", actor_id="wrong_engine",
        recipient_type="engine", recipient_id="content_intelligence",
        message_id="answer-1", round_number=1,
        payload={"in_reply_to": "question-1", "answer": "Response"},
    )
    with pytest.raises(MissionTransitionRejected, match="answer_sender_or_recipient_mismatch"):
        machine.prepare(current, bad_answer)

    answer = _command(
        "engine.answer.received",
        actor_type="engine", actor_id="meta_engine",
        recipient_type="engine", recipient_id="content_intelligence",
        message_id="answer-1", round_number=1,
        payload={"in_reply_to": "question-1", "answer": "Evidence comparison"},
    )
    current = _advance(machine, current, answer)
    assert not current.state_snapshot["pending_questions"]

    current = _advance(machine, current, _command(
        "engine.question.asked",
        actor_type="engine", actor_id="meta_engine",
        recipient_type="engine", recipient_id="content_intelligence",
        message_id="question-2", round_number=2,
        payload={"question": "One final bounded check.", "recipient_capability": "research.analyze"},
    ))
    with pytest.raises(MissionTransitionRejected, match="reasoning_round_limit_exceeded"):
        machine.prepare(current, _command(
            "engine.question.asked",
            actor_type="engine", actor_id="meta_engine",
            recipient_type="engine", recipient_id="content_intelligence",
            message_id="question-3", round_number=3,
            payload={"question": "Unbounded extra round"},
        ))


def test_engine_question_reconciliation_is_operator_only_and_clears_pending():
    machine = MissionStateMachine()
    current = _snapshot()
    current = _advance(machine, current, _command(
        "engine.question.asked",
        actor_type="engine", actor_id="content_intelligence",
        recipient_type="engine", recipient_id="meta_engine",
        message_id="question-1", round_number=1,
        payload={"question": "Challenge the source quality.", "recipient_capability": "review.analyze"},
    ))

    with pytest.raises(MissionTransitionRejected, match="question_reconciliation_requires_operator"):
        machine.prepare(current, _command(
            "engine.question.reconciled",
            actor_type="engine", actor_id="meta_engine",
            payload={
                "question_message_id": "question-1",
                "resolution": "answered",
                "answer": "Engine cannot reconcile its own uncertainty.",
                "reason": "Invalid actor.",
            },
        ))

    with pytest.raises(MissionTransitionRejected, match="question_reconciliation_answer_required"):
        machine.prepare(current, _command(
            "engine.question.reconciled",
            actor_type="operator", actor_id="operator-1",
            payload={
                "question_message_id": "question-1",
                "resolution": "answered",
                "reason": "Answered without an answer.",
            },
        ))

    current = _advance(machine, current, _command(
        "engine.question.reconciled",
        actor_type="operator", actor_id="operator-1",
        payload={
            "question_message_id": "question-1",
            "resolution": "answered",
            "answer": "The operator verified the source externally.",
            "reason": "External verification completed.",
        },
    ))
    assert "question-1" not in current.state_snapshot["pending_questions"]
    reconciled = current.state_snapshot["reconciled_questions"][-1]
    assert reconciled["resolution"] == "answered"
    assert reconciled["operator_id"] == "operator-1"
    assert reconciled["answer"] == "The operator verified the source externally."


@pytest.mark.parametrize("invalid_cost", [float("nan"), float("inf"), float("-inf")])
def test_mission_cost_budget_rejects_non_finite_values(invalid_cost):
    machine = MissionStateMachine()

    with pytest.raises(ValueError, match="max_cost_usd_must_be_finite_non_negative_number"):
        MissionStateMachine.initial_state(["task-a"], max_cost_usd=invalid_cost)

    current = _snapshot()
    with pytest.raises(MissionTransitionRejected, match="provider_cost_estimate_must_be_finite_non_negative"):
        machine.ensure_budget_available(current, estimated_cost_usd=invalid_cost)

    with pytest.raises(MissionTransitionRejected, match="provider_cost_invalid"):
        machine.prepare(current, _command(
            "engine.call.completed",
            actor_type="system",
            actor_id="llm_gateway",
            payload={
                "usage_tokens": 1,
                "provider_calls": 1,
                "cost_usd": invalid_cost,
            },
        ))


def test_corrupt_non_finite_persisted_mission_cost_budget_fails_closed():
    machine = MissionStateMachine()
    state = MissionStateMachine.initial_state(["task-a"])
    state["budget"]["max_cost_usd"] = float("nan")
    current = _snapshot(state=state)

    with pytest.raises(MissionTransitionRejected, match="mission_cost_budget_invalid"):
        machine.ensure_budget_available(current, estimated_cost_usd=0.01)


def test_mission_budget_preflight_and_usage_pause_are_enforced():
    machine = MissionStateMachine()
    current = _snapshot()

    machine.ensure_budget_available(current, estimated_tokens=900, estimated_provider_calls=1)
    with pytest.raises(MissionTransitionRejected, match="mission_token_budget_would_be_exceeded"):
        machine.ensure_budget_available(current, estimated_tokens=1001)

    current = _advance(machine, current, _command(
        "engine.call.completed",
        actor_type="system", actor_id="llm_gateway",
        payload={"usage_tokens": 1000, "provider_calls": 1},
    ))
    assert current.status == "awaiting_review"
    assert current.state_snapshot["budget"]["exhausted"] is True

    with pytest.raises(MissionTransitionRejected, match="mission_budget_exhausted"):
        machine.ensure_budget_available(current)


def test_engine_call_records_token_breakdown_in_budget():
    machine = MissionStateMachine()
    current = _snapshot()

    current = _advance(machine, current, _command(
        "engine.call.completed",
        actor_type="system", actor_id="llm_gateway",
        payload={
            "usage_tokens": 100,
            "provider_calls": 1,
            "cost_usd": 0.01,
            "input_tokens": 80,
            "output_tokens": 20,
            "cached_tokens": 30,
            "reasoning_tokens": 5,
        },
    ))

    budget = current.state_snapshot["budget"]
    assert budget["tokens_used"] == 100
    assert budget["input_tokens"] == 80
    assert budget["output_tokens"] == 20
    assert budget["cached_tokens"] == 30
    assert budget["reasoning_tokens"] == 5


def test_engine_call_rejects_invalid_token_breakdown():
    machine = MissionStateMachine()
    current = _snapshot()

    with pytest.raises(MissionTransitionRejected, match="provider_token_breakdown_mismatch"):
        machine.prepare(current, _command(
            "engine.call.completed",
            actor_type="system", actor_id="llm_gateway",
            payload={
                "usage_tokens": 100,
                "provider_calls": 1,
                "input_tokens": 80,
                "output_tokens": 10,
            },
        ))

    with pytest.raises(MissionTransitionRejected, match="provider_cached_tokens_exceed_input"):
        machine.prepare(current, _command(
            "engine.call.completed",
            actor_type="system", actor_id="llm_gateway",
            payload={
                "usage_tokens": 100,
                "provider_calls": 1,
                "input_tokens": 80,
                "output_tokens": 20,
                "cached_tokens": 81,
            },
        ))


def test_agent_contribution_records_token_breakdown():
    machine = MissionStateMachine()
    current = _snapshot()
    current = _advance(machine, current, _command(
        "task.assigned", task_id="task-a",
        payload={"engine_id": "content_intelligence", "capability": "research.analyze"},
    ))
    current = _advance(machine, current, _command(
        "task.approved", actor_type="operator", actor_id="operator-1", task_id="task-a"
    ))
    current = _advance(machine, current, _command(
        "task.started", actor_type="operator", actor_id="operator-1", task_id="task-a",
        payload={
            "attempt_id": "attempt-1",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
        },
    ))
    current = _advance(machine, current, _command(
        "agent.spawned", task_id="task-a",
        payload={
            "agent_id": "agent-1",
            "task_id": "task-a",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "Researcher",
            "estimated_tokens": 500,
        },
    ))
    current = _advance(machine, current, _command(
        "agent.status.changed", task_id="task-a",
        payload={"agent_id": "agent-1", "status": "running"},
    ))
    current = _advance(machine, current, _command(
        "agent.contribution.recorded",
        actor_type="engine", actor_id="content_intelligence", task_id="task-a",
        payload={
            "agent_id": "agent-1",
            "capability": "research.analyze",
            "contribution_status": "completed",
            "summary": "Completed research.",
            "authority": "none",
            "side_effect_class": "advisory_only",
            "usage_tokens": 100,
            "provider_calls": 1,
            "cost_usd": 0.01,
            "input_tokens": 80,
            "output_tokens": 20,
            "cached_tokens": 30,
            "reasoning_tokens": 5,
        },
    ))

    contribution = current.state_snapshot["agents"]["agent-1"]["contribution"]
    budget = current.state_snapshot["budget"]
    assert contribution["usage_tokens"] == 100
    assert contribution["input_tokens"] == 80
    assert contribution["output_tokens"] == 20
    assert contribution["cached_tokens"] == 30
    assert contribution["reasoning_tokens"] == 5
    assert budget["tokens_used"] == 100
    assert budget["input_tokens"] == 80
    assert budget["output_tokens"] == 20
    assert budget["cached_tokens"] == 30
    assert budget["reasoning_tokens"] == 5


def test_engine_cannot_resolve_disagreement_or_escalate_execution_authority():
    machine = MissionStateMachine()
    current = _snapshot()
    current = _advance(machine, current, _command(
        "engine.disagreement.detected",
        actor_type="engine", actor_id="risk_engine",
        payload={"disagreement_id": "d-1", "summary": "Conflicting source interpretation"},
    ))
    with pytest.raises(MissionTransitionRejected, match="disagreement_resolution_requires_director_or_operator"):
        machine.prepare(current, _command(
            "engine.disagreement.resolved",
            actor_type="engine", actor_id="risk_engine",
            payload={"disagreement_id": "d-1", "resolution": "I choose my own view"},
        ))
    assert current.state_snapshot["unresolved_disagreements"] == ["d-1"]


def test_task_start_requires_attempt_identity_matching_engine_assignment():
    machine = MissionStateMachine()
    current = _snapshot()
    current = _advance(machine, current, _command(
        "task.assigned", task_id="task-a",
        payload={"engine_id": "content_intelligence", "capability": "research.analyze"},
    ))
    current = _advance(machine, current, _command(
        "task.approved", actor_type="operator", actor_id="operator-1", task_id="task-a"
    ))

    with pytest.raises(MissionTransitionRejected, match="task_start_attempt_identity_mismatch"):
        machine.prepare(current, _command(
            "task.started", actor_type="operator", actor_id="operator-1", task_id="task-a",
            payload={"attempt_id": "attempt-x", "engine_id": "different_engine", "capability": "research.analyze"},
        ))

    with pytest.raises(MissionTransitionRejected, match="task_start_attempt_identity_mismatch"):
        machine.prepare(current, _command(
            "task.started", actor_type="operator", actor_id="operator-1", task_id="task-a",
            payload={"attempt_id": " ", "engine_id": "content_intelligence", "capability": "research.analyze"},
        ))


@pytest.mark.asyncio
async def test_replayed_task_start_claim_is_rejected_before_adapter_dispatch():
    machine = MissionStateMachine()
    current = _snapshot()
    current = _advance(machine, current, _command(
        "task.assigned", task_id="task-a",
        payload={"engine_id": "content_intelligence", "capability": "research.analyze"},
    ))
    current = _advance(machine, current, _command(
        "task.approved", actor_type="operator", actor_id="operator-1", task_id="task-a"
    ))

    class ReplayedStartStore:
        async def append_event(self, event):
            return {"replayed": True, "event_id": "existing-start-event"}

        async def get_mission(self, **kwargs):
            raise AssertionError("replayed task-start must not reload and dispatch")

    with pytest.raises(MissionRuntimeConflict, match="task_start_claim_already_committed"):
        await machine.commit(ReplayedStartStore(), current, _command(
            "task.started", actor_type="operator", actor_id="operator-1", task_id="task-a",
            payload={"attempt_id": "attempt-state-test", "engine_id": "content_intelligence", "capability": "research.analyze"},
        ))


def test_failed_or_blocked_task_cannot_be_reassigned_without_recovery_proof():
    machine = MissionStateMachine()
    for prior_status in ("failed", "blocked"):
        current = _snapshot()
        copy_state = dict(current.state_snapshot)
        copy_state["task_status"] = {"task-a": prior_status}
        copy_state["task_assignments"] = {
            "task-a": {"engine_id": "content_intelligence", "capability": "research.analyze", "attempt": 1}
        }
        current = MissionRuntimeSnapshot(
            mission_id=current.mission_id,
            scope_type=current.scope_type,
            workspace_id=current.workspace_id,
            version=current.version,
            status=current.status,
            phase=current.phase,
            task_ids=current.task_ids,
            state_snapshot=copy_state,
        )
        with pytest.raises(
            MissionTransitionRejected,
            match="task_reassignment_requires_authoritative_recovery",
        ):
            machine.prepare(current, _command(
                "task.reassigned",
                actor_type="director",
                task_id="task-a",
                payload={"engine_id": "meta_engine", "capability": "review.analyze"},
            ))


def test_reconciliation_observation_is_system_only_evidence_bound_and_non_authorizing():
    machine = MissionStateMachine()
    current = _snapshot()
    state = dict(current.state_snapshot)
    state["task_status"] = {"task-a": "blocked"}
    state["task_assignments"] = {
        "task-a": {"engine_id": "content_intelligence", "capability": "research.analyze"}
    }
    current = MissionRuntimeSnapshot(
        mission_id=current.mission_id, scope_type=current.scope_type,
        workspace_id=current.workspace_id, version=current.version,
        status=current.status, phase=current.phase, task_ids=current.task_ids,
        state_snapshot=state,
    )
    payload = {
        "attempt_id": "attempt-1",
        "engine_id": "content_intelligence",
        "capability": "research.analyze",
        "status": "unknown",
        "authoritative": False,
        "evidence_ref": "engine-diagnostic:pending",
    }
    with pytest.raises(MissionTransitionRejected, match="task_reconciliation_requires_trusted_reconciler"):
        machine.prepare(current, _command(
            "task.reconciliation.observed", actor_type="system", actor_id="untrusted_reconciler",
            task_id="task-a", payload=payload,
        ))
    with pytest.raises(MissionTransitionRejected, match="authoritative_reconciliation_evidence_required"):
        machine.prepare(current, _command(
            "task.reconciliation.observed", actor_type="system", actor_id="director_recovery_reconciler",
            task_id="task-a", payload={**payload, "status": "failed_no_side_effects"},
        ))

    transition = machine.prepare(current, _command(
        "task.reconciliation.observed", actor_type="system", actor_id="director_recovery_reconciler",
        task_id="task-a", payload=payload,
    ))
    assert transition.next_snapshot.state_snapshot["task_status"]["task-a"] == "blocked"
    assert transition.next_snapshot.state_snapshot["task_reconciliations"]["task-a"]["status"] == "unknown"
    assert transition.next_snapshot.state_snapshot["task_reconciliations"]["task-a"]["authoritative"] is False
    assert transition.next_snapshot.state_snapshot["task_reconciliations"]["task-a"]["evidence_ref"] == "engine-diagnostic:pending"


def test_recovery_review_is_operator_only_and_cannot_authorize_reconsideration():
    machine = MissionStateMachine()
    current = _snapshot()
    state = dict(current.state_snapshot)
    state["task_status"] = {"task-a": "executing"}
    current = MissionRuntimeSnapshot(
        mission_id=current.mission_id, scope_type=current.scope_type,
        workspace_id=current.workspace_id, version=current.version,
        status=current.status, phase=current.phase, task_ids=current.task_ids,
        state_snapshot=state,
    )
    with pytest.raises(MissionTransitionRejected, match="task_recovery_review_requires_operator"):
        machine.prepare(current, _command(
            "task.recovery.reviewed", actor_type="director", task_id="task-a",
            payload={"decision": "hold", "reason": "Uncertain", "assessment_classification": "outcome_unknown"},
        ))
    with pytest.raises(MissionTransitionRejected, match="task_recovery_decision_not_permitted"):
        machine.prepare(current, _command(
            "task.recovery.reviewed", actor_type="operator", actor_id="operator-1", task_id="task-a",
            payload={"decision": "reconsider", "reason": "Retry", "assessment_classification": "outcome_unknown"},
        ))
    transition = machine.prepare(current, _command(
        "task.recovery.reviewed", actor_type="operator", actor_id="operator-1", task_id="task-a",
        payload={"decision": "hold", "reason": "Uncertain", "assessment_classification": "outcome_unknown"},
    ))
    assert transition.next_snapshot.state_snapshot["task_status"]["task-a"] == "executing"
    assert transition.event.payload["decision"] == "hold"

def test_director_can_spawn_bounded_agents_only_for_existing_mission_tasks():
    machine = MissionStateMachine()
    current = _snapshot()
    spawned = _advance(machine, current, _command(
        "agent.spawned", actor_type="director", actor_id="director-1",
        task_id="task-a",
        payload={
            "agent_id": "agent-research-1",
            "task_id": "task-a",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "Independent researcher",
            "estimated_tokens": 500,
        },
    ))
    agent = spawned.state_snapshot["agents"]["agent-research-1"]
    assert agent["status"] == "spawned"
    assert agent["task_id"] == "task-a"
    assert spawned.phase == "delegation"

    with pytest.raises(MissionTransitionRejected, match="agent_spawn_requires_director"):
        machine.prepare(current, _command(
            "agent.spawned", actor_type="engine", actor_id="content_intelligence",
            task_id="task-a",
            payload={
                "agent_id": "agent-self-spawn",
                "task_id": "task-a",
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "role": "self spawned",
            },
        ))

    with pytest.raises(MissionTransitionRejected, match="agent_task_not_in_mission"):
        machine.prepare(current, _command(
            "agent.spawned", task_id="not-a-mission-task",
            payload={
                "agent_id": "agent-out-of-scope",
                "task_id": "not-a-mission-task",
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "role": "out of scope",
            },
        ))


def test_agent_lifecycle_is_director_controlled_and_terminal():
    machine = MissionStateMachine()
    current = _advance(machine, _snapshot(), _command(
        "agent.spawned", task_id="task-a",
        payload={
            "agent_id": "agent-1", "task_id": "task-a",
            "engine_id": "content_intelligence",
            "capability": "research.analyze", "role": "Researcher",
            "estimated_tokens": 100,
        },
    ))
    with pytest.raises(MissionTransitionRejected, match="agent_status_change_requires_director_or_system"):
        machine.prepare(current, _command(
            "agent.status.changed", actor_type="engine", actor_id="content_intelligence",
            payload={"agent_id": "agent-1", "status": "running"},
        ))
    current = _advance(machine, current, _command(
        "agent.status.changed", payload={"agent_id": "agent-1", "status": "running"},
    ))
    current = _advance(machine, current, _command(
        "agent.status.changed", payload={"agent_id": "agent-1", "status": "completed"},
    ))
    with pytest.raises(MissionTransitionRejected, match="agent_status_transition_invalid"):
        machine.prepare(current, _command(
            "agent.status.changed", payload={"agent_id": "agent-1", "status": "running"},
        ))


def test_agent_spawning_enforces_active_and_per_task_limits():
    machine = MissionStateMachine()
    current = _snapshot()
    for index in range(3):
        current = _advance(machine, current, _command(
            "agent.spawned", key=f"agent-{index}", task_id="task-a",
            payload={
                "agent_id": f"agent-{index}", "task_id": "task-a",
                "engine_id": "content_intelligence",
                "capability": "research.analyze", "role": "Researcher",
                "estimated_tokens": 100,
            },
        ))
    with pytest.raises(MissionTransitionRejected, match="mission_task_agent_capacity_exceeded"):
        machine.prepare(current, _command(
            "agent.spawned", key="agent-four", task_id="task-a",
            payload={
                "agent_id": "agent-four", "task_id": "task-a",
                "engine_id": "content_intelligence",
                "capability": "research.analyze", "role": "Researcher",
                "estimated_tokens": 100,
            },
        ))


def test_mission_cannot_complete_with_live_agents_and_cancellation_closes_them():
    machine = MissionStateMachine()
    initial = _snapshot()
    initial_state = dict(initial.state_snapshot)
    initial_state["task_status"] = {"task-a": "verified"}
    current = MissionRuntimeSnapshot(
        mission_id=initial.mission_id,
        scope_type=initial.scope_type,
        workspace_id=initial.workspace_id,
        version=initial.version,
        status=initial.status,
        phase=initial.phase,
        task_ids=initial.task_ids,
        state_snapshot=initial_state,
    )
    current = _advance(machine, current, _command(
        "agent.spawned", task_id="task-a",
        payload={
            "agent_id": "agent-live", "task_id": "task-a",
            "engine_id": "content_intelligence",
            "capability": "research.analyze", "role": "Researcher",
            "estimated_tokens": 100,
        },
    ))
    with pytest.raises(MissionTransitionRejected, match="mission_has_active_agents"):
        machine.prepare(current, _command("mission.completed"))

    cancelled = _advance(machine, current, _command(
        "mission.cancelled", actor_type="operator", actor_id="operator-1",
        payload={"reason": "Operator cancelled the mission."},
    ))
    assert cancelled.status == "cancelled"
    assert cancelled.state_snapshot["agents"]["agent-live"]["status"] == "terminated"
    assert "Mission cancelled" in cancelled.state_snapshot["agents"]["agent-live"]["reason"]



def test_worker_wave_reconciliation_event_is_operator_only_and_retry_forbidden():
    machine = MissionStateMachine()
    current = _snapshot()
    payload = {
        "wave_id": "wave-a",
        "status": "failed",
        "recovery": "not_dispatched_closed",
        "reason": "Lease expired before an agent was claimed.",
        "automatic_retry_permitted": False,
        "counts": {
            "total": 1, "completed": 0, "failed": 0, "reserved": 1,
            "dispatching": 0, "running": 0, "outcome_unknown": 0,
        },
    }

    with pytest.raises(MissionTransitionRejected, match="worker_wave_reconciliation_requires_operator"):
        machine.prepare(current, _command(
            "worker_wave.reconciliation.requested",
            actor_type="director",
            actor_id="director-1",
            payload=payload,
        ))

    with pytest.raises(MissionTransitionRejected, match="worker_wave_reconciliation_must_forbid_retry"):
        machine.prepare(current, _command(
            "worker_wave.reconciliation.requested",
            actor_type="operator",
            actor_id="operator-1",
            payload={**payload, "automatic_retry_permitted": True},
        ))

    with pytest.raises(MissionTransitionRejected, match="worker_wave_reconciliation_count_mismatch"):
        machine.prepare(current, _command(
            "worker_wave.reconciliation.requested",
            actor_type="operator",
            actor_id="operator-1",
            payload={**payload, "counts": {**payload["counts"], "reserved": 0}},
        ))

    transition = machine.prepare(current, _command(
        "worker_wave.reconciliation.requested",
        actor_type="operator",
        actor_id="operator-1",
        payload=payload,
    ))
    assert transition.next_snapshot.phase == "recovery"
    assert transition.next_snapshot.status == current.status
    assert transition.next_snapshot.state_snapshot == current.state_snapshot
    assert transition.event.actor_type == "operator"
    assert transition.event.payload["automatic_retry_permitted"] is False


def test_mission_cost_budget_blocks_provider_dispatch():
    machine = MissionStateMachine()
    state = MissionStateMachine.initial_state(["task-a"], max_cost_usd=0.10)
    state["budget"]["cost_usd"] = 0.09
    current = _snapshot(state=state)

    with pytest.raises(MissionTransitionRejected, match="mission_cost_budget_would_be_exceeded"):
        machine.ensure_budget_available(
            current,
            estimated_tokens=0,
            estimated_provider_calls=1,
            estimated_cost_usd=0.02,
        )


def test_engine_call_usage_records_cost_and_exhausts_budget():
    machine = MissionStateMachine()
    state = MissionStateMachine.initial_state(["task-a"], max_cost_usd=0.10)
    current = _snapshot(state=state)

    updated = _advance(machine, current, _command(
        "engine.call.completed",
        actor_type="system",
        actor_id="system-usage",
        payload={"usage_tokens": 100, "provider_calls": 1, "cost_usd": 0.10},
    ))

    budget = updated.state_snapshot["budget"]
    assert budget["cost_usd"] == pytest.approx(0.10)
    assert budget["exhausted"] is True
    assert budget["exhaustion_reason"] == "mission_cost_ceiling_reached"
    assert updated.status == "awaiting_review"
    assert updated.phase == "review"


def test_mission_cost_budget_rejects_negative_initial_limit():
    with pytest.raises(ValueError, match="max_cost_usd_must_be_.*non_negative_number"):
        MissionStateMachine.initial_state(["task-a"], max_cost_usd=-0.01)


def test_pending_handoff_blocks_mission_completion():
    machine = MissionStateMachine()
    state = MissionStateMachine.initial_state(["task-a"])
    state["task_status"]["task-a"] = "verified"
    state["task_assignments"]["task-a"] = {
        "engine_id": "content_intelligence",
        "capability": "research.analyze",
        "attempt": 1,
    }
    state["pending_handoffs"]["task-a"] = "meta_engine"
    current = _snapshot(status="running", state=state)

    with pytest.raises(MissionTransitionRejected, match="mission_has_unresolved_collaboration"):
        machine.prepare(current, _command("mission.completed"))

    state["pending_handoffs"].clear()
    completed = machine.prepare(
        _snapshot(status="running", state=state), _command("mission.completed")
    )
    assert completed.next_snapshot.status == "completed"


def test_outcome_unknown_agent_blocks_mission_completion_and_cancellation_closes_it():
    machine = MissionStateMachine()
    initial = _snapshot()
    initial_state = dict(initial.state_snapshot)
    initial_state["task_status"] = {"task-a": "verified"}
    current = MissionRuntimeSnapshot(
        mission_id=initial.mission_id,
        scope_type=initial.scope_type,
        workspace_id=initial.workspace_id,
        version=initial.version,
        status=initial.status,
        phase=initial.phase,
        task_ids=initial.task_ids,
        state_snapshot=initial_state,
    )
    current = _advance(machine, current, _command(
        "agent.spawned", task_id="task-a",
        payload={
            "agent_id": "agent-uncertain", "task_id": "task-a",
            "engine_id": "content_intelligence",
            "capability": "research.analyze", "role": "Researcher",
            "estimated_tokens": 100,
        },
    ))
    current = _advance(machine, current, _command(
        "agent.status.changed", task_id="task-a",
        payload={"agent_id": "agent-uncertain", "status": "outcome_unknown",
                 "reason": "adapter outcome not confirmed"},
    ))
    with pytest.raises(MissionTransitionRejected, match="mission_has_active_agents"):
        machine.prepare(current, _command("mission.completed"))
    cancelled = _advance(machine, current, _command(
        "mission.cancelled", actor_type="operator", actor_id="operator-1",
        payload={"reason": "Operator cancelled uncertain work"},
    ))
    assert cancelled.status == "cancelled"
    assert cancelled.state_snapshot["agents"]["agent-uncertain"]["status"] == "terminated"
