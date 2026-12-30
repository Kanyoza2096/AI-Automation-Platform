"""Tests for the additive intelligence section in GET /organism/mind."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from api import organism_body_routes as routes
from services.intelligence_evidence_graph import IntelligenceEvidenceGraph
from services.intelligence_evidence_persistence import IntelligenceEvidenceRepository

WS = "ws-a"


def _request(workspace_id=WS):
    return SimpleNamespace(
        state=SimpleNamespace(
            auth_identity=SimpleNamespace(workspace_id=workspace_id, is_species=False)
        )
    )


def _seed_evidence(path: Path) -> None:
    repository = IntelligenceEvidenceRepository(path)
    graph = IntelligenceEvidenceGraph()
    signal = graph.add_node(
        node_type="signal",
        workspace_id=WS,
        payload={"kind": "inventory_low", "title": "Inventory low"},
        provenance={"source": "inventory-monitor"},
        created_at="2026-12-14T10:00:00+00:00",
    )
    interpretation = graph.add_node(
        node_type="interpretation",
        workspace_id=WS,
        payload={"meaning": "replenish"},
        provenance={"signal_node_id": signal.node_id},
        created_at="2026-12-14T10:01:00+00:00",
    )
    decision = graph.add_node(
        node_type="decision",
        workspace_id=WS,
        payload={"decision": "replenish", "rationale": "stock below threshold"},
        provenance={"interpretation_node_id": interpretation.node_id},
        created_at="2026-12-14T10:02:00+00:00",
    )
    recommendation = graph.add_node(
        node_type="recommendation",
        workspace_id=WS,
        payload={
            "action_type": "supply_chain.replenish",
            "risk_class": "LOW",
            "confidence": 0.9,
            "uncertainty": 0.0,
            "evidence_refs": [signal.node_id],
            "autonomy_level": "L2",
        },
        provenance={"decision_node_id": decision.node_id},
        created_at="2026-12-14T10:03:00+00:00",
    )
    graph.link(signal.node_id, interpretation.node_id, relation="interprets")
    graph.link(interpretation.node_id, decision.node_id, relation="supports")
    graph.link(decision.node_id, recommendation.node_id, relation="recommends")
    repository.append_snapshot(graph.snapshot())
    repository.close()


def test_merge_mind_rows_dedupes_and_orders_newest_first():
    rows = [
        {"event_id": "old", "published_at": "2026-12-14T09:00:00+00:00"},
        {"event_id": "new", "published_at": "2026-12-14T11:00:00+00:00"},
        {"id": "durable", "occurred_at": "2026-12-14T10:00:00+00:00"},
    ]
    merged = routes._merge_mind_rows(rows[:2], [rows[2], rows[2]], limit=10)
    assert [row.get("event_id") or row.get("id") for row in merged] == ["new", "durable", "old"]


def test_intelligence_mind_reads_durable_evidence_graph(tmp_path, monkeypatch):
    path = tmp_path / "intelligence.sqlite"
    _seed_evidence(path)
    monkeypatch.setenv("KDO_INTELLIGENCE_STORE_PATH", str(path))

    section = routes._intelligence_mind(WS, 20)

    assert section["sources"]["evidence_graph"] == "OBSERVED"
    assert len(section["decisions"]) == 1
    assert len(section["proposals"]) == 1
    assert len(section["conditions"]) == 1
    assert len(section["events"]) == 1  # interpretation
    assert section["decisions"][0]["advisory_only"] is True
    assert section["decisions"][0]["execution_authority"] == "none"
    assert section["decisions"][0]["created_at"] == "2026-12-14T10:02:00+00:00"


def test_intelligence_mind_reports_unavailable_without_store(monkeypatch):
    monkeypatch.delenv("KDO_INTELLIGENCE_STORE_PATH", raising=False)
    section = routes._intelligence_mind(WS, 20)
    assert section["sources"]["evidence_graph"] == "UNAVAILABLE"
    assert "evidence_graph_not_configured" in section["unknowns"]
    assert section["decisions"] == []


def test_organism_mind_merges_durable_rows_and_keeps_existing_contract(monkeypatch):
    durable = {
        "decisions": [
            {
                "id": "decision-node",
                "decision_id": "decision-node",
                "category": "decision",
                "event_name": "intelligence.decision",
                "title": "replenish",
                "description": "stock below threshold",
                "status": None,
                "occurred_at": "2026-12-14T10:02:00+00:00",
                "created_at": "2026-12-14T10:02:00+00:00",
                "source": "intelligence_evidence_graph",
                "advisory_only": True,
                "execution_authority": "none",
            }
        ],
        "proposals": [],
        "conditions": [],
        "events": [],
        "sources": {"council_decisions": "UNAVAILABLE", "evidence_graph": "OBSERVED"},
        "unknowns": ["governance_decisions_unavailable"],
        "provenance": {"advisory_only": True, "execution_authority": "none"},
    }
    monkeypatch.setattr(routes, "_get_bus", lambda: None)
    monkeypatch.setattr(routes, "_intelligence_mind", lambda workspace_id, limit: durable)

    result = asyncio.run(routes.organism_mind(_request(), workspace_id=None, limit=40, _auth=True))

    assert result["section"] == "mind"
    assert result["workspace_id"] == WS
    assert result["counts"]["decisions"] == 1
    assert result["recent_decisions"][0]["decision_id"] == "decision-node"
    assert result["intelligence"]["sources"]["evidence_graph"] == "OBSERVED"
    # Existing keys remain present for the deployed frontend contract.
    for key in ("counts", "recent_decisions", "recent_proposals", "recent_conditions", "recent_events"):
        assert key in result


def test_organism_mind_keeps_working_when_intelligence_is_unavailable(monkeypatch):
    monkeypatch.setattr(routes, "_get_bus", lambda: None)
    monkeypatch.setattr(
        routes,
        "_intelligence_mind",
        lambda workspace_id, limit: {
            "decisions": [],
            "proposals": [],
            "conditions": [],
            "events": [],
            "sources": {},
            "unknowns": ["intelligence_brain_unavailable:RuntimeError"],
            "provenance": {"advisory_only": True, "execution_authority": "none"},
        },
    )
    result = asyncio.run(routes.organism_mind(_request(), workspace_id=None, limit=40, _auth=True))
    assert result["counts"] == {"decisions": 0, "proposals": 0, "conditions": 0}
    assert result["intelligence"]["unknowns"] == ["intelligence_brain_unavailable:RuntimeError"]
