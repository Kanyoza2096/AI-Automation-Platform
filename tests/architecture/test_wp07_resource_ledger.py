"""WP-07 durable resource ledger tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.director.resource_controller import (
    ResourceController,
    ResourceControllerError,
)
from services.director.resource_governor import (
    ResourceGovernor,
    ResourceGovernorError,
    ResourceLimits,
    ResourceRequest,
    SqliteResourceLedger,
)


NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def _governor(path: str = ":memory:", **limits):
    values = {
        "workspace_id": "ws-1",
        "max_tokens": 1000,
        "max_provider_calls": 10,
        "max_cost_usd": 1.0,
        "max_concurrent_tasks": 2,
        "window_seconds": 3600,
        "max_requests_per_minute": 60,
    }
    values.update(limits)
    governor = ResourceGovernor(SqliteResourceLedger(path))
    governor.configure(ResourceLimits(**values))
    return governor


def _request(**overrides):
    values = {
        "request_id": "req-1",
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "task_id": "task-1",
        "tokens": 100,
        "provider_calls": 1,
        "cost_usd": 0.1,
        "concurrency": 1,
    }
    values.update(overrides)
    return ResourceRequest(**values)


def test_budgets_survive_process_restart(tmp_path):
    path = str(tmp_path / "resources.db")
    first = _governor(path)
    assert first.reserve(_request(tokens=400), now=NOW).allowed is True
    first.ledger.close()

    second = ResourceGovernor(
        SqliteResourceLedger(path), require_durable=True
    )
    denied = second.reserve(
        _request(request_id="req-2", tokens=700), now=NOW
    )

    assert denied.allowed is False
    assert denied.reason == "resource_token_budget_exceeded"


def test_rate_window_is_independent_of_budget_window():
    governor = _governor(max_requests_per_minute=1)
    first = governor.reserve(_request(), now=NOW)
    blocked = governor.reserve(
        _request(request_id="req-2"), now=NOW + timedelta(seconds=30)
    )
    after_minute = governor.reserve(
        _request(request_id="req-3"), now=NOW + timedelta(seconds=61)
    )

    assert first.allowed is True
    assert blocked.allowed is False
    assert blocked.reason == "resource_rate_limited"
    assert blocked.retry_after_seconds == 30
    assert after_minute.allowed is True


def test_budget_window_rollover_does_not_reset_rate_window_early():
    governor = _governor(max_requests_per_minute=1, window_seconds=60)
    governor.reserve(_request(), now=NOW)
    governor.reserve(_request(request_id="req-2"), now=NOW + timedelta(seconds=61))

    blocked = governor.reserve(
        _request(request_id="req-3"), now=NOW + timedelta(seconds=90)
    )

    assert blocked.allowed is False
    assert blocked.reason == "resource_rate_limited"


def test_expired_reservation_frees_concurrency():
    governor = _governor(max_concurrent_tasks=1)
    first = governor.reserve(
        _request(), now=NOW, reservation_ttl_seconds=30
    )
    blocked = governor.reserve(
        _request(request_id="req-2"),
        now=NOW + timedelta(seconds=10),
        reservation_ttl_seconds=30,
    )
    after_expiry = governor.reserve(
        _request(request_id="req-3"),
        now=NOW + timedelta(seconds=31),
        reservation_ttl_seconds=30,
    )

    assert first.allowed is True
    assert blocked.allowed is False
    assert blocked.reason == "resource_concurrency_exceeded"
    assert after_expiry.allowed is True


def test_release_frees_concurrency_and_is_idempotent_only_once():
    governor = _governor(max_concurrent_tasks=1)
    governor.reserve(_request(), now=NOW)
    governor.release("req-1", now=NOW + timedelta(seconds=5))

    allowed = governor.reserve(
        _request(request_id="req-2"),
        now=NOW + timedelta(seconds=6),
    )
    with pytest.raises(ResourceGovernorError, match="resource_reservation_released"):
        governor.release("req-1", now=NOW + timedelta(seconds=7))

    assert allowed.allowed is True


def test_workspace_budgets_and_rate_windows_are_isolated():
    governor = _governor(max_requests_per_minute=1)
    governor.configure(
        ResourceLimits(
            workspace_id="ws-2",
            max_tokens=1000,
            max_provider_calls=10,
            max_cost_usd=1.0,
            max_concurrent_tasks=2,
            max_requests_per_minute=1,
        )
    )
    governor.reserve(_request(tokens=1000), now=NOW)
    blocked = governor.reserve(_request(request_id="req-2"), now=NOW)
    other = governor.reserve(
        _request(request_id="req-3", workspace_id="ws-2", tokens=1000), now=NOW
    )

    assert blocked.reason == "resource_rate_limited"
    assert other.allowed is True
    assert other.remaining_tokens == 0


def test_durable_requirement_fails_closed():
    with pytest.raises(ResourceGovernorError, match="resource_ledger_not_durable"):
        ResourceGovernor(SqliteResourceLedger(":memory:"), require_durable=True)
    with pytest.raises(ResourceControllerError, match="resource_ledger_not_durable"):
        ResourceController(require_durable=True)


def test_controller_leases_survive_restart(tmp_path):
    path = str(tmp_path / "leases.db")
    first_ledger = SqliteResourceLedger(path)
    first = ResourceController(
        lease_ttl_seconds=60,
        governor=ResourceGovernor(first_ledger, require_durable=True),
        now=lambda: NOW,
    )
    first.configure(
        ResourceLimits(
            workspace_id="ws-1",
            max_tokens=1000,
            max_provider_calls=10,
            max_cost_usd=1.0,
            max_concurrent_tasks=2,
        )
    )
    admission = first.admit(
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        tokens=100,
        provider_calls=1,
        cost_usd=0.1,
    )
    assert admission.allowed is True
    lease_id = admission.lease.lease_id
    first_ledger.close()

    second = ResourceController(
        lease_ttl_seconds=60,
        governor=ResourceGovernor(
            SqliteResourceLedger(path), require_durable=True
        ),
        now=lambda: NOW + timedelta(seconds=5),
    )
    lease = second.validate(lease_id)

    assert lease.workspace_id == "ws-1"
    assert lease.mission_id == "mission-1"
    assert lease.task_id == "task-1"
    assert lease.tokens == 100
