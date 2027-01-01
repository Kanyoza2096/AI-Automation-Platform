"""Regression tests for the unconditional legacy-publish fence.

The Scheduler claims an automation job ``RUNNING`` before the fence that refuses
legacy direct publishing. Returning ``False`` without a terminal/held transition
left the job stuck ``RUNNING`` (permanently leased and visible as running). The
fence must park the claimed job in an explicit, non-FAILED hold so it is neither
stuck ``RUNNING`` nor auto-requeued by the FAILED-job sweeper.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

from models.automation_job import JobStatus
from scheduler.brand_scheduler import BrandScheduler

BRAND_ID = "brand-a"
WORKSPACE_ID = "workspace-a"


def _scheduler():
    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(
        id=BRAND_ID, name="Test Brand", status="active", workspace_id=WORKSPACE_ID,
    )
    scheduler.ai_profile = SimpleNamespace(name="test")
    scheduler._distributed_lock = Mock()
    scheduler._publish_semaphore = Mock()
    scheduler._container = Mock()
    scheduler._emit = Mock()
    scheduler._metrics = SimpleNamespace(retry_attempts_total=0)
    return scheduler


class _FakeJobService:
    """Minimal JobService stand-in recording transitions and holds."""

    def __init__(self, job):
        self.job = job
        self.transitions = []
        self.holds = []

    def has_recent_provider_outage(self, **_kwargs):
        return False

    def transition(self, job, new_status):
        self.transitions.append(new_status)
        self.job = SimpleNamespace(**{**vars(job), "status": new_status})
        return self.job

    def hold_for_reconciliation(self, job, *, error, error_code):
        self.holds.append({"error_code": error_code, "error": error})
        self.job = SimpleNamespace(**{**vars(job), "status": JobStatus.STALE})
        return self.job


def _job(**overrides):
    base = dict(
        job_id="job-1",
        id="automation-1",
        status=JobStatus.QUEUED,
        source="custom_source",
        brand_id=BRAND_ID,
        workspace_id=WORKSPACE_ID,
        result={},
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _enable_routing(monkeypatch):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ROUTE", "director")
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", raising=False)


def test_scheduled_fence_parks_claimed_running_job_in_hold(monkeypatch):
    _enable_routing(monkeypatch)
    scheduler = _scheduler()
    job = _job()
    job_service = _FakeJobService(job)
    scheduler._job_service = job_service
    scheduler._get_or_create_automation_job = Mock(
        return_value=(job, f"{BRAND_ID}-2026-01-01-09-content")
    )

    accepted = scheduler._trigger_workflow(
        source="custom_non_scheduled", today=date(2026, 1, 1), hour=9
    )

    assert accepted is False
    assert JobStatus.RUNNING in job_service.transitions
    assert job_service.holds, "fenced job must be parked, not left RUNNING"
    assert job_service.holds[0]["error_code"] == "LEGACY_PUBLISH_FENCED"
    assert job_service.job.status == JobStatus.STALE


def test_manual_branch_fence_parks_claimed_running_job_in_hold(monkeypatch):
    _enable_routing(monkeypatch)
    scheduler = _scheduler()
    job = _job()
    job_service = _FakeJobService(job)
    scheduler._job_service = job_service

    accepted = scheduler._trigger_workflow(
        source="custom_non_scheduled", today=None, hour=None, existing_job=job
    )

    assert accepted is False
    assert JobStatus.RUNNING in job_service.transitions
    assert job_service.holds, "fenced job must be parked, not left RUNNING"
    assert job_service.holds[0]["error_code"] == "LEGACY_PUBLISH_FENCED"
    assert job_service.job.status == JobStatus.STALE
