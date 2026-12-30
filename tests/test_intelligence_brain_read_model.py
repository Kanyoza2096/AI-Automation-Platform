"""Focused tests for the evidence-backed AI Brain read model.

The Supabase adapter is exercised through a small in-memory postgrest-shaped
double so the real adapter code path (select/eq/order/range/count) runs. The
SQLite sources are the canonical repositories with real files under tmp_path.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.ai_provider import AIReceipt, AIUsage
from services.intelligence_ai_chain_recovery import IntelligenceAIChainRecoveryRepository
from services.intelligence_ai_fabric import AIReceiptRepository
from services.intelligence_brain_read_model import (
    CONTRACT,
    STATE_EMPTY,
    STATE_OBSERVED,
    STATE_UNAVAILABLE,
    BrainRepositories,
    IntelligenceBrainReadModel,
    SupabaseTableSource,
    redact_payload,
)
from services.intelligence_decision_replay import IntelligenceDecisionReplayRepository
from services.intelligence_evidence_graph import IntelligenceEvidenceGraph
from services.intelligence_evidence_persistence import IntelligenceEvidenceRepository

WS_A = "ws-a"
WS_B = "ws-b"
NOW = datetime.now(timezone.utc)


class _Result:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _Query:
    """Minimal postgrest-shaped query used by SupabaseTableSource."""

    def __init__(self, rows):
        self._rows = list(rows)
        self._filters = []
        self._order = None
        self._range = None
        self._limit = None
        self._count = None

    def select(self, _columns, count=None):
        self._count = count
        return self

    def eq(self, column, value):
        self._filters.append(("eq", column, value))
        return self

    def gte(self, column, value):
        self._filters.append(("gte", column, value))
        return self

    def lte(self, column, value):
        self._filters.append(("lte", column, value))
        return self

    def order(self, column, desc=False):
        self._order = (column, desc)
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    def limit(self, value):
        self._limit = value
        return self

    def _apply(self):
        rows = list(self._rows)
        for op, column, value in self._filters:
            if op == "eq":
                rows = [row for row in rows if row.get(column) == value]
            elif op == "gte":
                rows = [row for row in rows if str(row.get(column) or "") >= str(value)]
            elif op == "lte":
                rows = [row for row in rows if str(row.get(column) or "") <= str(value)]
        total = len(rows)
        if self._order:
            column, desc = self._order
            rows.sort(key=lambda row: str(row.get(column) or ""), reverse=desc)
        if self._range:
            start, end = self._range
            rows = rows[start : end + 1]
        if self._limit is not None:
            rows = rows[: self._limit]
        return rows, total

    def execute(self):
        rows, total = self._apply()
        return _Result(rows, total if self._count == "exact" else None)


class _FakeDB:
    def __init__(self, tables):
        self.tables = tables

    def table(self, name):
        return _Query(self.tables.get(name, []))


class _BrokenDB:
    def table(self, name):
        raise RuntimeError("database_unreachable")


def _repos(tmp_path: Path) -> BrainRepositories:
    path = tmp_path / "intelligence.sqlite"
    return BrainRepositories(
        evidence=IntelligenceEvidenceRepository(path),
        receipts=AIReceiptRepository(path),
        replays=IntelligenceDecisionReplayRepository(path),
        chains=IntelligenceAIChainRecoveryRepository(path),
        store_path=str(path),
    )


def _seed_evidence(repos: BrainRepositories, workspace_id: str = WS_A) -> dict:
    graph = IntelligenceEvidenceGraph()
    signal = graph.add_node(
        node_type="signal",
        workspace_id=workspace_id,
        payload={"kind": "inventory_low", "title": "Inventory low", "detail": "below threshold"},
        provenance={"source": "inventory-monitor", "secret_token": "should-not-leak"},
    )
    interpretation = graph.add_node(
        node_type="interpretation",
        workspace_id=workspace_id,
        payload={"meaning": "replenish"},
        provenance={
            "signal_node_id": signal.node_id,
            "ai_receipt_fingerprint": "fp-1",
            "ai_authority": "none",
        },
    )
    decision = graph.add_node(
        node_type="decision",
        workspace_id=workspace_id,
        payload={"decision": "replenish", "rationale": "stock below threshold"},
        provenance={"interpretation_node_id": interpretation.node_id},
    )
    recommendation = graph.add_node(
        node_type="recommendation",
        workspace_id=workspace_id,
        payload={
            "action_type": "supply_chain.replenish",
            "risk_class": "LOW",
            "confidence": 0.9,
            "uncertainty": 0.0,
            "evidence_refs": [signal.node_id],
            "autonomy_level": "L2",
        },
        provenance={"decision_node_id": decision.node_id},
    )
    action_intent = graph.add_action_intent(
        workspace_id=workspace_id,
        action_intent={"action_type": "supply_chain.replenish", "idempotency_key": "idem-1"},
        recommendation_node_id=recommendation.node_id,
        provenance={},
    )
    graph.link(signal.node_id, interpretation.node_id, relation="interprets")
    graph.link(interpretation.node_id, decision.node_id, relation="supports")
    graph.link(decision.node_id, recommendation.node_id, relation="recommends")
    repos.evidence.append_snapshot(graph.snapshot())
    return {
        "signal": signal.node_id,
        "interpretation": interpretation.node_id,
        "decision": decision.node_id,
        "recommendation": recommendation.node_id,
        "action_intent": action_intent.node_id,
    }


def _attempt_row(
    *,
    workspace_id=WS_A,
    attempt_id="attempt-1",
    state="result_persisted",
    provider="provider-a",
    model="model-a",
    payload=None,
    error_code=None,
    started_at=None,
):
    return {
        "attempt_id": attempt_id,
        "workspace_id": workspace_id,
        "run_id": "run-1",
        "stage_key": "consultation:guardian",
        "request_fingerprint": "a" * 64,
        "state": state,
        "result_payload": payload,
        "provider": provider,
        "model": model,
        "provider_request_id": "provider-request-1",
        "error_code": error_code,
        "started_at": started_at or (NOW - timedelta(minutes=5)).isoformat(),
        "result_persisted_at": (NOW - timedelta(minutes=4)).isoformat()
        if state == "result_persisted"
        else None,
    }


def _decision_row(decision_id="decision-1", workspace_id=WS_A, action_name="publish_post"):
    return {
        "id": decision_id,
        "workspace_id": workspace_id,
        "topic": "Launch",
        "decision": "approved",
        "approved": True,
        "created_at": (NOW - timedelta(minutes=2)).isoformat(),
        "action_name": action_name,
        "decision_ref": "ref-1",
    }


def _director_decision_row(decision_id="director-decision-1", workspace_id=WS_A):
    return {
        "id": decision_id,
        "workspace_id": workspace_id,
        "timestamp": (NOW - timedelta(minutes=3)).isoformat(),
        "payload": {"reason": "evidence", "api_key": "should-not-leak"},
    }


def _workforce_event(event_id="event-1", workspace_id=WS_A, event_type="agent.completed"):
    return {
        "event_id": event_id,
        "workspace_id": workspace_id,
        "event_type": event_type,
        "actor_type": "agent",
        "actor_id": "agent-1",
        "occurred_at": (NOW - timedelta(minutes=1)).isoformat(),
        "payload_json": '{"summary": "agent completed", "api_key": "should-not-leak"}',
    }


def _observation(observation_id="observation-1", workspace_id=WS_A):
    return {
        "id": observation_id,
        "workspace_id": workspace_id,
        "timestamp": (NOW - timedelta(minutes=6)).isoformat(),
        "payload": {"summary": "observed condition", "secret": "should-not-leak"},
    }


def _model(
    tmp_path,
    *,
    decision=None,
    director_decisions=None,
    workforce=None,
    observations=None,
    attempts=None,
    db=None,
    repos=None,
):
    repos = repos or _repos(tmp_path)
    database = db or _FakeDB(
        {
            "council_decisions": decision if decision is not None else [],
            "director_decisions": director_decisions if director_decisions is not None else [],
            "agent_workforce_events": workforce if workforce is not None else [],
            "director_observations": observations if observations is not None else [],
            "director_collaboration_attempt_receipts": attempts if attempts is not None else [],
        }
    )
    decision_source = SupabaseTableSource(
        database,
        "council_decisions",
        "id,topic,decision,approved,created_at,action_name,decision_ref",
        "created_at",
    )
    director_decision_source = SupabaseTableSource(
        database, "director_decisions", "id,payload,timestamp", "timestamp"
    )
    workforce_source = SupabaseTableSource(
        database,
        "agent_workforce_events",
        "event_id,event_type,actor_type,actor_id,payload_json,occurred_at",
        "occurred_at",
        id_column="event_id",
    )
    observation_source = SupabaseTableSource(
        database, "director_observations", "id,payload,timestamp", "timestamp"
    )
    attempt_source = SupabaseTableSource(
        database,
        "director_collaboration_attempt_receipts",
        "attempt_id,workspace_id,run_id,stage_key,request_fingerprint,state,result_payload,"
        "provider,model,provider_request_id,error_code,started_at,result_persisted_at,updated_at",
        "started_at",
        id_column="attempt_id",
    )
    return IntelligenceBrainReadModel(
        WS_A,
        decision_source=decision_source,
        director_decision_source=director_decision_source,
        workforce_source=workforce_source,
        observation_source=observation_source,
        attempt_source=attempt_source,
        repositories=repos,
    )


# ── workspace isolation ──────────────────────────────────────────────────


def test_empty_workspace_is_rejected():
    with pytest.raises(ValueError):
        IntelligenceBrainReadModel("")


def test_repository_reads_are_workspace_scoped(tmp_path):
    repos = _repos(tmp_path)
    _seed_evidence(repos, WS_A)
    _seed_evidence(repos, WS_B)

    assert repos.evidence.count_nodes(WS_A) == 5
    assert repos.evidence.count_nodes(WS_B) == 5
    assert all(row["workspace_id"] == WS_A for row in repos.evidence.list_nodes(WS_A, limit=50))


def test_overview_does_not_mix_workspace_records(tmp_path):
    model = _model(
        tmp_path,
        decision=[
            _decision_row(workspace_id=WS_A),
            _decision_row("decision-b", workspace_id=WS_B),
        ],
        workforce=[
            _workforce_event(workspace_id=WS_A),
            _workforce_event("event-b", workspace_id=WS_B),
        ],
        attempts=[
            _attempt_row(workspace_id=WS_A),
            _attempt_row(workspace_id=WS_B, attempt_id="attempt-b"),
        ],
    )
    overview = model.overview()
    assert overview["counts"]["council_decisions"] == 1
    assert overview["counts"]["workforce_events"] == 1
    assert overview["counts"]["provider_attempt_receipts"] == 1

    decisions = model.decisions(limit=50)
    cognition = model.cognition(limit=50)
    receipts = model.receipts(limit=50)
    assert {item["id"] for item in decisions["items"]} == {"decision-1"}
    assert {item["id"] for item in cognition["items"]} == {"event-1"}
    assert {item["receipt_id"] for item in receipts["items"]} == {"attempt-1"}


# ── provenance / freshness / unknowns ───────────────────────────────────


def test_overview_reports_observed_counts_and_freshness(tmp_path):
    repos = _repos(tmp_path)
    ids = _seed_evidence(repos)
    repos.receipts.append(
        AIReceipt(
            status="succeeded",
            provider="cloudflare_ai",
            model="model-x",
            raw_output="ok",
            structured_output={"meaning": "replenish"},
            usage=AIUsage(total_tokens=12),
            correlation_id="corr-1",
            request_fingerprint="req-1",
        ),
        workspace_id=WS_A,
    )

    model = _model(
        tmp_path,
        decision=[_decision_row()],
        director_decisions=[_director_decision_row()],
        workforce=[_workforce_event()],
        observations=[_observation()],
        attempts=[_attempt_row()],
        repos=repos,
    )
    overview = model.overview()

    assert overview["contract"] == CONTRACT
    assert overview["advisory_only"] is True
    assert overview["execution_authority"] == "none"
    for name in (
        "council_decisions",
        "director_decisions",
        "agent_workforce_events",
        "director_observations",
        "provider_attempt_receipts",
        "evidence_graph",
        "ai_receipt_journal",
    ):
        assert overview["sources"][name]["state"] == STATE_OBSERVED, name
    assert overview["counts"]["council_decisions"] == 1
    assert overview["counts"]["director_decisions"] == 1
    assert overview["counts"]["workforce_events"] == 1
    assert overview["counts"]["director_observations"] == 1
    assert overview["counts"]["provider_attempt_receipts"] == 1
    assert overview["counts"]["ai_receipts"] == 1
    assert overview["counts"]["evidence_nodes"] == {
        "signal": 1,
        "interpretation": 1,
        "decision": 1,
        "recommendation": 1,
        "action_intent": 1,
    }
    assert overview["freshness"]["state"] == "FRESH"
    assert overview["freshness"]["latest_observed_at"] is not None
    assert ids["signal"]  # seeded graph is addressable


def test_absent_sources_report_unavailable_and_unknown_counts():
    model = IntelligenceBrainReadModel(WS_A)
    overview = model.overview()

    for name in (
        "council_decisions",
        "director_decisions",
        "agent_workforce_events",
        "director_observations",
        "provider_attempt_receipts",
        "evidence_graph",
        "ai_receipt_journal",
        "decision_replay",
        "recovery_chains",
    ):
        assert overview["sources"][name]["state"] == STATE_UNAVAILABLE, name
    assert overview["counts"]["council_decisions"] is None
    assert overview["counts"]["director_decisions"] is None
    assert overview["counts"]["workforce_events"] is None
    assert overview["counts"]["director_observations"] is None
    assert overview["counts"]["provider_attempt_receipts"] is None
    assert overview["counts"]["ai_receipts"] is None
    assert all(value is None for value in overview["counts"]["evidence_nodes"].values())
    assert overview["freshness"]["state"] == "UNKNOWN"
    for unknown in (
        "governance_decisions_unavailable",
        "director_decisions_unavailable",
        "agent_workforce_events_unavailable",
        "director_observations_unavailable",
        "provider_attempt_receipts_unavailable",
        "evidence_graph_not_configured",
        "ai_receipt_journal_not_configured",
        "decision_replay_not_configured",
        "recovery_chains_not_configured",
    ):
        assert unknown in overview["unknowns"]


def test_stale_freshness_is_explicit(tmp_path, monkeypatch):
    monkeypatch.setenv("KDO_INTELLIGENCE_BRAIN_STALE_AFTER_SECONDS", "60")
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    model = _model(
        tmp_path,
        decision=[_decision_row()],
        attempts=[_attempt_row(started_at=old)],
    )
    overview = model.overview()
    assert overview["freshness"]["state"] == "STALE"
    assert overview["freshness"]["per_source"]["provider_attempt_receipts"]["state"] == "STALE"


# ── receipts truthfulness ───────────────────────────────────────────────


def test_receipts_preserve_reported_provider_fields(tmp_path):
    payload = {
        "ok": True,
        "provider": "provider-a",
        "model": "model-a",
        "finish_reason": "stop",
        "attempted": ["provider-b:model-b", "provider-a:model-a"],
        "latency_ms": 51.25,
        "usage": {"prompt_tokens": 3, "completion_tokens": 7, "total_tokens": 10, "cost": None},
        "text": "model output that must not leak",
        "data": {"api_key": "should-not-leak"},
    }
    model = _model(tmp_path, attempts=[_attempt_row(payload=payload)])
    result = model.receipts(source="director_collaboration_attempt_receipts", limit=10)

    item = result["items"][0]
    assert item["status"] == "succeeded"
    assert item["provider"] == "provider-a"
    assert item["model"] == "model-a"
    assert item["finish_reason"] == "stop"
    assert item["attempted"] == ["provider-b:model-b", "provider-a:model-a"]
    assert item["fallback_attempts"] == 1
    assert item["latency_ms"] == 51.25
    assert item["usage"]["total_tokens"] == 10
    assert item["started_at"] is not None
    assert item["completed_at"] is not None
    assert item["unknowns"] == []
    # Safe payload disclosure: model text and credentials are withheld.
    assert item["payload"]["text"].startswith("[redacted:")
    assert item["payload"]["data"]["api_key"].startswith("[redacted")


def test_receipts_mark_missing_fields_as_unknown(tmp_path):
    repos = _repos(tmp_path)
    repos.receipts.append(
        AIReceipt(
            status="failed",
            provider="provider-c",
            model="model-c",
            raw_output="",
            structured_output=None,
            usage=None,
            correlation_id="corr-c",
            request_fingerprint="req-c",
            error="provider_error",
        ),
        workspace_id=WS_A,
    )
    model = IntelligenceBrainReadModel(
        WS_A,
        attempt_source=SupabaseTableSource(
            _FakeDB(
                {
                    "director_collaboration_attempt_receipts": [
                        _attempt_row(state="outcome_unknown", payload=None, error_code="provider_dispatch_exception")
                    ]
                }
            ),
            "director_collaboration_attempt_receipts",
            "attempt_id,workspace_id,run_id,stage_key,request_fingerprint,state,result_payload,"
            "provider,model,provider_request_id,error_code,started_at,result_persisted_at,updated_at",
            "started_at",
            id_column="attempt_id",
        ),
        repositories=repos,
    )
    result = model.receipts(limit=10)
    by_source = {item["source"]: item for item in result["items"]}

    attempt = by_source["director_collaboration_attempt_receipts"]
    assert attempt["status"] == "unknown"
    assert attempt["latency_ms"] is None
    assert attempt["usage"] is None
    assert attempt["attempted"] is None
    assert set(attempt["unknowns"]) == {
        "latency_not_reported",
        "usage_not_reported",
        "fallback_attempts_not_persisted",
    }

    journal = by_source["ai_receipt_journal"]
    assert journal["status"] == "failed"
    assert journal["error_code"] == "provider_error"
    assert journal["started_at"] is None
    assert journal["latency_ms"] is None
    assert journal["fallback_attempts"] is None
    assert "timestamp_not_persisted" in journal["unknowns"]
    assert "usage_not_reported" in journal["unknowns"]


def test_receipts_filter_by_provider_and_status(tmp_path):
    success = _attempt_row(payload={"ok": True, "attempted": ["p:m"]})
    failure = _attempt_row(attempt_id="attempt-2", payload={"ok": False, "reason": "provider_error"})
    model = _model(tmp_path, attempts=[success, failure])

    failed = model.receipts(status="failed", limit=10)
    assert [item["receipt_id"] for item in failed["items"]] == ["attempt-2"]

    provider = model.receipts(provider="provider-a", limit=10)
    assert len(provider["items"]) == 2
    assert provider["page"]["total"] == 2

    unknown_provider = model.receipts(provider="provider-z", limit=10)
    assert unknown_provider["items"] == []
    assert unknown_provider["page"]["total"] == 0


# ── pagination ──────────────────────────────────────────────────────────


def test_activity_pagination_is_bounded_and_deterministic(tmp_path):
    repos = _repos(tmp_path)
    graph = IntelligenceEvidenceGraph()
    for index in range(5):
        graph.add_node(
            node_type="signal",
            workspace_id=WS_A,
            payload={"kind": f"signal-{index}"},
            provenance={"source": "test"},
            created_at=f"2026-12-0{index + 1}T00:00:00+00:00",
        )
    graph.add_node(
        node_type="signal",
        workspace_id=WS_B,
        payload={"kind": "other-workspace"},
        provenance={"source": "test"},
    )
    repos.evidence.append_snapshot(graph.snapshot())

    model = IntelligenceBrainReadModel(WS_A, repositories=repos)
    first = model.activity(kind="signal", limit=2, offset=0)
    second = model.activity(kind="signal", limit=2, offset=2)

    assert first["page"] == {"limit": 2, "offset": 0, "returned": 2, "total": 5, "has_more": True}
    assert second["page"]["has_more"] is True
    assert {item["id"] for item in first["items"]}.isdisjoint({item["id"] for item in second["items"]})
    assert all(item["kind"] == "signal" for item in first["items"] + second["items"])
    assert all(item["advisory_only"] is True for item in first["items"])

    last = model.activity(kind="signal", limit=2, offset=4)
    assert last["page"]["has_more"] is False
    assert len(last["items"]) == 1

    with pytest.raises(ValueError):
        model.activity(limit=0)
    with pytest.raises(ValueError):
        model.activity(limit=10_000)
    with pytest.raises(ValueError):
        model.activity(kind="neuron")


def test_decisions_pagination_and_filters(tmp_path):
    decisions = [
        _decision_row("d1", action_name="publish_post"),
        _decision_row("d2", action_name="publish_post"),
        _decision_row("d3", action_name="archive"),
    ]
    model = _model(tmp_path, decision=decisions)

    page = model.decisions(limit=2, offset=0)
    assert page["page"] == {"limit": 2, "offset": 0, "returned": 2, "total": 3, "has_more": True}

    filtered = model.decisions(action_name="archive", limit=10)
    assert [item["id"] for item in filtered["items"]] == ["d3"]

    approved = model.decisions(approved=True, limit=10)
    assert len(approved["items"]) == 3

    with pytest.raises(ValueError):
        model.decisions(limit=0)


def test_receipts_pagination_requires_source_for_deep_offsets(tmp_path):
    model = _model(tmp_path, attempts=[_attempt_row()])
    with pytest.raises(ValueError):
        model.receipts(limit=200, offset=1)
    page = model.receipts(
        source="director_collaboration_attempt_receipts", limit=1, offset=0
    )
    assert page["page"]["returned"] == 1


# ── redaction ───────────────────────────────────────────────────────────


def test_redaction_is_deterministic_and_bounded():
    payload = {
        "token": "abc",
        "system_prompt": "internal instruction",
        "raw_output": "model output",
        "nested": {"password": "p", "safe": "visible"},
        "long": "x" * 2_500,
        "items": list(range(100)),
    }
    redacted = redact_payload(payload)
    assert redacted["token"].startswith("[redacted")
    assert redacted["system_prompt"].startswith("[redacted")
    assert redacted["raw_output"].startswith("[redacted")
    assert redacted["nested"]["password"].startswith("[redacted")
    assert redacted["nested"]["safe"] == "visible"
    assert redacted["long"].endswith("chars]")
    assert len(redacted["items"]) == 50
    assert redact_payload(payload) == redacted


def test_decision_payload_is_redacted(tmp_path):
    model = _model(tmp_path, director_decisions=[_director_decision_row()])
    item = model.decisions(source="director_decisions", limit=1)["items"][0]
    assert item["payload"]["api_key"].startswith("[redacted")
    assert item["payload"]["reason"] == "evidence"


# ── failure behavior ────────────────────────────────────────────────────


def test_source_failure_is_unavailable_not_fabricated(tmp_path):
    model = _model(tmp_path, db=_BrokenDB())
    overview = model.overview()
    for name in (
        "council_decisions",
        "director_decisions",
        "agent_workforce_events",
        "director_observations",
        "provider_attempt_receipts",
    ):
        assert overview["sources"][name]["state"] == STATE_UNAVAILABLE, name
    assert overview["counts"]["council_decisions"] is None
    assert "governance_decisions_unavailable" in overview["unknowns"]

    receipts = model.receipts(limit=10)
    assert receipts["items"] == []
    assert receipts["source_states"]["director_collaboration_attempt_receipts"] == STATE_UNAVAILABLE


def test_empty_source_is_empty_not_unavailable(tmp_path):
    model = _model(tmp_path, decision=[], attempts=[])
    overview = model.overview()
    assert overview["sources"]["council_decisions"]["state"] == STATE_EMPTY
    assert overview["sources"]["provider_attempt_receipts"]["state"] == STATE_EMPTY


# ── evidence lineage / mind projection ─────────────────────────────────


def test_node_lineage_and_missing_node(tmp_path):
    repos = _repos(tmp_path)
    ids = _seed_evidence(repos)
    model = IntelligenceBrainReadModel(WS_A, repositories=repos)

    node = model.node(ids["action_intent"])
    assert node is not None
    assert node["item"]["kind"] == "action_intent"
    assert node["lineage_state"] == "VALID"
    assert [row["node_type"] for row in node["lineage"]["lineage"]] == [
        "signal",
        "interpretation",
        "decision",
        "recommendation",
        "action_intent",
    ]
    assert model.node("missing") is None

    with pytest.raises(Exception):
        IntelligenceBrainReadModel(WS_A).node(ids["action_intent"])


def test_mind_projection_exposes_real_rows_and_keeps_advisory_boundary(tmp_path):
    repos = _repos(tmp_path)
    _seed_evidence(repos)
    model = _model(
        tmp_path,
        decision=[_decision_row()],
        director_decisions=[_director_decision_row()],
        workforce=[_workforce_event()],
        observations=[_observation()],
        repos=repos,
    )
    mind = model.mind_projection(limit=10)

    # council + director + evidence decision node
    assert len(mind["decisions"]) == 3
    assert len(mind["proposals"]) == 1
    assert len(mind["conditions"]) == 1
    # workforce + observation + interpretation + action_intent
    assert len(mind["events"]) == 4
    for row in mind["decisions"] + mind["proposals"] + mind["conditions"] + mind["events"]:
        assert row["advisory_only"] is True
        assert row["execution_authority"] == "none"
        assert row["category"] in {"decision", "proposal", "condition", "event"}
        assert row["created_at"] is not None
    assert mind["sources"]["evidence_graph"] == STATE_OBSERVED
    assert mind["sources"]["agent_workforce_events"] == STATE_OBSERVED
    assert mind["sources"]["director_observations"] == STATE_OBSERVED


def test_cognition_projects_workforce_and_observations(tmp_path):
    model = _model(tmp_path, workforce=[_workforce_event()], observations=[_observation()])

    workforce = model.cognition(limit=10)
    item = workforce["items"][0]
    assert item["id"] == "event-1"
    assert item["event_type"] == "agent.completed"
    assert item["actor_type"] == "agent"
    assert item["occurred_at"] is not None
    assert item["payload"]["summary"] == "agent completed"
    assert item["payload"]["api_key"].startswith("[redacted")
    assert workforce["source"]["state"] == STATE_OBSERVED

    observations = model.cognition(source="director_observations", limit=10)
    observation = observations["items"][0]
    assert observation["id"] == "observation-1"
    assert observation["payload"]["secret"].startswith("[redacted")
    assert observation["payload"]["summary"] == "observed condition"

    with pytest.raises(ValueError):
        model.cognition(source="unknown")
    with pytest.raises(ValueError):
        model.cognition(source="director_observations", event_type="agent.completed")


def test_director_decision_source_is_separate_from_council(tmp_path):
    model = _model(
        tmp_path,
        decision=[_decision_row("council-1")],
        director_decisions=[_director_decision_row("director-1")],
    )
    council = model.decisions(source="council_decisions", limit=10)
    director = model.decisions(source="director_decisions", limit=10)
    assert [item["id"] for item in council["items"]] == ["council-1"]
    assert [item["id"] for item in director["items"]] == ["director-1"]
    assert director["items"][0]["payload"]["api_key"].startswith("[redacted")
    with pytest.raises(ValueError):
        model.decisions(source="director_decisions", action_name="publish_post")
    with pytest.raises(ValueError):
        model.decisions(source="unknown")


# ── strict advisory / no-dispatch boundary ─────────────────────────────


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_brain_modules_do_not_import_execution_or_governance_engines():
    root = Path(__file__).resolve().parents[1]
    forbidden = {
        "services.action_kernel",
        "services.intelligence_policy_governance",
        "services.intelligence_decision_engine",
        "services.intelligence_action_intent_admission",
        "services.intelligence_action_kernel_handoff",
        "services.director",
    }
    for relative in (
        "services/intelligence_brain_read_model.py",
        "routes/intelligence_brain_routes.py",
    ):
        imported = _imported_modules(root / relative)
        assert forbidden.isdisjoint(imported), (relative, forbidden & imported)


def test_brain_routes_are_read_only(tmp_path, monkeypatch):
    from routes.intelligence_brain_routes import router

    for route in router.routes:
        assert set(getattr(route, "methods", set())) <= {"GET", "HEAD"}

    # A governance evaluation must never run while reading the Brain.
    from services.intelligence_policy_governance import IntelligencePolicyGovernor

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("governance must not be evaluated by the Brain read path")

    monkeypatch.setattr(IntelligencePolicyGovernor, "evaluate", _forbidden)
    model = _model(tmp_path, decision=[_decision_row()], attempts=[_attempt_row(payload={"ok": True})])
    assert model.overview()["execution_authority"] == "none"
    assert model.receipts(limit=5)["advisory_only"] is True
    assert model.decisions(limit=5)["execution_authority"] == "none"
    assert model.activity(limit=5)["execution_authority"] == "none"
