"""Contract tests for the operational-attention surface."""
from datetime import datetime, timedelta, timezone

import pytest

from services.director_recommendation_contract import (
    DIRECTOR_RECOMMENDATION_CONTRACT,
    EXECUTION_SEMANTICS,
    DirectorRecommendationV1,
    RecommendationConfidence,
    RecommendationContractError,
    RecommendationFreshness,
    RecommendationImpact,
    RecommendationProvenance,
    SuggestedNextStep,
    from_legacy_recommendation,
)
from services.operational_attention_contracts import (
    ActionPermissions,
    AttentionItem,
    AttentionSourceRef,
    CursorError,
    EvidenceRef,
    FreshnessState,
    LifecycleApplicability,
    SourceHealth,
    SourceStatus,
    TenantScope,
    compute_freshness,
    decode_cursor,
    encode_cursor,
    paginate_items,
    stable_item_id,
)


def _item(item_id: str, severity: str, observed_at: str | None, workspace: str = "ws-1") -> AttentionItem:
    return AttentionItem(
        item_id=item_id,
        workspace_id=workspace,
        tenant_scope=TenantScope.WORKSPACE.value,
        kind="command_execution",
        severity=severity,
        status="pending",
        lifecycle_applicability=LifecycleApplicability.MONITORING.value,
        title="t",
        summary="s",
        source=AttentionSourceRef("action_outbox", "governed_action_outbox", "action_outbox", item_id, observed_at),
        evidence=(EvidenceRef("action_outbox", item_id, "sha256:x", observed_at),),
        freshness=compute_freshness(observed_at, 300),
        action_permissions=ActionPermissions("operator", None, False, False),
        advisory_only=False,
    )


def test_stable_item_id_is_deterministic_and_source_scoped():
    first = stable_item_id("command_execution", "action_outbox", "i1")
    second = stable_item_id("command_execution", "action_outbox", "i1")
    other = stable_item_id("command_execution", "action_outbox", "i2")
    assert first == second
    assert first != other
    assert first.startswith("oa:command_execution:")


def test_item_never_grants_action_authority():
    item = _item("i1", "high", datetime.now(timezone.utc).isoformat())
    payload = item.as_dict()
    assert payload["actionAuthorityGranted"] is False
    assert payload["actionPermissions"]["actionAuthorityGranted"] is False
    assert payload["fingerprint"]


def test_freshness_transitions():
    now = datetime.now(timezone.utc)
    fresh = compute_freshness(now.isoformat(), 300, now=now)
    aging = compute_freshness((now - timedelta(seconds=200)).isoformat(), 300, now=now)
    stale = compute_freshness((now - timedelta(seconds=600)).isoformat(), 300, now=now)
    unknown = compute_freshness(None, 300, now=now)
    assert fresh.state == FreshnessState.FRESH.value
    assert aging.state == FreshnessState.AGING.value
    assert stale.state == FreshnessState.STALE.value
    assert unknown.state == FreshnessState.UNKNOWN.value


def test_cursor_is_workspace_bound_and_tamper_evident():
    cursor = encode_cursor({"after": [0.0, 0.0, "x"]}, "ws-1")
    assert decode_cursor(cursor, "ws-1")["after"] == [0.0, 0.0, "x"]
    with pytest.raises(CursorError):
        decode_cursor(cursor, "ws-2")
    tampered = cursor[:-2] + ("AA" if not cursor.endswith("AA") else "BB")
    with pytest.raises(CursorError):
        decode_cursor(tampered, "ws-1")


def test_pagination_is_bounded_and_stable():
    now = datetime.now(timezone.utc).isoformat()
    items = [_item(f"i{index}", "high", now) for index in range(7)]
    first, cursor, has_more = paginate_items(items, workspace_id="ws-1", limit=3)
    assert len(first) == 3
    assert has_more is True
    assert cursor
    second, cursor2, has_more2 = paginate_items(items, workspace_id="ws-1", limit=3, cursor=cursor)
    assert len(second) == 3
    assert not ({item.item_id for item in first} & {item.item_id for item in second})
    third, cursor3, has_more3 = paginate_items(items, workspace_id="ws-1", limit=3, cursor=cursor2)
    assert len(third) == 1
    assert has_more3 is False
    assert cursor3 is None


def test_source_health_reports_unavailability():
    health = SourceHealth(
        source="action_outbox",
        status=SourceStatus.UNAVAILABLE.value,
        record_count=0,
        observed_at=None,
        tenant_scope=TenantScope.WORKSPACE.value,
        error="action_outbox:ConnectionError",
    )
    payload = health.as_dict()
    assert payload["status"] == "UNAVAILABLE"
    assert payload["error"].startswith("action_outbox")


