"""Read-model tests for the operational-attention surface."""
from datetime import datetime, timedelta, timezone

import pytest

from services.operational_attention import OperationalAttentionReadModel
from services.operational_attention_contracts import (
    AttentionKind,
    FreshnessState,
    SourceHealth,
    SourceStatus,
    TenantScope,
)
from services.operational_attention_sources import ResolvedSources


NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)


def _health(source: str, count: int, status: str = SourceStatus.LIVE.value, scope: str = TenantScope.WORKSPACE.value):
    return SourceHealth(source, status, count, NOW.isoformat(), scope, None)


def sample_sources(workspace: str = "ws-1") -> ResolvedSources:
    return ResolvedSources(
        workspace_id=workspace,
        decisions=[
            {
                "decision_id": "d1",
                "workspace_id": workspace,
                "action_name": "publish_post",
                "approved": False,
                "risk_level": "high",
                "reason": "needs review",
                "created_at": (NOW - timedelta(seconds=30)).isoformat(),
            }
        ],
        action_outbox=[
            {
                "intent_id": "i1",
                "workspace_id": workspace,
                "action_type": "publish_post",
                "risk_level": "high",
                "decision_id": "d1",
                "status": "pending",
                "created_at": (NOW - timedelta(seconds=30)).isoformat(),
                "updated_at": (NOW - timedelta(seconds=10)).isoformat(),
            },
            {
                "intent_id": "i2",
                "workspace_id": workspace,
                "action_type": "send_email",
                "risk_level": "medium",
                "decision_id": "d2",
                "status": "reconciliation_required",
                "error": "provider ambiguous",
                "created_at": (NOW - timedelta(seconds=900)).isoformat(),
                "updated_at": (NOW - timedelta(seconds=800)).isoformat(),
            },
        ],
        director_tasks=[
            {
                "id": "t1",
                "workspace_id": workspace,
                "status": "approval_required",
                "payload": {"capability": "launch_campaign", "mission_id": "m1", "risk": "high"},
                "created_at": (NOW - timedelta(seconds=100)).isoformat(),
                "updated_at": (NOW - timedelta(seconds=100)).isoformat(),
            }
        ],
        director_alerts=[{"id": "a1", "level": "critical", "message": "engine down", "timestamp": NOW.isoformat()}],
        meta_incidents=[
            {"id": "mi1", "title": "DB outage", "severity": "critical", "status": "open", "created_at": NOW.isoformat()}
        ],
        security_incidents=[
            {
                "id": "si1",
                "title": "unauthorized access",
                "severity": "high",
                "status": "open",
                "created_at": NOW.isoformat(),
            }
        ],
        security_alerts=[],
        security_findings=[],
        situation_sections={
            "governance": {"state": "UNKNOWN", "dataClass": "UNAVAILABLE", "authoritySource": "governance"}
        },
        recommendations=[
            {
                "recommendation_id": "r1",
                "workspace_id": workspace,
                "domain": "growth",
                "title": "Try reels",
                "rationale": "engagement up",
                "confidence": "HIGH",
                "expected_impact": 0.4,
                "risk": "medium",
                "capability": "content.reels",
                "state": "ADVISORY",
                "evidence": [{"source": "metrics", "referenceId": "m-1"}],
                "created_at": (NOW - timedelta(minutes=5)).isoformat(),
                "updated_at": (NOW - timedelta(minutes=5)).isoformat(),
            }
        ],
        health=[
            _health("governed_decisions", 1),
            _health("action_outbox", 2),
            _health("director_tasks", 1),
            _health("director_alerts", 1, scope=TenantScope.PLATFORM.value),
            _health("meta_incidents", 1, scope=TenantScope.PLATFORM.value),
            _health("security_incidents", 1),
            _health("security_alerts", 0),
            _health("security_findings", 0),
            _health("situation_evidence", 1),
            _health("director_recommendations", 1),
        ],
    )


