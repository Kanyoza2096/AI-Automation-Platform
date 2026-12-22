"""Startup wiring guard for the autonomous failed-job recovery scheduler.

The recovery lanes only run if the application lifespan actually starts the
scheduler, and the scheduler cycle must use the full lifecycle drain (FAILED,
expired-unstarted, held-publish and abandoned pre-side-effect STALE) rather than
the legacy FAILED-only sweep. These tests pin that wiring so a later refactor
cannot silently drop the lane that archives abandoned STALE rows.
"""

from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path

import pytest

from services import failed_job_sweep_scheduler as scheduler


ROOT = Path(__file__).resolve().parents[1]
START = "start_failed_job_sweep_scheduler"
STOP = "stop_failed_job_sweep_scheduler"


def _main_tree() -> ast.Module:
    return ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))


def _find_function(tree: ast.Module, name: str) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"function {name} not found")


def _called_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            func = child.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def test_lifespan_starts_and_stops_failed_job_sweep_scheduler():
    lifespan = _find_function(_main_tree(), "lifespan")
    called = _called_names(lifespan)
    assert START in called, "lifespan must start the failed-job recovery scheduler"
    assert STOP in called, "lifespan must stop the failed-job recovery scheduler"


def test_failed_job_sweep_start_is_not_gated_by_service_mode():
    """The recovery lane runs in every service mode, like the other schedulers."""
    lifespan = _find_function(_main_tree(), "lifespan")

    owners = [
        statement
        for statement in lifespan.body
        if START in _called_names(statement)
    ]
    assert len(owners) == 1, "startup call must appear exactly once in lifespan"
    # A bare try/except is fine; a conditional gate would mean some deployments
    # boot without the recovery lane.
    assert isinstance(owners[0], ast.Try), (
        "failed-job sweep start must not be nested under a service_mode condition"
    )


def test_periodic_loop_runs_the_full_lifecycle_drain():
    source = (ROOT / "services" / "failed_job_sweep_scheduler.py").read_text(
        encoding="utf-8"
    )
    loop = source.split("async def _periodic_failed_job_sweep", 1)[1]
    assert "run_failed_job_sweep_drain()" in loop
    # The legacy FAILED-only sweep must not be what the recurring loop executes.
    assert "run_failed_job_sweep_once()" not in loop


def test_drain_calls_the_abandoned_pre_side_effect_stale_lane():
    source = (ROOT / "services" / "failed_job_sweep_scheduler.py").read_text(
        encoding="utf-8"
    )
    drain = source.split("async def run_failed_job_sweep_drain", 1)[1].split(
        "async def _sleep", 1
    )[0]
    assert "drain_abandoned_pre_side_effect_stale_jobs(" in drain
    assert "abandoned_pre_side_effect_stale_archived" in drain


@pytest.fixture(autouse=True)
def _reset_scheduler_state():
    scheduler._reset_drain_cursor()
    yield
    scheduler._reset_drain_cursor()


@pytest.mark.asyncio
async def test_scheduler_drains_once_immediately_before_sleeping(monkeypatch):
    monkeypatch.setenv("KDO_FAILED_JOB_SWEEP_ENABLED", "true")
    drains: list[str] = []
    first_sleep = asyncio.Event()

    async def fake_drain():
        drains.append("drain")
        return {"drained": True}

    async def fake_sleep(_seconds):
        first_sleep.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(scheduler, "run_failed_job_sweep_drain", fake_drain)
    monkeypatch.setattr(scheduler, "_sleep", fake_sleep)

    try:
        await scheduler.start_failed_job_sweep_scheduler()
        await asyncio.wait_for(first_sleep.wait(), timeout=2)
        # The drain must run before the first sleep so the backlog is not
        # delayed by a full interval after boot.
        assert drains == ["drain"]
    finally:
        await scheduler.stop_failed_job_sweep_scheduler()
    assert scheduler._scheduler_task is None


@pytest.mark.asyncio
async def test_full_drain_reports_abandoned_lane_and_emits_completion_event(
    monkeypatch, caplog
):
    monkeypatch.setattr(scheduler, "_service_role_job_service", lambda: object())

    calls: dict[str, int] = {
        "active": 0,
        "failed": 0,
        "unstarted": 0,
        "held_publish": 0,
        "abandoned": 0,
    }

    async def fake_active(**_kwargs):
        calls["active"] += 1
        return {"status": "completed", "marked_stale_count": 0}

    async def fake_failed(**_kwargs):
        calls["failed"] += 1
        return {
            "batches": 1,
            "scanned": 0,
            "requeued": 0,
            "archived": 0,
            "protected": 0,
            "reason_counts": {},
            "cursor": None,
            "drained": True,
        }

    async def fake_unstarted(**_kwargs):
        calls["unstarted"] += 1
        return {
            "batches": 0,
            "scanned": 0,
            "archived": 0,
            "protected": 0,
            "reason_counts": {},
            "drained": True,
        }

    async def fake_held_publish(**_kwargs):
        calls["held_publish"] += 1
        return {
            "batches": 0,
            "scanned": 0,
            "archived": 0,
            "protected": 0,
            "reason_counts": {},
            "drained": True,
        }

    async def fake_abandoned(**_kwargs):
        calls["abandoned"] += 1
        return {
            "batches": 1,
            "scanned": 9,
            "archived": 9,
            "protected": 0,
            "reason_counts": {"archived": 9},
            "cursor": None,
            "drained": True,
        }

    monkeypatch.setattr(
        "services.failed_job_sweep.mark_expired_active_automation_jobs_stale",
        fake_active,
    )
    monkeypatch.setattr(
        "services.failed_job_sweep.drain_failed_automation_jobs", fake_failed
    )
    monkeypatch.setattr(
        "services.failed_job_sweep.drain_expired_unstarted_scheduled_jobs",
        fake_unstarted,
    )
    monkeypatch.setattr(
        "services.failed_job_sweep.drain_unrestorable_held_publish_jobs",
        fake_held_publish,
    )
    monkeypatch.setattr(
        "services.failed_job_sweep.drain_abandoned_pre_side_effect_stale_jobs",
        fake_abandoned,
    )

    with caplog.at_level(
        logging.INFO, logger="kanyoza.failed_job_sweep_scheduler"
    ):
        result = await scheduler.run_failed_job_sweep_drain()

    assert calls["abandoned"] == 1
    assert result["abandoned_pre_side_effect_stale_archived"] == 9
    assert result["operation_errors"] == {}

    completed = [
        record
        for record in caplog.records
        if getattr(record, "event", None)
        == "autonomous_job_lifecycle_recovery_completed"
    ]
    assert completed, "drain must emit the lifecycle recovery completion event"
    assert getattr(completed[0], "abandoned_pre_side_effect_stale_archived", None) == 9