def _recommendation(**overrides):
    defaults = dict(
        recommendation_id="rec-1",
        workspace_id="ws-1",
        domain="growth",
        title="Advisory",
        rationale="Evidence says so",
        confidence=RecommendationConfidence(score=0.8, band="HIGH"),
        impact=RecommendationImpact(level="high", direction="increase", expected_impact=0.4),
        suggested_next_step=SuggestedNextStep("content.publish", "Review and submit a governed action"),
        evidence=(EvidenceRef("metrics", "m-1", "sha256:abc", None),),
        provenance=RecommendationProvenance("kdo", "advisory", "ADVISORY", None),
        freshness=RecommendationFreshness(None, None, 3600, FreshnessState.FRESH.value),
    )
    defaults.update(overrides)
    return DirectorRecommendationV1(**defaults)


def test_recommendation_contract_is_advisory_only():
    recommendation = _recommendation()
    recommendation.validate()
    payload = recommendation.as_dict()
    assert payload["contractVersion"] == DIRECTOR_RECOMMENDATION_CONTRACT
    assert payload["advisoryOnly"] is True
    assert payload["actionAuthorityGranted"] is False
    assert payload["executionSemantics"] == EXECUTION_SEMANTICS
    assert all(value is False for value in payload["executionSemantics"].values())
    assert payload["suggestedNextStep"]["requiresGovernance"] is True


def test_recommendation_expiry_uses_supplied_now():
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    recommendation = _recommendation(
        freshness=RecommendationFreshness(
            now.isoformat(),
            (now + timedelta(seconds=30)).isoformat(),
            30,
            FreshnessState.FRESH.value,
        )
    )
    assert recommendation.is_expired_at(now) is False
    assert recommendation.is_expired_at(now + timedelta(seconds=31)) is True


def test_recommendation_rejects_execution_authority():
    recommendation = _recommendation(execution_semantics={"canExecute": True})
    with pytest.raises(RecommendationContractError):
        recommendation.validate()


def test_recommendation_rejects_non_advisory_flag():
    recommendation = _recommendation(advisory_only=False)
    with pytest.raises(RecommendationContractError):
        recommendation.validate()


def test_recommendation_exposes_no_execution_methods():
    forbidden = {"approve", "admit", "dispatch", "execute", "enqueue", "run"}
    exposed = {name for name in dir(DirectorRecommendationV1) if not name.startswith("_")}
    assert not (exposed & forbidden)


def test_recommendation_expiry_is_explicit():
    now = datetime.now(timezone.utc)
    recommendation = _recommendation(
        freshness=RecommendationFreshness(
            generated_at=(now - timedelta(hours=2)).isoformat(),
            expires_at=(now - timedelta(hours=1)).isoformat(),
            ttl_seconds=3600,
            state="EXPIRED",
        )
    )
    assert recommendation.is_expired is True


def test_legacy_adapter_preserves_evidence_and_advisory_semantics():
    now = datetime.now(timezone.utc)
    row = {
        "recommendation_id": "legacy-1",
        "workspace_id": "ws-1",
        "domain": "operations",
        "title": "Reduce backlog",
        "rationale": "Queue is growing",
        "confidence": "MEDIUM",
        "expected_impact": 0.3,
        "risk": "high",
        "capability": "ops.review",
        "state": "ADVISORY",
        "evidence": [{"source": "metrics", "referenceId": "m-1"}],
        "created_at": (now - timedelta(minutes=5)).isoformat(),
        "updated_at": (now - timedelta(minutes=5)).isoformat(),
    }
    recommendation = from_legacy_recommendation(row, workspace_id="ws-1", now=now)
    payload = recommendation.as_dict()
    assert payload["contractVersion"] == DIRECTOR_RECOMMENDATION_CONTRACT
    assert payload["evidence"][0]["referenceId"] == "m-1"
    assert payload["confidence"]["band"] == "MEDIUM"
    assert payload["impact"]["level"] == "high"
    assert payload["suggestedNextStep"]["requiresGovernance"] is True
    assert payload["advisoryOnly"] is True
    assert all(value is False for value in payload["executionSemantics"].values())


def test_legacy_adapter_rejects_cross_workspace_rows():
    with pytest.raises(RecommendationContractError):
        from_legacy_recommendation({"workspace_id": "ws-2", "title": "x"}, workspace_id="ws-1")
