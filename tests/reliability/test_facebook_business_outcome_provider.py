from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.facebook_business_outcome_provider import (
    FacebookMeasurementError,
    FacebookPostInsightsProvider,
)


class _Query:
    def __init__(self, rows, filters):
        self.rows = rows
        self.filters = filters
        self.limit_value = None

    def select(self, *_args):
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def execute(self):
        rows = [
            row for row in self.rows
            if all(row.get(key) == value for key, value in self.filters)
        ]
        return SimpleNamespace(data=rows[: self.limit_value])


class _DB:
    def __init__(self, posts):
        self.posts = posts
        self.queries = []

    def table(self, name):
        assert name == "posts"
        filters = []
        query = _Query(self.posts, filters)
        self.queries.append((filters, query))
        return query


class _Resolver:
    def __init__(self, _client):
        self.binding = SimpleNamespace(
            account=SimpleNamespace(access_token="test-token"),
            platform_account_id="page-1",
        )

    def resolve(self, **kwargs):
        assert kwargs == {
            "workspace_id": "ws-1", "brand_id": "brand-1", "platform": "facebook"
        }
        return self.binding


def _decision():
    return SimpleNamespace(
        workspace_id="ws-1",
        metadata={
            "objective_id": "objective-1",
            "platform": "facebook",
            "brand_id": "brand-1",
        },
        platform_post_id="page-1_post-9",
    )


@pytest.mark.asyncio
async def test_provider_fetches_only_workspace_bound_post_and_account(monkeypatch):
    import core.decision_gate as gate_module
    import services.facebook_business_outcome_provider as provider_module

    monkeypatch.setattr(gate_module.decision_gate, "get", lambda _id, fresh=False: _decision())
    monkeypatch.setattr(provider_module, "TenantSocialAccountResolver", _Resolver)
    monkeypatch.setattr(
        provider_module.requests, "get",
        lambda *_a, **_k: SimpleNamespace(
            status_code=200,
            json=lambda: {"data": [{"name": "post_media_view", "values": [{"value": 321, "end_time": datetime.now(timezone.utc).isoformat()}]}]},
        ),
    )
    db = _DB([
        {
            "id": "post-1", "workspace_id": "ws-1", "brand_id": "brand-1",
            "platform": "facebook", "platform_post_id": "page-1_post-9",
        },
        {
            "id": "foreign", "workspace_id": "ws-2", "brand_id": "brand-1",
            "platform": "facebook", "platform_post_id": "page-1_post-9",
        },
    ])
    provider = FacebookPostInsightsProvider(supabase_client=db)
    result = await provider.fetch_measurement(
        workspace_id="ws-1", decision_id="decision-1",
        objective_id="objective-1", metric="facebook_post_media_views",
        since=datetime.now(timezone.utc) - timedelta(hours=1),
    )

    assert result["value"] == 321
    assert result["provider"] == "facebook_graph_post_insights"
    assert result["measurement_scope"] == "lifetime_snapshot"
    assert result["workspace_id"] == "ws-1"
    assert result["evidence_ref"].startswith("facebook-insights:page-1_post-9:")
    assert ("workspace_id", "ws-1") in db.queries[0][0]
    assert ("brand_id", "brand-1") in db.queries[0][0]
    assert ("platform_post_id", "page-1_post-9") in db.queries[0][0]


@pytest.mark.asyncio
async def test_provider_rejects_cross_workspace_decision(monkeypatch):
    import core.decision_gate as gate_module

    monkeypatch.setattr(
        gate_module.decision_gate, "get",
        lambda _id, fresh=False: SimpleNamespace(workspace_id="ws-other", metadata={}),
    )
    provider = FacebookPostInsightsProvider(supabase_client=_DB([]))
    with pytest.raises(FacebookMeasurementError, match="governed_decision_workspace_mismatch"):
        await provider.fetch_measurement(
            workspace_id="ws-1", decision_id="decision-1",
            objective_id="objective-1", metric="facebook_post_media_views",
            since=datetime.now(timezone.utc) - timedelta(hours=1),
        )


@pytest.mark.asyncio
async def test_provider_rejects_unbound_or_unsupported_metric(monkeypatch):
    import core.decision_gate as gate_module

    monkeypatch.setattr(gate_module.decision_gate, "get", lambda _id, fresh=False: _decision())
    provider = FacebookPostInsightsProvider(supabase_client=_DB([]))
    with pytest.raises(FacebookMeasurementError, match="facebook_metric_not_supported"):
        await provider.fetch_measurement(
            workspace_id="ws-1", decision_id="decision-1",
            objective_id="objective-1", metric="revenue",
            since=datetime.now(timezone.utc) - timedelta(hours=1),
        )


@pytest.mark.asyncio
async def test_provider_rejects_ambiguous_post(monkeypatch):
    import core.decision_gate as gate_module
    import services.facebook_business_outcome_provider as provider_module

    monkeypatch.setattr(gate_module.decision_gate, "get", lambda _id, fresh=False: _decision())
    monkeypatch.setattr(provider_module, "TenantSocialAccountResolver", _Resolver)
    post = {
        "id": "post-1", "workspace_id": "ws-1", "brand_id": "brand-1",
        "platform": "facebook", "platform_post_id": "page-1_post-9",
    }
    provider = FacebookPostInsightsProvider(supabase_client=_DB([post, post]))
    with pytest.raises(FacebookMeasurementError, match="ambiguous_published_post"):
        await provider.fetch_measurement(
            workspace_id="ws-1", decision_id="decision-1",
            objective_id="objective-1", metric="facebook_post_media_views",
            since=datetime.now(timezone.utc) - timedelta(hours=1),
        )


@pytest.mark.asyncio
async def test_provider_rejects_metric_without_authoritative_source_timestamp(monkeypatch):
    import core.decision_gate as gate_module
    import services.facebook_business_outcome_provider as provider_module

    monkeypatch.setattr(gate_module.decision_gate, "get", lambda _id, fresh=False: _decision())
    monkeypatch.setattr(provider_module, "TenantSocialAccountResolver", _Resolver)
    monkeypatch.setattr(
        provider_module.requests, "get",
        lambda *_a, **_k: SimpleNamespace(
            status_code=200,
            json=lambda: {"data": [{"name": "post_media_view", "values": [{"value": 321}]}]},
        ),
    )
    db = _DB([{
        "id": "post-1", "workspace_id": "ws-1", "brand_id": "brand-1",
        "platform": "facebook", "platform_post_id": "page-1_post-9",
    }])
    provider = FacebookPostInsightsProvider(supabase_client=db)
    with pytest.raises(FacebookMeasurementError, match="facebook_graph_metric_timestamp_missing"):
        await provider.fetch_measurement(
            workspace_id="ws-1", decision_id="decision-1",
            objective_id="objective-1", metric="facebook_post_media_views",
            since=datetime.now(timezone.utc) - timedelta(days=2),
        )
