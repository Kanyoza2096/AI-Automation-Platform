from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from core.dreams import DreamSystem
from council.memory import OutcomeMemory
from council.models import DecisionState


def _trusted_provenance():
    return {"verified_by": "server_business_outcome_verifier", "observation_id": "obs-1"}


def test_council_memory_keeps_operator_outcome_as_unverified_observation():
    memory = OutcomeMemory()
    memory.record(
        "decision-operator",
        DecisionState.APPROVED,
        "success",
        success_metric=1.0,
    )

    record = memory.get_recent(limit=1)[0]
    assert record.verified is False
    assert record.outcome_kind == "operator_observation"
    assert record.evidence_refs == ()
    assert record.provenance == {}


def test_council_memory_trusts_only_server_verified_business_evidence():
    memory = OutcomeMemory()
    memory.record(
        "decision-forged",
        DecisionState.APPROVED,
        "success",
        verified=True,
        outcome_kind="business_outcome",
        workspace_id="ws-1",
        evidence_refs=("crm:event-1",),
        provenance={"verified_by": "caller"},
    )
    memory.record(
        "decision-verified",
        DecisionState.APPROVED,
        "success",
        verified=True,
        outcome_kind="business_outcome",
        workspace_id="ws-1",
        evidence_refs=("crm:event-2",),
        provenance=_trusted_provenance(),
    )
    memory.record(
        "decision-unbound",
        DecisionState.APPROVED,
        "success",
        verified=True,
        outcome_kind="business_outcome",
        evidence_refs=("crm:event-3",),
        provenance=_trusted_provenance(),
    )

    forged, verified, unbound = memory.get_recent(limit=3)
    assert forged.verified is False
    assert forged.outcome_kind == "operator_observation"
    assert forged.workspace_id == "ws-1"
    assert verified.verified is True
    assert verified.outcome_kind == "business_outcome"
    assert verified.evidence_refs == ("crm:event-2",)
    assert unbound.verified is False
    assert unbound.workspace_id is None


def test_dream_system_ignores_execution_events_and_operator_reports(monkeypatch):
    import core.decision_gate as decision_gate_module
    import core.unified_bus as unified_bus_module

    now = datetime.now(timezone.utc)
    memory = OutcomeMemory()
    memory.record(
        "operator-report",
        DecisionState.APPROVED,
        "success",
        success_metric=1.0,
    )
    memory.record(
        "verified-business",
        DecisionState.APPROVED,
        "success",
        success_metric=0.85,
        verified=True,
        outcome_kind="business_outcome",
        workspace_id="ws-1",
        evidence_refs=("analytics:conversion-7",),
        provenance=_trusted_provenance(),
    )

    def event(name, payload):
        return SimpleNamespace(
            event_name=name,
            payload=payload,
            published_at=now,
        )

    bus = SimpleNamespace(_event_store=[
        event("post.published", {
            "workspace_id": "ws-1", "decision_id": "publish-1",
        }),
        event("content.failed", {
            "workspace_id": "ws-1", "decision_id": "publish-2",
        }),
        event("outcome.recorded", {
            "workspace_id": "ws-1",
            "decision_id": "execution-1",
            "outcome": "success",
            "outcome_kind": "execution_receipt",
            "verified_execution": True,
            "verified_outcome": False,
            "business_outcome_verified": False,
            "evidence_refs": ["execution_ledger:exec-1"],
            "provenance": {"verified_by": "server_execution_receipt_verifier"},
        }),
        event("outcome.recorded", {
            "workspace_id": "ws-1",
            "decision_id": "operator-1",
            "outcome": "success",
            "outcome_kind": "decision_outcome",
            "verified_outcome": True,
        }),
        event("outcome.recorded", {
            "workspace_id": "ws-2",
            "decision_id": "cross-tenant-business",
            "outcome": "success",
            "outcome_kind": "business_outcome",
            "verified_outcome": True,
            "business_outcome_verified": True,
            "evidence_refs": ["crm:verified-event-cross-tenant"],
            "provenance": _trusted_provenance(),
        }),
        event("outcome.recorded", {
            "workspace_id": "ws-1",
            "decision_id": "business-1",
            "outcome": "failure",
            "score": 0.1,
            "outcome_kind": "business_outcome",
            "verified_outcome": True,
            "business_outcome_verified": True,
            "evidence_refs": ["crm:verified-event-9"],
            "provenance": _trusted_provenance(),
        }),
    ])

    monkeypatch.setattr(decision_gate_module, "decision_gate", SimpleNamespace(_decisions={}))
    monkeypatch.setattr(unified_bus_module, "get_bus_sync", lambda: bus)
    dreams = DreamSystem(council=SimpleNamespace(memory=memory))
    dreams.workspace_id = "ws-1"

    decisions = asyncio.run(dreams._collect_today_decisions())

    assert [item["proposal_id"] for item in decisions] == [
        "verified-business",
        "business-1",
    ]
    assert all(item["verified_business_outcome"] is True for item in decisions)


