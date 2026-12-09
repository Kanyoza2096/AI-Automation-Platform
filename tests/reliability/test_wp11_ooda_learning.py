"""WP11 — verified-outcome OODA learning proof.

Local deterministic tests. No provider, worker, database or production data is
used.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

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



def _business_provenance(decision_id: str, workspace_id: str = "ws-wp11") -> dict:
    return {
        **_provenance(decision_id),
        "workspace_id": workspace_id,
        "verified_by": "server_business_outcome_verifier",
        "verifier": "business_outcome_verification_service",
        "objective_id": "objective-test",
        "metric": "qualified_engagement",
        "measurement_id": f"measurement:{decision_id}",
        "provider": "test-authoritative-provider",
        "measured_at": "2026-12-09T00:00:00+00:00",
    }


async def _record_business_outcome(decision, *, outcome: str, score: float):
    from core.business_outcome_capability import _issue_business_outcome_verification
    workspace_id = decision.workspace_id
    evidence_ref = f"analytics:{decision.decision_id}"
    capability = _issue_business_outcome_verification(
        workspace_id=workspace_id,
        decision_id=decision.decision_id,
        objective_id="objective-test",
        metric="qualified_engagement",
        measured_value=score,
        target_value=1.0,
        measurement_id=f"measurement:{decision.decision_id}",
        provider="test-authoritative-provider",
        measured_at="2026-12-09T00:00:00+00:00",
        outcome=outcome,
        score=score,
        evidence_ref=evidence_ref,
    )
    return await record_action_outcome(
        outcome=outcome,
        decision_id=decision.decision_id,
        workspace_id=workspace_id,
        score=score,
        source="trusted_business_outcome_verifier",
        verified=True,
        outcome_kind="business_outcome",
        evidence_refs=[evidence_ref],
        business_verification=capability,
    )

async def _deliver_business_outcome(loop, decision, *, outcome: str, score: float):
    from core.business_outcome_capability import _issue_business_outcome_verification
    workspace_id = decision.workspace_id
    capability = _issue_business_outcome_verification(
        workspace_id=workspace_id,
        decision_id=decision.decision_id,
        objective_id="objective-test",
        metric="qualified_engagement",
        measured_value=score,
        target_value=1.0,
        measurement_id=f"measurement:{decision.decision_id}",
        provider="test-authoritative-provider",
        measured_at="2026-12-09T00:00:00+00:00",
        outcome=outcome,
        score=score,
        evidence_ref=f"analytics:{decision.decision_id}",
    )
    await loop._handle_outcome_recorded({
        "workspace_id": workspace_id,
        "decision_id": decision.decision_id,
        "correlation_id": decision.correlation_id,
        "outcome": outcome,
        "score": score,
        "outcome_kind": "business_outcome",
        "verified_outcome": True,
        "business_outcome_verified": True,
        "evidence_refs": [f"analytics:{decision.decision_id}"],
        "provenance": capability.provenance(),
    })


@pytest.mark.asyncio
async def test_verified_business_outcome_with_provenance_updates_decision_and_ooda():
    gate, decision = _decision()
    workspace_id = decision.workspace_id
    loop = AutonomousLoop(workspace_id=workspace_id)
    seed_ooda_decision(
        loop, decision.decision_id, action="wp11_learning_action",
        workspace_id=workspace_id,
    )

    feedback = await _record_business_outcome(decision, outcome="success", score=1.0)

    assert feedback["ok"] is True
    assert feedback["outcome_kind"] == "business_outcome"
    assert feedback["business_outcome_verified"] is True
    assert feedback["learning_eligible"] is True
    persisted = gate.get(decision.decision_id)
    assert persisted.outcome == "success"
    assert persisted.outcome_score == 1.0
    assert persisted.metadata["outcome_kind"] == "business_outcome"
    assert persisted.metadata["business_outcome_verified"] is True
    assert persisted.metadata["provenance"]["verified_by"] == "server_business_outcome_verifier"

    await _deliver_business_outcome(loop, decision, outcome="success", score=1.0)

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
async def test_measured_business_failure_and_partial_outcomes_are_learned_truthfully():
    _, failure_decision = _decision()
    failure_loop = AutonomousLoop(workspace_id=failure_decision.workspace_id)
    seed_ooda_decision(
        failure_loop, failure_decision.decision_id, workspace_id=failure_decision.workspace_id
    )

    failure_feedback = await _record_business_outcome(
        failure_decision, outcome="failure", score=0.0
    )
    assert failure_feedback["learning_eligible"] is True
    await _deliver_business_outcome(
        failure_loop, failure_decision, outcome="failure", score=0.0
    )

    failure_entry = failure_loop.intelligence._decision_history[0]
    assert failure_entry["outcome"] == "failure"
    assert failure_entry["success"] is False
    assert failure_entry["outcome_score"] == 0.0

    _, partial_decision = _decision()
    partial_loop = AutonomousLoop(workspace_id=partial_decision.workspace_id)
    seed_ooda_decision(
        partial_loop, partial_decision.decision_id, workspace_id=partial_decision.workspace_id
    )

    partial_feedback = await _record_business_outcome(
        partial_decision, outcome="partial", score=0.5
    )
    assert partial_feedback["learning_eligible"] is True
    await _deliver_business_outcome(
        partial_loop, partial_decision, outcome="partial", score=0.5
    )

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
    workspace_id = decision.workspace_id
    loop = AutonomousLoop(workspace_id=workspace_id)
    seed_ooda_decision(
        loop, decision.decision_id, workspace_id=workspace_id
    )

    feedback = await record_action_outcome(
        outcome="success",
        decision_id=decision.decision_id,
        workspace_id=workspace_id,
        score=1.0,
        source="human_api",
        verified=False,
    )
    assert feedback["recorded"] is False
    assert feedback["verified"] is False
    assert feedback["learning_eligible"] is False
    assert feedback["reason"] == "unverified_outcome_observation_only"
    assert gate.get(decision.decision_id).outcome is None

    # A caller-authored event cannot qualify for learning without the typed
    # business-outcome classification, evidence and server verifier.
    await loop._handle_outcome_recorded({
        "workspace_id": workspace_id,
        "outcome": "success",
        "score": 1.0,
        "decision_id": decision.decision_id,
        "verified_outcome": True,
    })
    assert loop._metrics.verified_outcomes_learned == 0
    assert "outcome" not in loop.intelligence._decision_history[0]

    # Independent business evidence with the server verifier is the positive path.
    accepted = await _record_business_outcome(
        decision, outcome="success", score=1.0
    )
    assert accepted["recorded"] is True
    assert accepted["learning_eligible"] is True
    assert gate.get(decision.decision_id).outcome == "success"
    await _deliver_business_outcome(loop, decision, outcome="success", score=1.0)
    assert loop._metrics.verified_outcomes_learned == 1
