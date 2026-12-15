"""WP-11 OODA learning tests."""
from __future__ import annotations

from dataclasses import replace

import pytest

from services.director.evidence_verification import (
    EvidenceRegistry,
    build_verification_record,
    evidence_hashes_for_refs,
)
from tests.verification_support import (
    issue_with_authority_key,
    register_evidence,
    trusted_authority,
)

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


def _trusted_cycle(**overrides):
    candidate = cycle(**overrides)
    authority, _, _ = trusted_authority("independent-reviewer")
    registry = EvidenceRegistry(verification_authority=authority)
    refs = tuple(candidate.evidence_refs)
    register_evidence(
        registry,
        refs,
        workspace_id=candidate.workspace_id,
        mission_id=candidate.mission_id,
        task_id=candidate.task_id,
    )
    record = build_verification_record(
        verification_id=f"verification:{candidate.workspace_id}:{candidate.cycle_id}",
        workspace_id=candidate.workspace_id,
        mission_id=candidate.mission_id,
        task_id=candidate.task_id,
        verifier_id="independent-reviewer",
        producer_id="orders-engine",
        method="independent_review",
        independent=True,
        evidence_refs=refs,
        checked_evidence_hashes=evidence_hashes_for_refs(refs),
        result="PASS",
        reason="independent review passed",
    )
    signed = issue_with_authority_key(authority, record)
    registry.add_verification(signed)
    verified_cycle = replace(candidate, verification=signed)
    learner = OODALearner(
        verification_authority=authority,
        evidence_registry=registry,
    )
    return learner, verified_cycle


def test_verified_outcome_creates_durable_signal():
    learner, verified_cycle = _trusted_cycle()
    signal = learner.ingest(verified_cycle)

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
    learner, verified_cycle = _trusted_cycle()
    first = learner.ingest(verified_cycle)
    second = learner.ingest(verified_cycle)

    assert first == second
    assert len(learner.signals_for("ws-a")) == 1


def test_proposal_requires_review_before_activation():
    learner, verified_cycle = _trusted_cycle()
    signal = learner.ingest(verified_cycle)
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
    learner, verified_cycle = _trusted_cycle()
    signal = learner.ingest(verified_cycle)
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
    learner, verified_cycle = _trusted_cycle()
    signal = learner.ingest(verified_cycle)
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
