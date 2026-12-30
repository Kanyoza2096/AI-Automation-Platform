"""The Council retirement renamed the decision event; consumers must follow it.

`council.decided` no longer has a producer: the Director governance plane emits
`governance.decided` (`core/synapses.py`). Two consumers were still keyed on the
retired name, so they silently stopped receiving decisions. These tests pin the
migration and, just as importantly, that nothing about the payload contract
changed: the consumers stay observers and mint no authority.
"""
from __future__ import annotations

import asyncio
import pathlib

from core.autonomous_loop import AutonomousLoop

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _governance_payload(**overrides):
    payload = {
        "decision_id": "dec-1",
        "action": "publish",
        "approved": False,
        "workspace_id": "ws-1",
        "correlation_id": "corr-1",
        "risk_level": "medium",
        "reason": "governance_deliberation",
    }
    payload.update(overrides)
    return payload


def test_autonomous_loop_routes_the_live_governance_event():
    loop = AutonomousLoop(workspace_id="ws-1")
    routing = loop._routing

    assert routing.get("governance.decided") is not None
    assert "council.decided" not in routing, "the retired event has no producer"


def test_governance_decision_is_counted_by_the_loop():
    loop = AutonomousLoop(workspace_id="ws-1")
    before = loop._metrics.decisions_made

    handler = loop._routing["governance.decided"]
    asyncio.run(handler(_governance_payload()))

    assert loop._metrics.decisions_made == before + 1


def test_malformed_governance_payload_is_quarantined_not_counted():
    loop = AutonomousLoop(workspace_id="ws-1")
    before = loop._metrics.decisions_made

    handler = loop._routing["governance.decided"]
    asyncio.run(handler(_governance_payload(action="")))

    assert loop._metrics.decisions_made == before


def test_council_decided_survives_only_as_a_historical_read_surface():
    """No runtime module may subscribe to or emit the retired event again."""
    allowed = {"api/organism_body_routes.py"}
    offenders = []
    for path in REPO_ROOT.rglob("*.py"):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel.startswith(("tests/", "docs/")) or "/__pycache__/" in rel:
            continue
        if "council.decided" in path.read_text(errors="ignore"):
            if rel not in allowed:
                offenders.append(rel)
    assert offenders == [], offenders


def test_organism_mind_projection_observes_the_live_event():
    from api import organism_body_routes

    assert "governance.decided" in organism_body_routes.MIND_EVENTS
