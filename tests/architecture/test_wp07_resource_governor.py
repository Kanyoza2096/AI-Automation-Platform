"""WP-14 resource governor tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.director.resource_governor import (
    ResourceGovernor,
    ResourceGovernorError,
    ResourceLimits,
    ResourceRequest,
)


NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def _governor(**overrides):
    values = {
        "workspace_id": "ws-1",
        "max_tokens": 1000,
        "max_provider_calls": 10,
        "max_cost_usd": 1.0,
        "max_concurrent_tasks": 2,
        "window_seconds": 3600,
        "max_requests_per_minute": 5,
    }
    values.update(overrides)
    governor = ResourceGovernor()
    governor.configure(ResourceLimits(**values))
    return governor


def _request(**overrides):
    values = {
        "request_id": "req-1",
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "tokens": 100,
        "provider_calls": 1,
        "cost_usd": 0.1,
        "concurrency": 1,
    }
    values.update(overrides)
    return ResourceRequest(**values)


def test_unconfigured_workspace_is_denied():
    with pytest.raises(ResourceGovernorError, match="resource_workspace_not_configured"):
        ResourceGovernor().reserve(_request())


def test_reservation_within_budget_is_allowed():
    governor = _governor()
    decision = governor.reserve(_request(), now=NOW)

    assert decision.allowed is True
    assert decision.remaining_tokens == 900
    assert decision.remaining_provider_calls == 9
    assert decision.to_dict()["execution_authority_granted"] is False


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"tokens": 1001}, "resource_token_budget_exceeded"),
        ({"provider_calls": 11}, "resource_provider_budget_exceeded"),
        ({"cost_usd": 1.1}, "resource_cost_budget_exceeded"),
        ({"concurrency": 3}, "resource_concurrency_exceeded"),
    ],
)
def test_budget_dimensions_are_enforced(overrides, reason):
    governor = _governor()

    decision = governor.reserve(_request(**overrides), now=NOW)

    assert decision.allowed is False
    assert decision.reason == reason


def test_rate_limit_is_enforced():
    governor = _governor(max_requests_per_minute=1)
    first = governor.reserve(_request(), now=NOW)
    second = governor.reserve(_request(request_id="req-2"), now=NOW)

    assert first.allowed is True
    assert second.allowed is False
    assert second.reason == "resource_rate_limited"
    assert second.retry_after_seconds == 60


def test_window_rollover_restores_budget():
    governor = _governor()
    governor.reserve(_request(tokens=1000), now=NOW)
    after = governor.reserve(_request(request_id="req-2"), now=NOW + timedelta(hours=2))

    assert after.allowed is True
    assert after.remaining_tokens == 900


def test_release_frees_concurrency_only():
    governor = _governor()
    first = governor.reserve(_request(), now=NOW)
    blocked = governor.reserve(_request(request_id="req-2", concurrency=2), now=NOW)
    governor.release("req-1")
    allowed = governor.reserve(_request(request_id="req-3", concurrency=2), now=NOW)

    assert first.allowed is True
    assert blocked.allowed is False
    assert allowed.allowed is True


def test_release_unknown_reservation_is_rejected():
    governor = _governor()

    with pytest.raises(ResourceGovernorError, match="resource_reservation_not_found"):
        governor.release("missing")


def test_workspaces_are_isolated():
    governor = _governor()
    governor.configure(
        ResourceLimits(
            workspace_id="ws-2",
            max_tokens=1000,
            max_provider_calls=10,
            max_cost_usd=1.0,
            max_concurrent_tasks=2,
        )
    )
    governor.reserve(_request(tokens=1000), now=NOW)
    other = governor.reserve(_request(request_id="req-2", workspace_id="ws-2"), now=NOW)

    assert other.allowed is True
    assert other.remaining_tokens == 900
