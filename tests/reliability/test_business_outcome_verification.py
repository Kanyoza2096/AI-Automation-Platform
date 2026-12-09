from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.business_outcome_capability import BusinessOutcomeVerification
from core.decision_gate import DecisionGate, DecisionSource
from services.business_outcome_verification import (
    BusinessOutcomeVerificationError,
    verify_and_record_business_outcome,
)


class _Query:
    def __init__(self, table, contract, writes):
        self.table_name = table
        self.contract = contract
        self.writes = writes
        self.filters = {}

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, *_args):
        return self

    def insert(self, row):
        self.writes.append((self.table_name, row))
        return self

    def execute(self):
        if self.table_name == "business_outcome_measurement_contracts":
            if all(self.contract.get(k) == v for k, v in self.filters.items()):
                return type("Result", (), {"data": [self.contract]})()
            return type("Result", (), {"data": []})()
        return type("Result", (), {"data": []})()


class _DB:
    def __init__(self, contract):
        self.contract = contract
        self.writes = []

    def table(self, name):
        return _Query(name, self.contract, self.writes)


class _Provider:
    def __init__(self, measurement):
        self.measurement = measurement

    async def fetch_measurement(self, **_kwargs):
        return self.measurement


def _measurement(*, workspace_id="ws-1", decision_id="decision-1"):
    return {
        "workspace_id": workspace_id,
        "decision_id": decision_id,
        "objective_id": "objective-1",
        "metric": "qualified_leads",
        "value": 12,
        "measurement_id": "measurement-1",
        "provider": "crm_authoritative_api",
        "measured_at": datetime.now(timezone.utc).isoformat(),
        "evidence_ref": "crm:measurement-1",
    }


def _contract():
    return {
        "workspace_id": "ws-1",
        "objective_id": "objective-1",
        "metric": "qualified_leads",
        "comparator": "gte",
        "target_value": 10,
        "measurement_window_seconds": 3600,
        "enabled": True,
    }


@pytest.mark.asyncio
async def test_server_verifier_binds_measurement_to_objective_and_decision(monkeypatch):
    import core.decision_gate as decision_gate_module

    gate = DecisionGate()
    decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="ws-1",
        action_name="measure_objective",
        approved=True,
    )
    decision.metadata["objective_id"] = "objective-1"
    db = _DB(_contract())
    monkeypatch.setattr(decision_gate_module, "decision_gate", gate)
    monkeypatch.setattr(gate, "_get_db", lambda: db)
    monkeypatch.setattr(gate, "_persist", lambda _decision: None)

    result = await verify_and_record_business_outcome(
        db=db,
        provider=_Provider(_measurement(decision_id=decision.decision_id)),
        workspace_id="ws-1",
        decision_id=decision.decision_id,
        objective_id="objective-1",
    )

    assert result["business_outcome_verified"] is True
    assert result["learning_eligible"] is True
    assert result["score"] == 1.0
    persisted = next(row for table, row in db.writes if table == "decision_outcomes")
    assert persisted["provenance"]["verifier"] == "business_outcome_verification_service"
    assert persisted["provenance"]["measurement_id"] == "measurement-1"


@pytest.mark.asyncio
async def test_server_verifier_rejects_cross_workspace_measurement(monkeypatch):
    import core.decision_gate as decision_gate_module

    gate = DecisionGate()
    decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="ws-1",
        action_name="measure_objective",
        approved=True,
    )
    decision.metadata["objective_id"] = "objective-1"
    db = _DB(_contract())
    monkeypatch.setattr(decision_gate_module, "decision_gate", gate)

    with pytest.raises(BusinessOutcomeVerificationError, match="measurement_workspace_id_mismatch"):
        await verify_and_record_business_outcome(
            db=db,
            provider=_Provider(_measurement(workspace_id="ws-attacker")),
            workspace_id="ws-1",
            decision_id=decision.decision_id,
            objective_id="objective-1",
        )


def test_provenance_dictionary_cannot_construct_verification_capability():
    with pytest.raises(PermissionError, match="verifier-issued only"):
        BusinessOutcomeVerification(
            _seal=object(),
            workspace_id="ws-1",
            decision_id="decision-1",
            objective_id="objective-1",
            metric="qualified_leads",
            measured_value=12,
            target_value=10,
            measurement_id="measurement-1",
            provider="crm_authoritative_api",
            measured_at=datetime.now(timezone.utc).isoformat(),
            outcome="success",
            score=1.0,
            evidence_ref="crm:measurement-1",
        )
