"""Startup and periodic behaviour of the autonomous failed-job sweep scheduler."""

import asyncio

import pytest

from services import failed_job_sweep_scheduler as scheduler


@pytest.fixture(autouse=True)
def _reset_cursor():
    scheduler._reset_drain_cursor()
    yield
    scheduler._reset_drain_cursor()


@pytest.fixture(autouse=True)
def _patch_lifecycle_rpc_helpers(monkeypatch):
    async def fake_mark(*, job_service, stale_minutes, batch_size):
        return {"status": "completed", "marked_stale_count": 0}

    async def fake_unstarted(*, job_service, batch_size, min_age_minutes, max_batches):
        return {"batches": 0, "scanned": 0, "archived": 0, "protected": 0,
                "reason_counts": {}, "drained": True}

    monkeypatch.setattr(
        "services.failed_job_sweep.mark_expired_active_automation_jobs_stale",
        fake_mark,
    )
    monkeypatch.setattr(
        "services.failed_job_sweep.drain_expired_unstarted_scheduled_jobs",
        fake_unstarted,
    )
    async def fake_held_publish(*, job_service, batch_size, max_batches):
        return {"batches": 0, "scanned": 0, "archived": 0, "protected": 0,
                "reason_counts": {}, "drained": True}

    monkeypatch.setattr(
        "services.failed_job_sweep.drain_unrestorable_held_publish_jobs",
        fake_held_publish,
    )

    async def fake_abandoned_stale(*, job_service, batch_size, max_batches, after=None):
        return {"batches": 0, "scanned": 0, "archived": 0, "protected": 0,
                "reason_counts": {}, "cursor": None, "drained": True}

    monkeypatch.setattr(
        "services.failed_job_sweep.drain_abandoned_pre_side_effect_stale_jobs",
        fake_abandoned_stale,
    )


def _patch_service_role(monkeypatch, service_client):
    calls = {}

    class FakeJobService:
        def __init__(self, *, supabase_client):
            calls["client"] = supabase_client

    monkeypatch.setattr(
        "services.supabase.get_service_client_from_settings", lambda: service_client
    )
    monkeypatch.setattr("services.job_service.JobService", FakeJobService)
    return calls


@pytest.mark.asyncio
async def test_run_once_uses_service_role_client_and_bounded_batch(monkeypatch):
    service_client = object()
    calls = _patch_service_role(monkeypatch, service_client)

    async def fake_sweep(*, job_service, batch_size, after=None):
        calls["job_service"] = job_service
        calls["batch_size"] = batch_size
        return {"status": "completed", "requeued_count": 0, "archived_count": 1, "protected_count": 1}

    monkeypatch.setattr("services.failed_job_sweep.sweep_failed_automation_jobs", fake_sweep)

    result = await scheduler.run_failed_job_sweep_once()

    assert result["status"] == "completed"
    assert calls["client"] is service_client
    assert calls["batch_size"] == scheduler.BATCH_SIZE


@pytest.mark.asyncio
async def test_run_once_fails_closed_without_service_role_client(monkeypatch):
    monkeypatch.setattr("services.supabase.get_service_client_from_settings", lambda: None)

    with pytest.raises(RuntimeError, match="failed_job_sweep_service_role_client_unavailable"):
        await scheduler.run_failed_job_sweep_once()


@pytest.mark.asyncio
async def test_drain_uses_configured_caps_and_carries_cursor(monkeypatch):
    service_client = object()
    calls = _patch_service_role(monkeypatch, service_client)
    cursor = {"updated_at": "2026-01-01T00:00:00+00:00", "id": "job_25"}
    scheduler._drain_cursor = cursor

    async def fake_drain(*, job_service, batch_size, max_batches, max_rows, after=None):
        calls["after"] = after
        calls["batch_size"] = batch_size
        calls["max_batches"] = max_batches
        calls["max_rows"] = max_rows
        return {
            "batches": 1,
            "scanned": 25,
            "requeued": 0,
            "archived": 25,
            "protected": 0,
            "reason_counts": {"archived:checkpoint_absent": 25},
            "cursor": {"updated_at": "2026-01-02T00:00:00+00:00", "id": "job_50"},
            "drained": False,
        }

    monkeypatch.setattr("services.failed_job_sweep.drain_failed_automation_jobs", fake_drain)

    result = await scheduler.run_failed_job_sweep_drain()

    assert calls["client"] is service_client
    assert calls["after"] == cursor
    assert calls["batch_size"] == scheduler.BATCH_SIZE
    assert calls["max_batches"] == scheduler.MAX_BATCHES_PER_DRAIN
    assert calls["max_rows"] == scheduler.MAX_ROWS_PER_DRAIN
    assert result["archived"] == 25
    # The next drain must continue past the protected/processed prefix.
    assert scheduler._drain_cursor == {"updated_at": "2026-01-02T00:00:00+00:00", "id": "job_50"}


