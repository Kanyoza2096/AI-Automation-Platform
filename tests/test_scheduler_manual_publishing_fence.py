"""Regression tests for the Director-only content publishing cutover."""

from types import SimpleNamespace
from unittest.mock import Mock

from scheduler.brand_scheduler import BrandSchedulerManager


PILOT_BRAND_ID = "brand-shipsandshrugs-550cb543"


def _scheduler(brand_id=PILOT_BRAND_ID):
    scheduler = BrandSchedulerManager.__new__(BrandSchedulerManager)
    scheduler.brand = SimpleNamespace(id=brand_id, name="Ships & Shrugs")
    scheduler.ai_profile = SimpleNamespace(name="test")
    scheduler._distributed_lock = Mock()
    scheduler._publish_semaphore = Mock()
    return scheduler


def _enable_pilot_delegation(monkeypatch):
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", "true")
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", PILOT_BRAND_ID)


def test_manual_trigger_is_fenced_for_director_pilot_before_locks(monkeypatch):
    _enable_pilot_delegation(monkeypatch)
    scheduler = _scheduler()

    accepted = scheduler._trigger_workflow(source="manual")

    assert accepted is False
    scheduler._distributed_lock.acquire.assert_not_called()
    scheduler._publish_semaphore.acquire.assert_not_called()


def test_manual_job_cannot_reenter_pilot_through_dead_letter_retry(monkeypatch):
    _enable_pilot_delegation(monkeypatch)
    scheduler = _scheduler()
    manual_job = SimpleNamespace(source="manual", job_id="manual-job-1")

    accepted = scheduler._trigger_workflow(
        source="dead_letter_retry",
        existing_job=manual_job,
    )

    assert accepted is False
    scheduler._distributed_lock.acquire.assert_not_called()
    scheduler._publish_semaphore.acquire.assert_not_called()


def test_queued_manual_jobs_are_held_for_director_pilot(monkeypatch):
    _enable_pilot_delegation(monkeypatch)
    scheduler = _scheduler()
    scheduler._job_service = Mock()

    assert scheduler._process_queued_manual_jobs() == 0
    scheduler._job_service.find_by_brand.assert_not_called()


def test_manual_trigger_remains_available_for_nonpilot_brands(monkeypatch):
    _enable_pilot_delegation(monkeypatch)
    scheduler = _scheduler("brand-other-workspace")
    scheduler._distributed_lock.acquire.return_value = False

    accepted = scheduler._trigger_workflow(source="manual")

    assert accepted is False
    scheduler._distributed_lock.acquire.assert_called_once()
