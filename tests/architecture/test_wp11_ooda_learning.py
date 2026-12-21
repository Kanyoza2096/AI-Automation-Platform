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


class MemoryOodaStore:
    """Shared durable-store double used to exercise learner restart hydration."""

    def __init__(self):
        self.signals = {}
        self.proposals = {}

    def record_signal(self, payload):
        existing = self.signals.get(payload["signal_id"])
        if existing is not None:
            stable = {key: value for key, value in payload.items() if key != "recorded_at"}
            prior = {key: value for key, value in existing.items() if key != "recorded_at"}
            if stable != prior:
                raise RuntimeError("signal_replay_conflict")
            return dict(existing)
        self.signals[payload["signal_id"]] = dict(payload)
        return dict(payload)

    def get_signal(self, workspace_id, signal_id):
        value = self.signals.get(signal_id)
        if value is None or value.get("workspace_id") != workspace_id:
            return None
        return dict(value)

    def list_signals(self, workspace_id, *, limit=100):
        return tuple(
            dict(value) for value in self.signals.values()
            if value["workspace_id"] == workspace_id
        )[:limit]

    def record_proposal(self, payload):
        existing = self.proposals.get(payload["proposal_id"])
        if existing is not None:
            for key in ("workspace_id", "signal_id", "change", "rollback_to"):
                if existing.get(key) != payload.get(key):
                    raise RuntimeError("proposal_replay_conflict")
            return dict(existing)
        self.proposals[payload["proposal_id"]] = dict(payload)
        return dict(payload)

    def get_proposal(self, workspace_id, proposal_id):
        value = self.proposals.get(proposal_id)
        if value is None or value.get("workspace_id") != workspace_id:
            return None
        return dict(value)

    def transition_proposal(
        self, *, workspace_id, proposal_id, expected_status, new_status, actor_id, reason
    ):
        current = self.proposals.get(proposal_id)
        if current is None or current["workspace_id"] != workspace_id:
            raise RuntimeError("proposal_not_found")
        if current["status"] != expected_status:
            raise RuntimeError("proposal_status_conflict")
        updated = dict(current, status=new_status)
        if expected_status == "PROPOSED":
            updated.update(reviewed_by=actor_id, review_reason=reason)
        elif new_status == "ACTIVE":
            updated["activated_by"] = actor_id
        elif new_status == "ROLLED_BACK":
            updated.update(review_reason=reason, rolled_back_by=actor_id)
        self.proposals[proposal_id] = updated
        return dict(updated)


def _trusted_cycle(*, store=None, **overrides):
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
        store=store,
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
        workspace_id="ws-a", signal_id=signal.signal_id,
        change="increase planning weight",
        rollback_to="policy:v1",
    )

    with pytest.raises(OODALearningError, match="proposal_not_approved"):
        learner.activate(
            workspace_id="ws-a", proposal_id=proposal.proposal_id, activated_by="operator"
        )

    approved = learner.review(
        workspace_id="ws-a", proposal_id=proposal.proposal_id,
        reviewer="operator",
        approve=True,
        reason="evidence is sufficient",
    )
    active = learner.activate(
        workspace_id="ws-a", proposal_id=proposal.proposal_id, activated_by="operator"
    )

    assert approved.status == "APPROVED"
    assert active.status == "ACTIVE"
    assert active.rollback_to == "policy:v1"


def test_rejected_proposal_cannot_activate():
    learner, verified_cycle = _trusted_cycle()
    signal = learner.ingest(verified_cycle)
    proposal = learner.propose(
        workspace_id="ws-a", signal_id=signal.signal_id, change="change")
    learner.review(
        workspace_id="ws-a", proposal_id=proposal.proposal_id,
        reviewer="operator",
        approve=False,
        reason="insufficient evidence",
    )

    with pytest.raises(OODALearningError, match="proposal_not_approved"):
        learner.activate(
            workspace_id="ws-a", proposal_id=proposal.proposal_id, activated_by="operator"
        )


def test_active_proposal_can_be_rolled_back():
    learner, verified_cycle = _trusted_cycle()
    signal = learner.ingest(verified_cycle)
    proposal = learner.propose(
        workspace_id="ws-a", signal_id=signal.signal_id, change="change")
    learner.review(
        workspace_id="ws-a", proposal_id=proposal.proposal_id,
        reviewer="operator",
        approve=True,
        reason="ok",
    )
    learner.activate(
        workspace_id="ws-a", proposal_id=proposal.proposal_id, activated_by="operator")
    rolled_back = learner.rollback(
        workspace_id="ws-a", proposal_id=proposal.proposal_id,
        rolled_back_by="operator",
        reason="outcome regressed",
    )

    assert rolled_back.status == "ROLLED_BACK"
    assert rolled_back.to_dict()["execution_authority_granted"] is False



