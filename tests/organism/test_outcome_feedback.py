import asyncio

from core.decision_gate import DecisionGate, DecisionSource
from core.outcome_feedback import record_action_outcome


def test_outcome_persists_mutated_decision(monkeypatch):
    gate = DecisionGate()
    calls = []
    monkeypatch.setattr(gate, "_persist", lambda d: calls.append((d.decision_id, d.outcome)))
    d = gate.issue(source=DecisionSource.DIRECTOR_AUTO, workspace_id="ws", action_name="publish", approved=True)
    calls.clear()
    gate.record_outcome(d.decision_id, outcome="success", score=1.0, source="system")
    assert calls == [(d.decision_id, "success")]


def test_outcome_feedback_rejects_workspace_mismatch():
    gate = DecisionGate()
    d = gate.issue(source=DecisionSource.DIRECTOR_AUTO, workspace_id="ws-a", action_name="publish", approved=True)
    import core.decision_gate as mod
    old = mod.decision_gate
    mod.decision_gate = gate
    try:
        try:
            asyncio.run(record_action_outcome(
                outcome="success", decision_id=d.decision_id, workspace_id="ws-b"
            ))
        except PermissionError:
            pass
        else:
            raise AssertionError("cross-workspace outcome was accepted")
    finally:
        mod.decision_gate = old


def test_intelligence_learns_verified_outcome_by_decision_id():
    from core.autonomous_loop import IntelligenceEngine, DecisionType
    from datetime import datetime, timezone

    engine = IntelligenceEngine()
    decision = type("D", (), {
        "decision_id": "dec-test", "action": "monitor", "rationale": "x",
        "confidence": 0.8,
    })()
    engine._decision_history.append({"decision": {"decision_id": "dec-test", "action": "monitor"}})
    before = engine._confidence
    assert engine.learn_by_decision_id("dec-test", outcome="success", success=True, score=1.0)
    assert engine._confidence > before
    assert engine._decision_history[-1]["success"] is True


def test_execution_receipt_feedback_is_not_council_business_learning(monkeypatch):
    import core.decision_gate as decision_gate_module
    import core.outcome_feedback as feedback_module

    gate = DecisionGate()
    decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="ws-execution-only",
        action_name="publish",
        approved=True,
    )
    calls = []

    async def record_nudge(*args, **kwargs):
        calls.append((args, kwargs))

    original_gate = decision_gate_module.decision_gate
    monkeypatch.setattr(decision_gate_module, "decision_gate", gate)
    monkeypatch.setattr(feedback_module, "_nudge_council", record_nudge)
    try:
        result = asyncio.run(record_action_outcome(
            outcome="success",
            decision_id=decision.decision_id,
            workspace_id="ws-execution-only",
            source="server_execution_receipt_verifier",
            verified=True,
            outcome_kind="execution_receipt",
            evidence_refs=("action_outbox:intent-1", "execution_ledger:exec-1"),
            provenance={"execution_id": "exec-1"},
        ))
    finally:
        decision_gate_module.decision_gate = original_gate

    assert result["verified_execution"] is True
    assert result["business_outcome_verified"] is False
    assert result["outcome_kind"] == "execution_receipt"
    assert decision.outcome == "success"
    assert decision.metadata["verified_execution"] is True
    assert decision.metadata["business_outcome_verified"] is False
    assert calls == []


def test_execution_receipt_cannot_be_given_a_business_score():
    import pytest

    try:
        asyncio.run(record_action_outcome(
            outcome="success",
            workspace_id="ws",
            source="server_execution_receipt_verifier",
            verified=True,
            outcome_kind="execution_receipt",
            score=0.95,
            evidence_refs=("execution_ledger:exec-1",),
        ))
    except ValueError as exc:
        assert "cannot set a business score" in str(exc)
    else:
        raise AssertionError("execution receipt accepted caller-supplied business score")


