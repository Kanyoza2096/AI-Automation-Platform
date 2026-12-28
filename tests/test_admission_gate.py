"""Unified admission gate contract tests."""
from __future__ import annotations

import pytest

from services.director.orchestration.admission_gate import AdmissionRequest, evaluate
from services.director.orchestration.context_assembly import ContextAssemblyError
from services.director.orchestration.deadlines import RouteAttempt
from services.director.orchestration.dispatch_gate import WaveAgent


def _request(**overrides) -> AdmissionRequest:
    payload = {
        "mission_id": "mission-1",
        "workspace_id": "workspace-1",
        "brief": "Review the supplied knowledge-base material.",
        "agents": (
            WaveAgent(
                agent_id="agent-1",
                capability="kb_retrieval",
                required_seconds=20,
                budget_seconds=30,
            ),
        ),
        "timeout_seconds": 60,
        "max_run_seconds": 120,
        "wave_budget_seconds": 60,
    }
    payload.update(overrides)
    return AdmissionRequest(**payload)


def test_route_chain_is_required_by_default():
    with pytest.raises(ContextAssemblyError) as excinfo:
        evaluate(_request())

    assert excinfo.value.reason == "context_route_attempts_required"


def test_scalar_adapter_budget_path_does_not_fabricate_route_attempts():
    verdict = evaluate(_request(route_chain_required=False))

    assert verdict.dispatch_permitted is True
    assert verdict.dispatch_blockers == ()
    assert verdict.deadline_plan is None
    assert verdict.publish_permitted is False


def test_scalar_adapter_budget_still_blocks_insufficient_budget():
    verdict = evaluate(
        _request(
            route_chain_required=False,
            agents=(
                WaveAgent(
                    agent_id="agent-1",
                    capability="kb_retrieval",
                    required_seconds=40,
                    budget_seconds=30,
                ),
            ),
        )
    )

    assert verdict.dispatch_permitted is False
    assert "wave_route_budget_insufficient" in verdict.dispatch_blockers


def test_real_route_chain_still_enforces_cumulative_deadline():
    verdict = evaluate(
        _request(
            route_attempts=(
                RouteAttempt("provider-a", 45),
                RouteAttempt("provider-b", 30),
            ),
            wave_budget_seconds=60,
        )
    )

    assert verdict.dispatch_permitted is False
    assert "route_chain_exceeds_budget" in verdict.dispatch_blockers
    assert verdict.deadline_plan is not None
