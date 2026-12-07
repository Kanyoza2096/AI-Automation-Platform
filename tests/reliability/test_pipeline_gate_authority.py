"""Pipeline gate must never synthesize identity or mint authority."""
from __future__ import annotations

import pytest

from core.pipeline import Decision, PipelineResult
from core.request_context import RequestContext, clear_request_context, set_request_context
from domain.publishing import pipeline_gate


def test_absent_context_cannot_synthesize_operator():
    clear_request_context()
    with pytest.raises(PermissionError, match="trusted_request_context_required"):
        pipeline_gate.ensure_context("ws-a")


def test_gate_denies_without_a_real_decision(monkeypatch):
    ctx = RequestContext(
        principal_id="human-1",
        workspace_id="ws-a",
        role="operator",
        principal_type="human",
        auth_method="supabase_jwt",
    )
    set_request_context(ctx)
    monkeypatch.setattr(
        pipeline_gate,
        "run_action_pipeline",
        lambda **kwargs: PipelineResult(
            decision=Decision.ALLOW,
            allowed=True,
            reason="pipeline_allow",
            workspace_id="ws-a",
            metadata={},
        ),
    )
    with pytest.raises(PermissionError, match="decision_gate_decision_required"):
        pipeline_gate.gate_publish(workspace_id="ws-a")
    clear_request_context()


def test_gate_returns_only_existing_decision(monkeypatch):
    ctx = RequestContext(
        principal_id="human-1",
        workspace_id="ws-a",
        role="operator",
        principal_type="human",
        auth_method="supabase_jwt",
    )
    set_request_context(ctx)
    monkeypatch.setattr(
        pipeline_gate,
        "run_action_pipeline",
        lambda **kwargs: PipelineResult(
            decision=Decision.ALLOW,
            allowed=True,
            decision_id="dec-existing",
            workspace_id="ws-a",
            metadata={"decision_gate_id": "dec-existing"},
        ),
    )
    allowed, result = pipeline_gate.gate_publish(workspace_id="ws-a")
    assert allowed is True
    assert result.decision_id == "dec-existing"
    clear_request_context()
