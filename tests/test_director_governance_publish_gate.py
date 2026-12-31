"""The Director governance plane preserves the retired deliberation contract.

The Council package used to deliberate in front of the canonical publish
pipeline. That step now lives in ``services.director.deliberation.publish`` and
must keep the same four outcomes: skipped, unavailable (fail closed when
required), a blocking verdict, and an approval. It must also stay advisory: the
DecisionGate / Action Kernel remains the publish authority, so deliberation can
never mint a decision or turn a high-risk publish into an autonomous approval.

These tests exercise the real governance implementation. The only injected
dependency is the lens registry, and it is a real ``LensRegistry`` (empty, to
model "governance unavailable"), not a mock.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from services.director.deliberation import publish as publish_gate
from services.director.deliberation.authority import DirectorGovernance
from services.director.deliberation.lenses import LensRegistry
from services.director.deliberation.models import GovernanceDecision, RiskLevel
from services.director.deliberation.publish import (
    GOVERNANCE_REQUIRED_RISK_LEVELS,
    deliberate_publish,
    governance_required_for,
)

ROOT = Path(__file__).resolve().parents[1]


def _unavailable_governance() -> DirectorGovernance:
    return DirectorGovernance(registry=LensRegistry(lenses=()))


@pytest.fixture()
def unavailable(monkeypatch):
    monkeypatch.setattr(
        publish_gate, "get_director_governance", lambda: _unavailable_governance()
    )


def test_required_risk_levels_are_the_retired_set():
    assert GOVERNANCE_REQUIRED_RISK_LEVELS == frozenset({"medium", "high", "critical"})
    assert governance_required_for("medium", False) is True
    assert governance_required_for("high", False) is True
    assert governance_required_for("critical", False) is True
    assert governance_required_for("low", False) is False
    assert governance_required_for(None, False) is False
    assert governance_required_for("low", True) is True


def test_pipeline_and_gate_agree_on_when_governance_is_required():
    from domain.publishing.canonical_pipeline import (
        _governance_required_for as pipeline_requires,
    )

    for level in ("low", "medium", "high", "critical", "", None):
        for explicit in (False, True):
            assert pipeline_requires(level, explicit) == governance_required_for(
                level, explicit
            ), (level, explicit)


@pytest.mark.asyncio
async def test_not_required_never_consults_governance(unavailable):
    result = await deliberate_publish("ws-1", {"caption": "hello"}, require=False)
    assert result["status"] == "skipped"
    assert result["reason"] == "low_risk_or_authorized_source"


@pytest.mark.asyncio
async def test_unavailable_governance_fails_closed_when_required(unavailable):
    result = await deliberate_publish(
        "ws-1", {"caption": "hello"}, require=True, risk_level="medium"
    )
    assert result["status"] == "unavailable"
    assert result["error_code"] == "director_governance_unavailable"


@pytest.mark.asyncio
async def test_publish_is_never_autonomously_approved():
    # ``publish`` is a HIGH action, and the safety boundary escalates any
    # approved high/critical result to human review.
    result = await deliberate_publish(
        "ws-1", {"caption": "A calm reflection on patience."}, require=True
    )
    assert result["status"] == "needs_revision"
    assert result["decision"] == GovernanceDecision.ESCALATED.value
    assert "safety_boundary_human_review" in result["reason_codes"]
    assert result["risk_level"] == RiskLevel.HIGH.value
    assert result["decided_by"] == "director"
    assert "decision_id" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", ["trivial", "low", "medium", "high", "critical"])
async def test_no_declared_risk_buys_an_autonomous_publish_approval(declared):
    # A caller may raise the tier but never lower the action-derived floor, so
    # every publish deliberation ends in human review rather than ``ok``.
    result = await deliberate_publish(
        "ws-1",
        {"caption": "A short note about rest."},
        require=True,
        risk_level=declared,
    )
    assert result["status"] != "ok"
    assert result["status"] in {"needs_revision", "veto"}
    assert "decision_id" not in result


@pytest.mark.asyncio
async def test_blocking_lens_reports_a_veto_without_minting_authority():
    result = await deliberate_publish(
        "ws-1",
        {"caption": "Guaranteed returns of 300% in one week."},
        require=True,
    )
    assert result["status"] == "veto"
    assert result["decision"] == GovernanceDecision.BLOCKED.value
    assert any(code.startswith("lens_block:") for code in result["reason_codes"])
    assert result["decided_by"] == "director"


def test_pipeline_still_fails_closed_on_unavailable_governance():
    source = (ROOT / "domain" / "publishing" / "canonical_pipeline.py").read_text()
    assert 'if c["status"] == "unavailable" and _require_governance:' in source
    assert '_fail("governance_unavailable"' in source
    assert "risk_level = _effective_publish_risk_level(risk_level)" in source
    assert "governance_risk_level = risk_level" in source
    assert "MANUAL_AUTHORIZED_SOURCES" not in source
    assert "_skip_governance_for_source" not in source


def test_decision_gate_remains_the_publish_authority():
    source = (ROOT / "domain" / "publishing" / "canonical_pipeline.py").read_text()
    assert "assert_publish_allowed(" in source
    # Deliberation output is recorded as advisory evidence, never as authority.
    assert "governance_advisory" in source