def test_autonomous_loop_rejects_execution_receipt_as_business_outcome_learning():
    from types import SimpleNamespace
    from core.autonomous_loop import AutonomousLoop

    class _Learning:
        def __init__(self):
            self.calls = []

        def learn_by_decision_id(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return True

    loop = object.__new__(AutonomousLoop)
    learner = _Learning()
    loop.workspace_id = "ws-1"
    loop.intelligence = learner
    loop._metrics = SimpleNamespace(verified_outcomes_learned=0)

    asyncio.run(loop._handle_outcome_recorded({
        "workspace_id": "ws-1",
        "decision_id": "decision-1",
        "outcome": "success",
        "verified_outcome": True,
        "business_outcome_verified": False,
        "outcome_kind": "execution_receipt",
    }))
    asyncio.run(loop._handle_outcome_recorded({
        "workspace_id": "ws-2",
        "decision_id": "decision-2",
        "outcome": "success",
        "verified_outcome": True,
        "business_outcome_verified": True,
        "outcome_kind": "business_outcome",
        "evidence_refs": ["crm:event-2"],
        "provenance": {"verified_by": "server_business_outcome_verifier"},
    }))

    assert learner.calls == []
    assert loop._metrics.verified_outcomes_learned == 0


def test_business_outcome_requires_server_verifier_provenance():
    import pytest

    with pytest.raises(ValueError, match="verifier-issued verification capability"):
        asyncio.run(record_action_outcome(
            outcome="success",
            workspace_id="ws",
            source="caller",
            verified=True,
            outcome_kind="business_outcome",
            evidence_refs=("crm:event-1",),
            provenance={"verified_by": "caller"},
        ))


def test_business_outcome_requires_explicit_tenant_workspace():
    import pytest

    with pytest.raises(ValueError, match="explicit tenant workspace"):
        asyncio.run(record_action_outcome(
            outcome="success",
            source="server_business_outcome_verifier",
            verified=True,
            outcome_kind="business_outcome",
            evidence_refs=("crm:event-1",),
            provenance={"verified_by": "server_business_outcome_verifier"},
        ))


def test_verified_outcome_persistence_fails_before_decision_mutation(monkeypatch):
    import pytest
    import core.decision_gate as decision_gate_module

    gate = DecisionGate()
    decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="ws-durable",
        action_name="publish",
        approved=True,
    )

    class _FailingQuery:
        def insert(self, _record):
            return self

        def execute(self):
            raise RuntimeError("database unavailable")

    class _FailingDB:
        def table(self, _name):
            return _FailingQuery()

    monkeypatch.setattr(gate, "_get_db", lambda: _FailingDB())
    monkeypatch.setattr(gate, "_is_production", lambda: True)
    monkeypatch.setattr(decision_gate_module, "decision_gate", gate)

    with pytest.raises(RuntimeError, match="Outcome persistence unavailable"):
        asyncio.run(record_action_outcome(
            outcome="success",
            decision_id=decision.decision_id,
            workspace_id="ws-durable",
            source="server_execution_receipt_verifier",
            verified=True,
            outcome_kind="execution_receipt",
            evidence_refs=("execution_ledger:exec-1",),
            provenance={"execution_id": "exec-1"},
        ))

    assert decision.outcome is None
    assert decision.metadata.get("verified_execution") is not True


def test_verified_decision_outcome_without_evidence_class_is_rejected():
    import pytest

    with pytest.raises(ValueError, match="classified as execution_receipt or business_outcome"):
        asyncio.run(record_action_outcome(
            outcome="success",
            decision_id="decision-1",
            workspace_id="ws-1",
            source="internal",
            verified=True,
            evidence_refs=("ledger:receipt-1",),
        ))


def test_verified_execution_receipt_requires_existing_governed_decision(monkeypatch):
    import pytest
    import core.decision_gate as decision_gate_module

    gate = DecisionGate()
    monkeypatch.setattr(decision_gate_module, "decision_gate", gate)

    with pytest.raises(ValueError, match="existing governed decision"):
        asyncio.run(record_action_outcome(
            outcome="success",
            decision_id="missing-decision",
            workspace_id="ws-1",
            source="server_execution_receipt_verifier",
            verified=True,
            outcome_kind="execution_receipt",
            evidence_refs=("execution_ledger:exec-1",),
        ))