@pytest.mark.asyncio
async def test_drain_clears_cursor_when_backlog_is_drained(monkeypatch):
    _patch_service_role(monkeypatch, object())

    async def fake_drain(*, job_service, batch_size, max_batches, max_rows, after=None):
        return {
            "batches": 1,
            "scanned": 3,
            "requeued": 0,
            "archived": 3,
            "protected": 0,
            "reason_counts": {},
            "cursor": None,
            "drained": True,
        }

    monkeypatch.setattr("services.failed_job_sweep.drain_failed_automation_jobs", fake_drain)

    await scheduler.run_failed_job_sweep_drain()

    assert scheduler._drain_cursor is None


@pytest.mark.asyncio
async def test_first_sweep_runs_immediately_without_boot_delay(monkeypatch):
    """The loop must drain before its first sleep, with no fixed boot delay."""
    _patch_service_role(monkeypatch, object())
    monkeypatch.setenv("KDO_FAILED_JOB_SWEEP_INTERVAL_SECONDS", "60")
    order = []
    sleeps = []

    async def fake_drain():
        order.append("drain")
        return {"drained": True, "archived": 0}

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        order.append("sleep")
        raise asyncio.CancelledError

    monkeypatch.setattr(scheduler, "run_failed_job_sweep_drain", fake_drain)
    monkeypatch.setattr(scheduler, "_sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await scheduler._periodic_failed_job_sweep()

    assert order[:2] == ["drain", "sleep"]
    assert sleeps == [60]


@pytest.mark.asyncio
async def test_loop_survives_a_failing_drain(monkeypatch):
    _patch_service_role(monkeypatch, object())
    attempts = []

    async def failing_drain():
        attempts.append(1)
        raise RuntimeError("rpc unavailable")

    async def fake_sleep(seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(scheduler, "run_failed_job_sweep_drain", failing_drain)
    monkeypatch.setattr(scheduler, "_sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await scheduler._periodic_failed_job_sweep()

    assert attempts == [1]


def test_interval_is_bounded(monkeypatch):
    monkeypatch.setenv("KDO_FAILED_JOB_SWEEP_INTERVAL_SECONDS", "1")
    assert scheduler._interval_seconds() == scheduler.MIN_INTERVAL_SECONDS
    monkeypatch.setenv("KDO_FAILED_JOB_SWEEP_INTERVAL_SECONDS", "999999")
    assert scheduler._interval_seconds() == scheduler.MAX_INTERVAL_SECONDS
    monkeypatch.setenv("KDO_FAILED_JOB_SWEEP_INTERVAL_SECONDS", "invalid")
    assert scheduler._interval_seconds() == scheduler.DEFAULT_INTERVAL_SECONDS


@pytest.mark.asyncio
async def test_scheduler_start_is_idempotent_and_disabled_by_configuration(monkeypatch):
    monkeypatch.setenv("KDO_FAILED_JOB_SWEEP_ENABLED", "false")
    await scheduler.start_failed_job_sweep_scheduler()
    assert scheduler._scheduler_task is None

    monkeypatch.setenv("KDO_FAILED_JOB_SWEEP_ENABLED", "true")
    _patch_service_role(monkeypatch, object())

    async def fake_drain():
        return {"drained": True}

    async def fake_sleep(seconds):
        await asyncio.sleep(3600)

    monkeypatch.setattr(scheduler, "run_failed_job_sweep_drain", fake_drain)
    monkeypatch.setattr(scheduler, "_sleep", fake_sleep)

    await scheduler.start_failed_job_sweep_scheduler()
    first = scheduler._scheduler_task
    await scheduler.start_failed_job_sweep_scheduler()
    assert scheduler._scheduler_task is first
    await scheduler.stop_failed_job_sweep_scheduler()
    assert scheduler._scheduler_task is None


@pytest.mark.asyncio
async def test_failure_in_one_recovery_lane_does_not_block_other_lanes(monkeypatch):
    _patch_service_role(monkeypatch, object())
    called = {"failed": 0, "unstarted": 0}

    async def fail_stale(**_kwargs):
        raise RuntimeError("stale detector unavailable")

    async def fake_failed(**_kwargs):
        called["failed"] += 1
        return {
            "batches": 1, "scanned": 1, "requeued": 0, "archived": 1,
            "protected": 0, "reason_counts": {}, "cursor": None, "drained": True,
        }

    async def fake_unstarted(**_kwargs):
        called["unstarted"] += 1
        return {"batches": 1, "scanned": 0, "archived": 0, "protected": 0,
                "reason_counts": {}, "drained": True}

    monkeypatch.setattr(
        "services.failed_job_sweep.mark_expired_active_automation_jobs_stale",
        fail_stale,
    )
    monkeypatch.setattr(
        "services.failed_job_sweep.drain_failed_automation_jobs",
        fake_failed,
    )
    monkeypatch.setattr(
        "services.failed_job_sweep.drain_expired_unstarted_scheduled_jobs",
        fake_unstarted,
    )

    result = await scheduler.run_failed_job_sweep_drain()

    assert called == {"failed": 1, "unstarted": 1}
    assert result["archived"] == 1
    assert result["operation_errors"] == {"mark_expired_active": "RuntimeError"}
