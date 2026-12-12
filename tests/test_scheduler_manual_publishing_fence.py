"""Regression tests for the Director-only content publishing cutover."""

from types import SimpleNamespace
from unittest.mock import Mock

from scheduler.brand_scheduler import BrandSchedulerManager


def _scheduler():
    scheduler = BrandSchedulerManager.__new__(BrandSchedulerManager)
    scheduler.brand = SimpleNamespace(name="Ships & Shrugs")
    scheduler.ai_profile = SimpleNamespace(name="test")
    scheduler._distributed_lock = Mock()
    scheduler._publish_semaphore = Mock()
    return scheduler


def test_manual_trigger_is_fenced_before_publish_resources_are_acquired():
    scheduler = _scheduler()

    accepted = scheduler._trigger_workflow(source="manual")

    assert accepted is False
    scheduler._distributed_lock.acquire.assert_not_called()
    scheduler._publish_semaphore.acquire.assert_not_called()


def test_manual_job_cannot_reenter_through_dead_letter_retry():
    scheduler = _scheduler()
    manual_job = SimpleNamespace(source="manual", job_id="manual-job-1")

    accepted = scheduler._trigger_workflow(
        source="dead_letter_retry",
        existing_job=manual_job,
    )

    assert accepted is False
    scheduler._distributed_lock.acquire.assert_not_called()
    scheduler._publish_semaphore.acquire.assert_not_called()


def test_queued_manual_jobs_are_held_during_director_cutover():
    scheduler = _scheduler()
    scheduler._job_service = Mock()

    assert scheduler._process_queued_manual_jobs() == 0
    scheduler._job_service.find_by_brand.assert_not_called()
