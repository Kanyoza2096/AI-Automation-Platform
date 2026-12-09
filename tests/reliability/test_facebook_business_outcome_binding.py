from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.decision_gate import Decision, DecisionGate, DecisionGateError, DecisionSource
from services.facebook_business_outcome_runtime import bind_facebook_post_for_measurement


class _Query:
    def __init__(self, rows):
        self.rows = rows
        self.filters = {}

    def select(self, *_args):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, _value):
        return self

    def execute(self):
        return SimpleNamespace(data=[
            row for row in self.rows
            if all(row.get(key) == value for key, value in self.filters.items())
        ])


class _DB:
    def __init__(self, rows):
        self.rows = rows

    def table(self, name):
        assert name == "business_outcome_measurement_contracts"
        return _Query(self.rows)


def _gate():
    gate = DecisionGate()
    decision = Decision(
        decision_id="decision-1",
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="ws-1",
        action_name="publish",
        approved=True,
        correlation_id="corr-1",
        metadata={
            "brand_id": "brand-1",
            "platform": "facebook",
        },
    )
    gate._decisions[decision.decision_id] = decision
    gate._persist = lambda _decision: True
    return gate


def test_decision_gate_binds_post_identity_without_recording_outcome():
    gate = _gate()
    bound = gate.bind_published_object(
        "decision-1",
        workspace_id="ws-1",
        brand_id="brand-1",
        platform="facebook",
        platform_post_id="page-1_post-9",
        objective_id="objective-1",
    )
    assert bound.platform_post_id == "page-1_post-9"
    assert bound.metadata["platform_post_id"] == "page-1_post-9"
    assert bound.metadata["objective_id"] == "objective-1"
    assert bound.outcome is None


def test_decision_gate_rejects_cross_workspace_post_binding():
    gate = _gate()
    with pytest.raises(DecisionGateError, match="published_object_workspace_mismatch"):
        gate.bind_published_object(
            "decision-1",
            workspace_id="ws-other",
            brand_id="brand-1",
            platform="facebook",
            platform_post_id="page-1_post-9",
        )


def test_facebook_binding_is_optional_without_enabled_contract(monkeypatch):
    import core.decision_gate as gate_module

    gate = _gate()
    monkeypatch.setattr(gate_module, "decision_gate", gate)
    status = bind_facebook_post_for_measurement(
        workspace_id="ws-1",
        decision_id="decision-1",
        objective_id="objective-1",
        brand_id="brand-1",
        platform="facebook",
        platform_post_id="page-1_post-9",
        db=_DB([]),
    )
    assert status == "not_configured"
    assert gate.get("decision-1").platform_post_id is None


def test_facebook_binding_persists_only_enabled_supported_contract(monkeypatch):
    import core.decision_gate as gate_module

    gate = _gate()
    monkeypatch.setattr(gate_module, "decision_gate", gate)
    status = bind_facebook_post_for_measurement(
        workspace_id="ws-1",
        decision_id="decision-1",
        objective_id="objective-1",
        brand_id="brand-1",
        platform="facebook",
        platform_post_id="page-1_post-9",
        db=_DB([{"id": "contract-1", "workspace_id": "ws-1", "objective_id": "objective-1", "enabled": True, "metric": "facebook_post_media_views"}]),
    )
    assert status == "bound"
    assert gate.get("decision-1").platform_post_id == "page-1_post-9"


def test_facebook_binding_rejects_unsupported_contract_metric(monkeypatch):
    import core.decision_gate as gate_module

    gate = _gate()
    monkeypatch.setattr(gate_module, "decision_gate", gate)
    with pytest.raises(RuntimeError, match="facebook_measurement_contract_metric_unsupported"):
        bind_facebook_post_for_measurement(
            workspace_id="ws-1",
            decision_id="decision-1",
            objective_id="objective-1",
            brand_id="brand-1",
            platform="facebook",
            platform_post_id="page-1_post-9",
            db=_DB([{"id": "contract-1", "workspace_id": "ws-1", "objective_id": "objective-1", "enabled": True, "metric": "revenue"}]),
        )


def test_decision_gate_rejects_binding_to_unapproved_decision():
    gate = _gate()
    gate.get("decision-1").approved = False
    with pytest.raises(DecisionGateError, match="published_object_decision_not_approved"):
        gate.bind_published_object(
            "decision-1",
            workspace_id="ws-1",
            brand_id="brand-1",
            platform="facebook",
            platform_post_id="page-1_post-9",
            objective_id="objective-1",
        )