def test_aggregates_all_authoritative_sources():
    payload = OperationalAttentionReadModel("ws-1", caller_role="operator", now=NOW).build(sample_sources())
    kinds = {item["kind"] for item in payload["items"]}
    assert {
        AttentionKind.COMMAND_APPROVAL.value,
        AttentionKind.COMMAND_EXECUTION.value,
        AttentionKind.OUTBOX_RECONCILIATION.value,
        AttentionKind.DIRECTOR_TASK.value,
        AttentionKind.DIRECTOR_ALERT.value,
        AttentionKind.META_INCIDENT.value,
        AttentionKind.GUARDIAN_SECURITY_ISSUE.value,
        AttentionKind.SITUATION_EVIDENCE_GAP.value,
        AttentionKind.DIRECTOR_RECOMMENDATION.value,
    }.issubset(kinds)
    assert payload["state"] == "LIVE"
    assert payload["authority"]["readOnly"] is True
    assert payload["authority"]["actionAuthorityGranted"] is False


def test_every_item_carries_provenance_evidence_and_freshness():
    payload = OperationalAttentionReadModel("ws-1", caller_role="operator", now=NOW).build(sample_sources())
    for item in payload["items"]:
        assert item["source"]["referenceId"]
        assert item["source"]["referenceTable"]
        assert item["evidence"] and item["evidence"][0]["fingerprint"].startswith("sha256:")
        assert item["freshness"]["ttlSeconds"] > 0
        assert item["actionAuthorityGranted"] is False


def test_empty_sources_do_not_fabricate_records():
    payload = OperationalAttentionReadModel("ws-1", now=NOW).build(ResolvedSources(workspace_id="ws-1"))
    assert payload["items"] == []
    assert payload["decisionQueue"] == []
    assert payload["recommendations"] == []
    assert payload["state"] == "UNKNOWN"


def test_unavailable_sources_are_reported_not_replaced():
    sources = ResolvedSources(
        workspace_id="ws-1",
        health=[
            _health("action_outbox", 0, status=SourceStatus.UNAVAILABLE.value),
            _health("director_tasks", 0, status=SourceStatus.UNAVAILABLE.value),
        ],
    )
    payload = OperationalAttentionReadModel("ws-1", now=NOW).build(sources)
    assert payload["state"] == "UNKNOWN"
    assert all(source["status"] == "UNAVAILABLE" for source in payload["sources"])
    assert payload["items"] == []


def test_partial_source_failure_degrades_state():
    sources = sample_sources()
    sources.health = [
        _health("action_outbox", 2),
        _health("director_tasks", 0, status=SourceStatus.UNAVAILABLE.value),
    ]
    payload = OperationalAttentionReadModel("ws-1", now=NOW).build(sources)
    assert payload["state"] == "DEGRADED"


def test_workspace_mismatch_is_rejected():
    with pytest.raises(PermissionError):
        OperationalAttentionReadModel("ws-1", now=NOW).build(sample_sources(workspace="ws-2"))


def test_same_source_record_is_not_duplicated():
    sources = sample_sources()
    sources.decisions.append(dict(sources.decisions[0]))
    payload = OperationalAttentionReadModel("ws-1", now=NOW).build(sources)
    approvals = [item for item in payload["items"] if item["kind"] == AttentionKind.COMMAND_APPROVAL.value]
    assert len(approvals) == 1


def test_decision_queue_references_authoritative_ids_without_new_authority():
    payload = OperationalAttentionReadModel(
        "ws-1", caller_role="operator", now=NOW
    ).build_decision_queue(sample_sources())
    assert payload["authority"]["secondApprovalAuthorityCreated"] is False
    assert payload["authority"]["actionAuthorityGranted"] is False
    identifiers = {(entry["authoritativeTable"], entry["authoritativeId"]) for entry in payload["entries"]}
    assert ("decisions", "d1") in identifiers
    assert ("director_tasks", "t1") in identifiers
    for entry in payload["entries"]:
        assert entry["governedEndpoint"]
        assert entry["secondApprovalAuthorityCreated"] is False


def test_terminal_unapproved_decision_is_not_pending_approval():
    sources = sample_sources()
    sources.decisions.append(
        {
            "decision_id": "d-closed",
            "workspace_id": "ws-1",
            "action_name": "closed_action",
            "approved": False,
            "outcome": "rejected",
            "risk_level": "high",
            "created_at": (NOW - timedelta(seconds=20)).isoformat(),
        }
    )
    model = OperationalAttentionReadModel("ws-1", caller_role="operator", now=NOW)
    payload = model.build(sources)
    assert all(item["source"]["referenceId"] != "d-closed" for item in payload["items"])
    assert all(entry["authoritativeId"] != "d-closed" for entry in payload["decisionQueue"])


