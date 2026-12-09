"""V71.17 dispatch result mapping must never fabricate a completed run."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from services.v71_17_durable_workforce_execution_convergence import (
    DurableWorkforceExecutionConvergence,
)


class _Snap:
    def __init__(self):
        self.run = SimpleNamespace(
            workspace_id="ws-1", event={"type": "test"}, run_id="run-1"
        )
        self.lease = object()


class _Runtime:
    def __init__(self, result):
        self.result = result

    async def get(self, _run_id):
        return _Snap()

    async def execute_claimed(self, _lease, **_kwargs):
        return self.result


def _convergence():
    return DurableWorkforceExecutionConvergence(production_runtime=object())


async def _dispatch(result):
    conv = _convergence()
    handoff = await conv.begin(run_id="run-1", workspace_id="ws-1")
    claimed = await conv.claim(handoff)
    return await conv.dispatch_claimed(
        claimed,
        durable_runtime=_Runtime(result),
        envelope=object(),
        workflow={},
        engine=object(),
    )


@pytest.mark.parametrize(
    "result,expected",
    [
        ({"status": "succeeded"}, "completed"),
        ({"status": "success"}, "completed"),
        ({"status": "completed"}, "completed"),
        ({"status": "failed"}, "failed"),
        ({"status": "error"}, "failed"),
        ({"status": "blocked"}, "blocked"),
        ({"status": "denied"}, "blocked"),
        ({"status": "rejected"}, "blocked"),
        ({"status": "pending"}, "awaiting_execution"),
        ({"status": "in_progress"}, "awaiting_execution"),
        ({"status": "approval_required"}, "awaiting_execution"),
        ({"status": "uncertain"}, "uncertain"),
        ({"status": "reconciliation_required"}, "uncertain"),
        ({"status": "unknown"}, "uncertain"),
        ({"status": "dry_run"}, "uncertain"),
        ({"status": "replayed"}, "uncertain"),
        ({}, "uncertain"),
        ({"status": None}, "uncertain"),
        ({"status": ""}, "uncertain"),
        (None, "uncertain"),
        ("completed", "uncertain"),
        ([], "uncertain"),
        ([{"status": "completed"}], "uncertain"),
        ([{"status": "completed"}, {"status": "succeeded"}], "uncertain"),
        ([{"status": "completed"}, {"status": "failed"}], "uncertain"),
        ([{"status": "completed"}, {"status": "blocked"}], "uncertain"),
        ([{"status": "completed"}, {"status": "uncertain"}], "uncertain"),
        ([{"status": "completed"}, {"status": "pending"}], "uncertain"),
        ([{"status": "completed"}, {}], "uncertain"),
        ([{"status": "completed"}, None], "uncertain"),
    ],
)
def test_classify_dispatch_result_requires_one_mapping_with_explicit_status(result, expected):
    assert _convergence()._classify_dispatch_result(result) == expected


@pytest.mark.parametrize(
    "result,expected",
    [
        ({"status": "succeeded"}, "completed"),
        ({"status": "failed"}, "failed"),
        ({"status": "denied"}, "blocked"),
        ({"status": "pending"}, "awaiting_execution"),
        ({"status": "uncertain"}, "uncertain"),
        ({}, "uncertain"),
        ({"status": None}, "uncertain"),
        (None, "uncertain"),
        ("completed", "uncertain"),
        ([{"status": "completed"}], "uncertain"),
        ([{"status": "completed"}, {"status": "failed"}], "uncertain"),
    ],
)
def test_dispatch_claimed_finalizes_with_truthful_status(result, expected):
    handoff = asyncio.run(_dispatch(result))
    assert handoff.status == expected


@pytest.mark.parametrize("result", [{}, None, {"status": None}, "completed", []])
def test_dispatch_claimed_never_reports_malformed_result_as_completed(result):
    handoff = asyncio.run(_dispatch(result))
    assert handoff.status != "completed"
