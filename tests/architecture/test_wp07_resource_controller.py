"""WP-07 unified resource and model-routing controller tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.director.resource_controller import (
    ResourceController,
    ResourceControllerError,
)
from services.director.resource_governor import ResourceLimits


NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def controller(**overrides):
    limits = {
        "workspace_id": "ws-a",
        "max_tokens": 1000,
        "max_provider_calls": 10,
        "max_cost_usd": 1.0,
        "max_concurrent_tasks": 2,
    }
    limits.update(overrides)
    subject = ResourceController(lease_ttl_seconds=60, now=lambda: NOW)
    subject.configure(ResourceLimits(**limits))
    return subject


def admit(subject, **overrides):
    values = {
        "workspace_id": "ws-a",
        "mission_id": "mission-a",
        "task_id": "task-a",
        "tokens": 100,
        "provider_calls": 1,
        "cost_usd": 0.1,
        "concurrency": 1,
    }
    values.update(overrides)
    return subject.admit(**values)


def test_lease_is_issued_and_scoped_to_workspace_mission_and_task():
    admission = admit(controller())

    assert admission.allowed is True
    assert admission.lease.workspace_id == "ws-a"
    assert admission.lease.mission_id == "mission-a"
    assert admission.lease.task_id == "task-a"
    assert admission.to_dict()["execution_authority_granted"] is False


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"tokens": 1001}, "resource_token_budget_exceeded"),
        ({"provider_calls": 11}, "resource_provider_budget_exceeded"),
        ({"cost_usd": 1.1}, "resource_cost_budget_exceeded"),
        ({"concurrency": 3}, "resource_concurrency_exceeded"),
    ],
)
def test_quota_exhaustion_returns_stable_reason(overrides, reason):
    admission = admit(controller(), **overrides)

    assert admission.allowed is False
    assert admission.reason == reason
    assert admission.lease is None


def test_concurrent_missions_cannot_overdraw_workspace_quota():
    subject = controller(max_concurrent_tasks=1)
    first = admit(subject)
    second = admit(subject, mission_id="mission-b", task_id="task-b")

    assert first.allowed is True
    assert second.allowed is False
    assert second.reason == "resource_concurrency_exceeded"


def test_expired_lease_cannot_be_used():
    clock = [NOW]
    subject = ResourceController(lease_ttl_seconds=30, now=lambda: clock[0])
    subject.configure(
        ResourceLimits(
            workspace_id="ws-a",
            max_tokens=1000,
            max_provider_calls=10,
            max_cost_usd=1.0,
            max_concurrent_tasks=2,
        )
    )
    admission = subject.admit(
        workspace_id="ws-a",
        mission_id="mission-a",
        task_id="task-a",
        tokens=100,
        provider_calls=1,
        cost_usd=0.1,
    )
    clock[0] = NOW + timedelta(seconds=31)

    with pytest.raises(ResourceControllerError, match="resource_lease_expired"):
        subject.validate(admission.lease.lease_id)


def test_released_lease_cannot_be_reused():
    subject = controller()
    admission = admit(subject)
    subject.release(admission.lease.lease_id)

    with pytest.raises(ResourceControllerError, match="resource_lease_released"):
        subject.validate(admission.lease.lease_id)


def test_route_records_provider_model_reason_and_cost():
    subject = controller()
    lease = admit(subject).lease
    route = subject.record_route(
        lease_id=lease.lease_id,
        provider="local",
        model="gpt-4o-mini",
        reason="deterministic_fake",
        input_tokens=60,
        output_tokens=20,
        cost_usd=0.05,
        latency_ms=12,
        fallback_from="gpt-4o",
        fallback_reason="budget_pressure",
    )

    assert route.provider == "local"
    assert route.fallback_from == "gpt-4o"
    assert subject.routes_for("ws-a", "mission-a") == (route,)
    assert route.to_dict()["execution_authority_granted"] is False


def test_route_cannot_exceed_lease_budget():
    subject = controller()
    lease = admit(subject).lease

    with pytest.raises(ResourceControllerError, match="route_tokens_exceed_lease"):
        subject.record_route(
            lease_id=lease.lease_id,
            provider="local",
            model="gpt-4o-mini",
            reason="test",
            input_tokens=90,
            output_tokens=20,
            cost_usd=0.01,
            latency_ms=1,
        )


def test_routes_are_queryable_per_mission_and_workspace():
    subject = controller(max_concurrent_tasks=4)
    first = admit(subject, mission_id="mission-a", task_id="task-a").lease
    second = admit(subject, mission_id="mission-b", task_id="task-b").lease
    subject.record_route(
        lease_id=first.lease_id,
        provider="local",
        model="m1",
        reason="test",
        input_tokens=10,
        output_tokens=10,
        cost_usd=0.01,
        latency_ms=1,
    )
    subject.record_route(
        lease_id=second.lease_id,
        provider="local",
        model="m2",
        reason="test",
        input_tokens=10,
        output_tokens=10,
        cost_usd=0.01,
        latency_ms=1,
    )

    assert [route.model for route in subject.routes_for("ws-a", "mission-a")] == ["m1"]