def test_dream_reliability_uses_only_verified_business_outcome_denominator():
    dreams = DreamSystem()
    insights = dreams._analyze_decisions([
        {"proposal_id": "unmeasured-decision", "actual_outcome": None},
        {"proposal_id": "execution-receipt", "actual_outcome": "success"},
        {
            "proposal_id": "business-success",
            "actual_outcome": "success",
            "verified_business_outcome": True,
        },
        {
            "proposal_id": "business-failure",
            "actual_outcome": "failure",
            "verified_business_outcome": True,
        },
    ])

    summary = next(item for item in insights if item["type"] == "daily_summary")
    assert summary["success_rate"] == 0.5
    assert summary["total_decisions"] == 2


def test_dream_does_not_recalibrate_council_without_verified_business_outcomes():
    calls = []

    class Persona:
        def update_reliability(self, value):
            calls.append(value)

    class Config:
        approval_threshold = 0.6

    council = SimpleNamespace(
        _personas={"persona": Persona()},
        config=Config(),
    )
    dreams = DreamSystem(council=council)

    insights = dreams._analyze_decisions([
        {"proposal_id": "execution-only", "actual_outcome": "success"},
        {"proposal_id": "unverified", "actual_outcome": "failure"},
    ])
    asyncio.run(dreams._update_council_reliability(insights))

    assert insights[0]["type"] == "no_verified_outcome_data"
    assert calls == []
    assert council.config.approval_threshold == 0.6


def test_workspace_bound_autonomous_loop_learns_verified_business_outcome_only():
    from core.autonomous_loop import AutonomousLoop

    class Learner:
        def __init__(self):
            self.calls = []

        def learn_by_decision_id(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return True

    loop = object.__new__(AutonomousLoop)
    loop.workspace_id = "ws-1"
    loop.intelligence = Learner()
    loop._metrics = SimpleNamespace(verified_outcomes_learned=0)

    asyncio.run(loop._handle_outcome_recorded({
        "workspace_id": "ws-1",
        "decision_id": "decision-business-1",
        "outcome": "success",
        "score": 0.9,
        "outcome_kind": "business_outcome",
        "verified_outcome": True,
        "business_outcome_verified": True,
        "evidence_refs": ["analytics:business-result-1"],
        "provenance": _trusted_provenance(),
    }))

    assert len(loop.intelligence.calls) == 1
    assert loop.intelligence.calls[0][0] == ("decision-business-1",)
    assert loop.intelligence.calls[0][1]["outcome"] == "success"
    assert loop.intelligence.calls[0][1]["workspace_id"] == "ws-1"
    assert loop._metrics.verified_outcomes_learned == 1


def test_unscoped_dream_system_never_aggregates_tenant_outcomes(monkeypatch):
    import core.decision_gate as decision_gate_module
    import core.unified_bus as unified_bus_module

    now = datetime.now(timezone.utc)
    bus = SimpleNamespace(_event_store=[
        SimpleNamespace(
            event_name="outcome.recorded",
            published_at=now,
            payload={
                "workspace_id": "tenant-a",
                "decision_id": "tenant-a-decision",
                "outcome": "success",
                "outcome_kind": "business_outcome",
                "verified_outcome": True,
                "business_outcome_verified": True,
                "evidence_refs": ["crm:tenant-a-event"],
                "provenance": _trusted_provenance(),
            },
        )
    ])
    monkeypatch.setattr(decision_gate_module, "decision_gate", SimpleNamespace(_decisions={}))
    monkeypatch.setattr(unified_bus_module, "get_bus_sync", lambda: bus)

    decisions = asyncio.run(DreamSystem()._collect_today_decisions())

    assert decisions == []


def test_intelligence_decision_history_rejects_cross_workspace_learning():
    from core.autonomous_loop import IntelligenceEngine

    engine = IntelligenceEngine()
    engine._decision_history.append({
        "workspace_id": "ws-2",
        "decision": {
            "decision_id": "decision-cross-tenant",
            "workspace_id": "ws-2",
            "action": "monitor",
            "state": "state-2",
        },
    })
    initial_confidence = engine._confidence

    assert engine.learn_by_decision_id(
        "decision-cross-tenant",
        outcome="success",
        success=True,
        workspace_id="ws-1",
    ) is False
    assert engine._confidence == initial_confidence
    assert engine.learn_by_decision_id(
        "decision-cross-tenant",
        outcome="success",
        success=True,
        workspace_id="ws-2",
    ) is True


def test_council_persona_reliability_ignores_unverified_operator_report():
    from council.engine import DemocracyEngine
    from types import SimpleNamespace

    engine = DemocracyEngine(workspace_id="ws-1")
    calls = []
    engine.reliability.record_outcome = lambda *args: calls.append(args)
    engine._cache["proposal-1"] = {
        "votes": [SimpleNamespace(member="persona-a", vote="approve")]
    }

    engine.record_outcome(
        "proposal-1",
        DecisionState.APPROVED,
        "success",
        success_metric=1.0,
    )
    assert calls == []

    engine.record_outcome(
        "proposal-1",
        DecisionState.APPROVED,
        "success",
        success_metric=0.9,
        verified=True,
        outcome_kind="business_outcome",
        workspace_id="ws-1",
        evidence_refs=("analytics:business-result-1",),
        provenance=_trusted_provenance(),
    )
    assert calls == [("persona-a", "approve", "success")]
