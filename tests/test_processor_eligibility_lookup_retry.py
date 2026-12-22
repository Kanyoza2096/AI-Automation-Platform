"""Regression tests for the Director content-dispatch eligibility lookup.

A transient failure while resolving the workspace-scoped brand during workload
dispatch must not be mistaken for "brand not found". Acknowledging the source
event in that case permanently strands the already-admitted mission with no
retry. The processor must instead return retryable so the durable inbox lease
re-delivers the event. A genuinely missing or inactive brand remains a safe
hold (acknowledged, no dispatch).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.director.scheduled_mission_processor import (
    ScheduledMissionProposalProcessor,
)

WORKSPACE_ID = "workspace-a"
BRAND_ID = "brand-a"


class _BrandQuery:
    def __init__(self, rows, *, raise_error=False):
        self.rows = rows
        self.raise_error = raise_error

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, _key, _value):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def execute(self):
        if self.raise_error:
            raise RuntimeError("transient brands lookup failure")
        return SimpleNamespace(data=list(self.rows))


class _FakeSupabase:
    def __init__(self, brands=None, *, raise_brand_lookup=False):
        self.brands = list(brands or [])
        self.raise_brand_lookup = raise_brand_lookup

    def table(self, name):
        if name == "brands":
            return _BrandQuery(self.brands, raise_error=self.raise_brand_lookup)
        raise AssertionError(f"unexpected table: {name}")

    def rpc(self, *_args, **_kwargs):
        raise AssertionError("rpc must not be called during eligibility gating")


def _processor(supabase):
    return ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(), supabase_client=supabase
    )


def _proposal():
    return {
        "proposal_id": "proposal-a",
        "request_id": "request-a",
        "correlation_id": "correlation-a",
        "trigger_source": "scheduled",
        "brand_id": BRAND_ID,
        "tasks": [{"task_id": "task-a", "depends_on": []}],
    }


@pytest.mark.asyncio
async def test_eligibility_lookup_exception_is_retryable_not_acknowledged(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    processor = _processor(_FakeSupabase(raise_brand_lookup=True))

    result = await processor._dispatch_admitted_mission(
        workspace_id=WORKSPACE_ID,
        mission_id="mission-a",
        task_ids=["task-a"],
        proposal=_proposal(),
    )

    assert result is False


@pytest.mark.asyncio
async def test_missing_brand_is_a_safe_hold_not_retryable(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    processor = _processor(_FakeSupabase(brands=[]))

    result = await processor._dispatch_admitted_mission(
        workspace_id=WORKSPACE_ID,
        mission_id="mission-a",
        task_ids=["task-a"],
        proposal=_proposal(),
    )

    assert result is True


@pytest.mark.asyncio
async def test_inactive_brand_is_a_safe_hold_not_retryable(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    processor = _processor(
        _FakeSupabase(
            brands=[{"id": BRAND_ID, "workspace_id": WORKSPACE_ID, "status": "paused"}]
        )
    )

    result = await processor._dispatch_admitted_mission(
        workspace_id=WORKSPACE_ID,
        mission_id="mission-a",
        task_ids=["task-a"],
        proposal=_proposal(),
    )

    assert result is True