def test_durable_signals_and_policy_proposals_survive_learner_restart():
    store = MemoryOodaStore()
    first, verified_cycle = _trusted_cycle(store=store)
    signal = first.ingest(verified_cycle)
    proposal = first.propose(
        workspace_id="ws-a", signal_id=signal.signal_id,
        change="increase planning weight",
        rollback_to="policy:v1",
    )

    restarted = OODALearner(
        verification_authority=first.verification_authority,
        evidence_registry=first.evidence_registry,
        store=store,
    )
    assert restarted.signals_for("ws-a") == (signal,)
    replay_learner = OODALearner(
        verification_authority=first.verification_authority,
        evidence_registry=first.evidence_registry,
        store=store,
    )
    replayed = replay_learner.ingest(verified_cycle)
    assert replayed.signal_id == signal.signal_id
    assert len(store.signals) == 1
    assert restarted.proposal("ws-a", proposal.proposal_id).status == "PROPOSED"

    approved = restarted.review(
        workspace_id="ws-a", proposal_id=proposal.proposal_id,
        reviewer="workspace-owner",
        approve=True,
        reason="verified outcomes justify a bounded proposal",
    )
    after_restart = OODALearner(
        verification_authority=first.verification_authority,
        evidence_registry=first.evidence_registry,
        store=store,
    )
    assert after_restart.proposal("ws-a", proposal.proposal_id).status == "APPROVED"
    replayed_approval = after_restart.review(
        workspace_id="ws-a", proposal_id=proposal.proposal_id,
        reviewer="workspace-owner",
        approve=True,
        reason="verified outcomes justify a bounded proposal",
    )
    assert replayed_approval.status == "APPROVED"
    active = after_restart.activate(
        workspace_id="ws-a", proposal_id=proposal.proposal_id,
        activated_by="workspace-owner",
    )
    assert after_restart.activate(
        workspace_id="ws-a", proposal_id=proposal.proposal_id,
        activated_by="workspace-owner",
    ).status == "ACTIVE"
    final_restart = OODALearner(
        verification_authority=first.verification_authority,
        evidence_registry=first.evidence_registry,
        store=store,
    )
    assert final_restart.proposal("ws-a", proposal.proposal_id).status == "ACTIVE"
    rolled_back = final_restart.rollback(
        workspace_id="ws-a", proposal_id=proposal.proposal_id,
        rolled_back_by="workspace-owner",
        reason="measured outcomes regressed",
    )
    assert rolled_back.status == "ROLLED_BACK"
    assert OODALearner(
        verification_authority=first.verification_authority,
        evidence_registry=first.evidence_registry,
        store=store,
    ).rollback(
        workspace_id="ws-a", proposal_id=proposal.proposal_id,
        rolled_back_by="workspace-owner",
        reason="measured outcomes regressed",
    ).status == "ROLLED_BACK"
    assert approved.status == "APPROVED"
    assert active.status == "ACTIVE"


def test_durable_ooda_does_not_fall_back_to_memory_when_store_fails():
    class UnavailableStore(MemoryOodaStore):
        def record_signal(self, payload):
            raise ConnectionError("database unavailable")

    learner, verified_cycle = _trusted_cycle(store=UnavailableStore())
    with pytest.raises(OODALearningError, match="ooda_signal_persistence_unavailable"):
        learner.ingest(verified_cycle)
    assert learner.signals_for("ws-a") == ()


def test_cross_workspace_propose_and_proposal_are_denied():
    store = MemoryOodaStore()
    learner, verified_cycle = _trusted_cycle(store=store)
    signal = learner.ingest(verified_cycle)  # ws-a

    with pytest.raises(OODALearningError, match="proposal_signal_not_found"):
        learner.propose(workspace_id="ws-b", signal_id=signal.signal_id, change="hijack")

    proposal = learner.propose(workspace_id="ws-a", signal_id=signal.signal_id, change="bounded")
    assert proposal.workspace_id == "ws-a"
    assert learner.proposal("ws-b", proposal.proposal_id) is None
    assert learner.proposal("ws-a", proposal.proposal_id).status == "PROPOSED"
    with pytest.raises(OODALearningError, match="proposal_not_found"):
        learner.review(
            workspace_id="ws-b",
            proposal_id=proposal.proposal_id,
            reviewer="attacker",
            approve=True,
            reason="cross-tenant",
        )

    restarted = OODALearner(
        verification_authority=learner.verification_authority,
        evidence_registry=learner.evidence_registry,
        store=store,
    )
    assert restarted.proposal("ws-b", proposal.proposal_id) is None
    with pytest.raises(OODALearningError, match="proposal_signal_not_found"):
        restarted.propose(workspace_id="ws-b", signal_id=signal.signal_id, change="hijack")
