"""WP11 — verified-outcome OODA learning proof.

Local deterministic tests. No provider, worker, database or production data is
used.
"""
from __future__ import annotations

import uuid

import pytest

from core.autonomous_loop import AutonomousLoop
from core.decision_gate import DecisionSource, decision_gate
from core.outcome_feedback import record_action_outcome
from tests.reliability.wp5_mission_proof_harness import (
    VerifiedOutcome,
    deliver_verified_outcome,
    seed_ooda_decision,
)


def _decision(*, workspace_id: str = "ws-wp11"):
    decision = decision_gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id=workspace_id,
        action_name="wp11_learning_action",
        approved=True,
        correlation_id=f"corr-{uuid.uuid4().hex[:12]}",
        reason="wp11 proof",
    )
    return decision_gate, decision


def _provenance(decision_id: str, *, mission_id: str = "mission-wp11") -> dict:
    return {
        "decision_id": decision_id,
        "mission_id": mission_id,
        "task_id": "task-wp11",
        "intent_id": "act_wp11",
        "execution_id": "exe_wp11",
        "workspace_id": "ws-wp11",
    }


@pytest.mark.asyncio
async def test_verified_outcome_with_provenance_updates_decision_and_ooda():
    gate, decision = _decision()
    loop = AutonomousLoop()
    seed_ooda_decision(loop, decision.decision_id)

    feedback = await record_action_outcome(
        outcome="success",
        decision_id=decision.decision_id,
        workspace_id="ws-wp11",
        score=1.0,
        source="action_kernel_receipt",
        metadata=_provenance(decision.decision_id),
        verified=True,
        evidence_refs=["outbox:act_wp11", "ledger:act_wp11"],
    )

    assert feedback["ok"] is True
    persisted = gate.get(decision.decision_id)
    assert persisted.outcome == "success"
    assert persisted.outcome_score == 1.0
    assert persisted.metadata["mission_id"] == "mission-wp11"
    assert persisted.metadata["task_id"] == "task-wp11"
    assert persisted.metadata["intent_id"] == "act_wp11"
    assert persisted.metadata["execution_id"] == "exe_wp11"
    assert persisted.metadata["workspace_id"] == "ws-wp11"

    learned = await deliver_verified_outcome(
        loop,
        decision_id=decision.decision_id,
        verified=VerifiedOutcome(True, "success", 1.0, "action_kernel_receipt"),
        correlation_id="corr-wp11",
    )

    assert learned is True
    assert loop._metrics.verified_outcomes_learned == 1
    entry = loop.intelligence._decision_history[0]
    assert entry["outcome"] == "success"
    assert entry["success"] is True
    assert entry["outcome_score"] == 1.0


@pytest.mark.asyncio
async def test_unverified_claim_is_not_learned():
    _, decision = _decision()
    loop = AutonomousLoop()
    seed_ooda_decision(loop, decision.decision_id)

    learned = await deliver_verified_outcome(
        loop,
        decision_id=decision.decision_id,
        verified=VerifiedOutcome(False, None, None, "non_authoritative_status:pending"),
        correlation_id="corr-unverified",
    )

    assert learned is False
    assert loop._metrics.verified_outcomes_learned == 0
    entry = loop.intelligence._decision_history[0]
    assert "outcome" not in entry


@pytest.mark.asyncio
async def test_cross_workspace_outcome_is_rejected_before_decision_mutation():
    gate, decision = _decision(workspace_id="ws-owner")

    with pytest.raises(PermissionError, match="Outcome workspace mismatch"):
        await record_action_outcome(
            outcome="success",
            decision_id=decision.decision_id,
            workspace_id="ws-attacker",
            score=1.0,
            source="action_kernel_receipt",
            metadata={"mission_id": "mission-attacker"},
        )

    persisted = gate.get(decision.decision_id)
    assert persisted.outcome is None
    assert persisted.metadata.get("mission_id") is None


@pytest.mark.asyncio
async def test_failure_and_partial_outcomes_are_learned_truthfully():
    _, failure_decision = _decision()
    failure_loop = AutonomousLoop()
    seed_ooda_decision(failure_loop, failure_decision.decision_id)

    failure_learned = await deliver_verified_outcome(
        failure_loop,
        decision_id=failure_decision.decision_id,
        verified=VerifiedOutcome(True, "failure", 0.0, "action_kernel_terminal_failure"),
    )

    assert failure_learned is True
    failure_entry = failure_loop.intelligence._decision_history[0]
    assert failure_entry["outcome"] == "failure"
    assert failure_entry["success"] is False
    assert failure_entry["outcome_score"] == 0.0

    _, partial_decision = _decision()
    partial_loop = AutonomousLoop()
    seed_ooda_decision(partial_loop, partial_decision.decision_id)

    partial_learned = await deliver_verified_outcome(
        partial_loop,
        decision_id=partial_decision.decision_id,
        verified=VerifiedOutcome(True, "partial", 0.5, "runtime_contribution_partial"),
    )

    assert partial_learned is True
    partial_entry = partial_loop.intelligence._decision_history[0]
    assert partial_entry["outcome"] == "partial"
    assert partial_entry["success"] is False
    assert partial_entry["outcome_score"] == 0.5


@pytest.mark.asyncio
async def test_verified_outcome_without_decision_identity_is_withheld():
    loop = AutonomousLoop()

    learned = await deliver_verified_outcome(
        loop,
        decision_id="dec_missing",
        verified=VerifiedOutcome(True, "success", 1.0, "action_kernel_receipt"),
    )

    assert learned is False
    assert loop._metrics.verified_outcomes_learned == 0


@pytest.mark.asyncio
async def test_unverified_api_claim_never_mutates_decision_or_ooda():
    gate, decision = _decision()
    loop = AutonomousLoop()
    seed_ooda_decision(loop, decision.decision_id)

    feedback = await record_action_outcome(
        outcome="success",
        decision_id=decision.decision_id,
        workspace_id="ws-wp11",
        score=1.0,
        source="human_api",
        verified=False,
    )
    assert feedback["recorded"] is False
    assert feedback["verified"] is False
    assert feedback["reason"] == "unverified_outcome_observation_only"
    assert gate.get(decision.decision_id).outcome is None

    # Even a forged event claiming success is withheld without the verifier flag.
    await loop._handle_outcome_recorded({
        "outcome": "success",
        "score": 1.0,
        "decision_id": decision.decision_id,
    })
    assert loop._metrics.verified_outcomes_learned == 0
    assert "outcome" not in loop.intelligence._decision_history[0]

    # Verified evidence path is accepted and linked to the decision.
    accepted = await record_action_outcome(
        outcome="success",
        decision_id=decision.decision_id,
        workspace_id="ws-wp11",
        score=1.0,
        source="action_kernel_receipt",
        verified=True,
        evidence_refs=["outbox:act_wp11"],
        provenance={"mission_id": "mission-wp11", "task_id": "task-wp11"},
    )
    assert accepted["recorded"] is True
    assert gate.get(decision.decision_id).outcome == "success"