def test_decision_queue_does_not_infer_approval_from_pending_outbox():
    sources = sample_sources()
    sources.action_outbox.append(
        {
            "intent_id": "i3",
            "workspace_id": "ws-1",
            "action_type": "unclassified",
            "status": "pending",
            "risk_level": "low",
            "created_at": (NOW - timedelta(seconds=10)).isoformat(),
        }
    )
    payload = OperationalAttentionReadModel("ws-1", caller_role="operator", now=NOW).build_decision_queue(sources)
    authoritative_ids = {entry["authoritativeId"] for entry in payload["entries"]}
    assert "i3" not in authoritative_ids


def test_stale_source_is_marked_stale():
    payload = OperationalAttentionReadModel("ws-1", now=NOW).build(sample_sources())
    reconciliation = [
        item for item in payload["items"] if item["kind"] == AttentionKind.OUTBOX_RECONCILIATION.value
    ]
    assert reconciliation
    assert reconciliation[0]["freshness"]["state"] == FreshnessState.STALE.value


def test_recommendation_items_are_advisory_only():
    payload = OperationalAttentionReadModel("ws-1", now=NOW).build(sample_sources())
    recommendations = [
        item for item in payload["items"] if item["kind"] == AttentionKind.DIRECTOR_RECOMMENDATION.value
    ]
    assert recommendations
    assert recommendations[0]["advisoryOnly"] is True
    assert recommendations[0]["actionPermissions"]["advisoryOnly"] is True
    assert recommendations[0]["metadata"]["suggestedNextStep"]["requiresGovernance"] is True


def test_recommendation_collection_enforces_execution_semantics():
    payload = OperationalAttentionReadModel("ws-1", now=NOW).build_recommendations(sample_sources())
    assert payload["authority"]["advisoryOnly"] is True
    for recommendation in payload["recommendations"]:
        assert recommendation["advisoryOnly"] is True
        assert all(value is False for value in recommendation["executionSemantics"].values())


def test_filtering_and_bounded_pagination():
    model = OperationalAttentionReadModel("ws-1", caller_role="operator", now=NOW)
    filtered = model.build_page(
        sample_sources(),
        limit=2,
        kinds=[AttentionKind.COMMAND_APPROVAL.value, AttentionKind.DIRECTOR_TASK.value],
    )
    assert filtered["pagination"]["limit"] == 2
    assert filtered["pagination"]["returned"] <= 2
    assert all(
        item["kind"] in {AttentionKind.COMMAND_APPROVAL.value, AttentionKind.DIRECTOR_TASK.value}
        for item in filtered["items"]
    )


def test_pagination_cursor_walks_the_full_result_set():
    model = OperationalAttentionReadModel("ws-1", caller_role="operator", now=NOW)
    first = model.build_page(sample_sources(), limit=3)
    assert first["pagination"]["hasMore"] is True
    second = model.build_page(sample_sources(), limit=3, cursor=first["pagination"]["nextCursor"])
    first_ids = {item["itemId"] for item in first["items"]}
    second_ids = {item["itemId"] for item in second["items"]}
    assert not (first_ids & second_ids)


def test_severity_ordering_puts_critical_first():
    payload = OperationalAttentionReadModel(
        "ws-1", caller_role="operator", now=NOW
    ).build_page(sample_sources(), limit=50)
    severities = [item["severity"] for item in payload["items"]]
    rank = {"critical": 4, "high": 3, "medium": 2, "low": 1, "info": 0}
    assert severities == sorted(severities, key=lambda value: -rank[value])


def test_unlinked_decision_has_no_governed_approval_endpoint():
    sources = sample_sources()
    sources.decisions.append(
        {
            "decision_id": "d3",
            "workspace_id": "ws-1",
            "action_name": "archive_record",
            "approved": False,
            "risk_level": "low",
            "created_at": (NOW - timedelta(seconds=5)).isoformat(),
        }
    )
    model = OperationalAttentionReadModel("ws-1", caller_role="operator", now=NOW)
    item = next(i for i in model.items(sources) if i.source.reference_id == "d3")
    assert item.action_permissions.governed_endpoint is None
    assert item.metadata["readEndpoint"] == "/api/v1/decisions/d3"

    entry = next(e for e in model.decision_queue(sources) if e.authoritative_id == "d3")
    assert entry.governed_endpoint is None
    assert entry.metadata["readEndpoint"] == "/api/v1/decisions/d3"
