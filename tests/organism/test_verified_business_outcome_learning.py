from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from core.dreams import DreamSystem
from council.memory import OutcomeMemory
from council.models import DecisionState


def _trusted_provenance():
    return {"verified_by": "server_business_outcome_verifier", "verifier": "business_outcome_verification_service", "objective_id": "objective-1", "metric": "qualified_engagement", "measurement_id": "obs-1", "provider": "test-authoritative-provider", "measured_at": datetime.now(timezone.utc).isoformat()}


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
    from core.business_outcome_capability import _issue_business_outcome_verification
    capability = _issue_business_outcome_verification(
        workspace_id="ws-1",
        decision_id="decision-verified",
        objective_id="objective-1",
        metric="qualified_leads",
        measured_value=12,
        target_value=10,
        measurement_id="measurement-2",
        provider="test-authoritative-provider",
        measured_at=datetime.now(timezone.utc).isoformat(),
        outcome="success",
        score=1.0,
        evidence_ref="crm:event-2",
    )
    memory.record(
        "decision-verified",
        DecisionState.APPROVED,
        "success",
        verified=True,
        outcome_kind="business_outcome",
        workspace_id="ws-1",
        evidence_refs=("crm:event-2",),
        verification=capability,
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


def test_dreams_learns_only_durable_workspace_business_outcomes_and_dedupes(monkeypatch):
    import core.decision_gate as decision_gate_module

    now = datetime.now(timezone.utc)
    rows = [
        # Newest record for the same decision wins; duplicated events or
        # retries cannot inflate the learning denominator.
        {
            "decision_id": "decision-1",
            "workspace_id": "ws-1",
            "outcome": "success",
            "score": 0.9,
            "verified": True,
            "outcome_kind": "business_outcome",
            "evidence_refs": ["analytics:decision-1-latest"],
            "provenance": _trusted_provenance(),
            "created_at": now.isoformat(),
        },
        {
            "decision_id": "decision-1",
            "workspace_id": "ws-1",
            "outcome": "failure",
            "score": 0.2,
            "verified": True,
            "outcome_kind": "business_outcome",
            "evidence_refs": ["analytics:decision-1"],
            "provenance": _trusted_provenance(),
            "created_at": now.isoformat(),
        },
        {
            "decision_id": "execution-only",
            "workspace_id": "ws-1",
            "outcome": "success",
            "verified": True,
            "outcome_kind": "execution_receipt",
            "evidence_refs": ["execution_ledger:exec-1"],
            "provenance": {"verified_by": "server_execution_receipt_verifier"},
            "created_at": now.isoformat(),
        },
        {
            "decision_id": "unverified",
            "workspace_id": "ws-1",
            "outcome": "success",
            "verified": False,
            "outcome_kind": "business_outcome",
            "evidence_refs": ["analytics:unverified"],
            "provenance": _trusted_provenance(),
            "created_at": now.isoformat(),
        },
        {
            "decision_id": "wrong-workspace",
            "workspace_id": "ws-2",
            "outcome": "success",
            "verified": True,
            "outcome_kind": "business_outcome",
            "evidence_refs": ["analytics:ws-2"],
            "provenance": _trusted_provenance(),
            "created_at": now.isoformat(),
        },
        {
            "decision_id": "forged",
            "workspace_id": "ws-1",
            "outcome": "success",
            "verified": True,
            "outcome_kind": "business_outcome",
            "evidence_refs": ["analytics:forged"],
            "provenance": {"verified_by": "caller"},
            "created_at": now.isoformat(),
        },
    ]

    class _Query:
        def __init__(self):
            self.filters = []
            self.ordering = None
            self.row_limit = None

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, key, value):
            self.filters.append(("eq", key, value))
            return self

        def gte(self, key, value):
            self.filters.append(("gte", key, value))
            return self

        def lt(self, key, value):
            self.filters.append(("lt", key, value))
            return self

        def order(self, key, *, desc=False):
            self.ordering = (key, desc)
            return self

        def limit(self, value):
            self.row_limit = value
            return self

        def execute(self):
            assert ("eq", "workspace_id", "ws-1") in self.filters
            assert ("eq", "verified", True) in self.filters
            assert ("eq", "outcome_kind", "business_outcome") in self.filters
            assert self.ordering == ("created_at", True)
            assert self.row_limit == 500
            return SimpleNamespace(data=rows)

    query = _Query()
    db = SimpleNamespace(table=lambda name: query if name == "decision_outcomes" else None)
    gate = SimpleNamespace(
        _get_db=lambda: db,
        _decisions={
            "decision-1": SimpleNamespace(
                decision_id="decision-1", workspace_id="ws-1", approved=True,
            )
        },
    )
    monkeypatch.setattr(decision_gate_module, "decision_gate", gate)

    dreams = DreamSystem(council=SimpleNamespace(memory=OutcomeMemory()), workspace_id="ws-1")
    decisions = asyncio.run(dreams._collect_today_decisions())

    assert len(decisions) == 1
    assert decisions[0]["proposal_id"] == "decision-1"
    assert decisions[0]["actual_outcome"] == "success"
    assert decisions[0]["decision"] == "approved"
    assert decisions[0]["workspace_id"] == "ws-1"
    assert decisions[0]["source"] == "durable_verified_business_outcome"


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

    from core.business_outcome_capability import _issue_business_outcome_verification
    capability = _issue_business_outcome_verification(
        workspace_id="ws-1", decision_id="decision-business-1",
        objective_id="objective-1", metric="qualified_engagement",
        measured_value=0.9, target_value=1.0, measurement_id="business-result-1",
        provider="test-authoritative-provider",
        measured_at=datetime.now(timezone.utc).isoformat(),
        outcome="success", score=0.9, evidence_ref="analytics:business-result-1",
    )
    asyncio.run(loop._handle_outcome_recorded({
        "workspace_id": "ws-1",
        "decision_id": "decision-business-1",
        "outcome": "success",
        "score": 0.9,
        "outcome_kind": "business_outcome",
        "verified_outcome": True,
        "business_outcome_verified": True,
        "evidence_refs": ["analytics:business-result-1"],
        "provenance": capability.provenance(),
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

    from core.business_outcome_capability import _issue_business_outcome_verification
    capability = _issue_business_outcome_verification(
        workspace_id="ws-1", decision_id="proposal-1",
        objective_id="objective-1", metric="qualified_leads",
        measured_value=12, target_value=10, measurement_id="business-result-1",
        provider="test-authoritative-provider",
        measured_at=datetime.now(timezone.utc).isoformat(),
        outcome="success", score=0.9, evidence_ref="analytics:business-result-1",
    )
    engine.record_outcome(
        "proposal-1",
        DecisionState.APPROVED,
        "success",
        success_metric=0.9,
        verified=True,
        outcome_kind="business_outcome",
        workspace_id="ws-1",
        evidence_refs=("analytics:business-result-1",),
        verification=capability,
    )
    assert calls == [("persona-a", "approve", "success")]
