"""WP-11 OODA learning tests."""
from __future__ import annotations

import pytest

from services.director.ooda_learning import OODACycle, OODALearner, OODALearningError


def cycle(**overrides):
    values = {
        "cycle_id": "cycle-1",
        "workspace_id": "ws-a",
        "mission_id": "mission-a",
        "task_id": "task-a",
        "capability": "orders.fulfil",
        "observation": "order received",
        "orientation": "stock available",
        "decision": "fulfil order",
        "action": "internal write",
        "outcome": "success",
        "verified": True,
        "independent": True,
        "evidence_refs": ("evidence:1",),
    }
    values.update(overrides)
    return OODACycle(**values)


def test_verified_outcome_creates_durable_signal():
    learner = OODALearner()
    signal = learner.ingest(cycle())

    assert signal is not None
    assert signal.value == 1.0
    assert learner.signals_for("ws-a") == (signal,)
    assert signal.to_dict()["execution_authority_granted"] is False


def test_unverified_outcome_creates_no_signal():
    learner = OODALearner()
    signal = learner.ingest(cycle(verified=False))

    assert signal is None
    assert learner.signals_for("ws-a") == ()
    assert learner.quarantine[0]["reason"] == "unverified_or_non_independent"


def test_non_independent_outcome_creates_no_signal():
    learner = OODALearner()
    signal = learner.ingest(cycle(independent=False))

    assert signal is None


def test_replay_does_not_double_count():
    learner = OODALearner()
    first = learner.ingest(cycle())
    second = learner.ingest(cycle())

    assert first == second
    assert len(learner.signals_for("ws-a")) == 1


def test_proposal_requires_review_before_activation():
    learner = OODALearner()
    signal = learner.ingest(cycle())
    proposal = learner.propose(
        signal_id=signal.signal_id,
        change="increase planning weight",
        rollback_to="policy:v1",
    )

    with pytest.raises(OODALearningError, match="proposal_not_approved"):
        learner.activate(proposal_id=proposal.proposal_id, activated_by="operator")

    approved = learner.review(
        proposal_id=proposal.proposal_id,
        reviewer="operator",
        approve=True,
        reason="evidence is sufficient",
    )
    active = learner.activate(
        proposal_id=proposal.proposal_id, activated_by="operator"
    )

    assert approved.status == "APPROVED"
    assert active.status == "ACTIVE"
    assert active.rollback_to == "policy:v1"


def test_rejected_proposal_cannot_activate():
    learner = OODALearner()
    signal = learner.ingest(cycle())
    proposal = learner.propose(signal_id=signal.signal_id, change="change")
    learner.review(
        proposal_id=proposal.proposal_id,
        reviewer="operator",
        approve=False,
        reason="insufficient evidence",
    )

    with pytest.raises(OODALearningError, match="proposal_not_approved"):
        learner.activate(proposal_id=proposal.proposal_id, activated_by="operator")


def test_active_proposal_can_be_rolled_back():
    learner = OODALearner()
    signal = learner.ingest(cycle())
    proposal = learner.propose(signal_id=signal.signal_id, change="change")
    learner.review(
        proposal_id=proposal.proposal_id,
        reviewer="operator",
        approve=True,
        reason="ok",
    )
    learner.activate(proposal_id=proposal.proposal_id, activated_by="operator")
    rolled_back = learner.rollback(
        proposal_id=proposal.proposal_id,
        rolled_back_by="operator",
        reason="outcome regressed",
    )

    assert rolled_back.status == "ROLLED_BACK"
    assert rolled_back.to_dict()["execution_authority_granted"] is False
