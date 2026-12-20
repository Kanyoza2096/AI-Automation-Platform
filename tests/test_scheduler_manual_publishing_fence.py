"""Regression tests for the Director-only content publishing cutover.

Manual content must never reach a legacy publish workflow while the shared
Director route is active. When an operator explicitly disables the global
content route, the legacy path is reachable by design.
"""

from types import SimpleNamespace
from unittest.mock import Mock

from scheduler.brand_scheduler import BrandScheduler


BRAND_ID = "brand-arbitrary-active"


def _scheduler(brand_id=BRAND_ID, status="active", workspace_id="workspace-a"):
    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(
        id=brand_id, name="Test Brand", status=status, workspace_id=workspace_id,
    )
    scheduler.ai_profile = SimpleNamespace(name="test")
    scheduler._distributed_lock = Mock()
    scheduler._publish_semaphore = Mock()
    return scheduler


def _enable_director_routing(monkeypatch):
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", raising=False)


def test_manual_trigger_is_fenced_before_locks(monkeypatch):
    _enable_director_routing(monkeypatch)
    scheduler = _scheduler()

    accepted = scheduler._trigger_workflow(source="manual")

    assert accepted is False
    scheduler._distributed_lock.acquire.assert_not_called()
    scheduler._publish_semaphore.acquire.assert_not_called()


def test_manual_job_cannot_reenter_through_dead_letter_retry(monkeypatch):
    _enable_director_routing(monkeypatch)
    scheduler = _scheduler()
    manual_job = SimpleNamespace(source="manual", job_id="manual-job-1")

    accepted = scheduler._trigger_workflow(
        source="dead_letter_retry",
        existing_job=manual_job,
    )

    assert accepted is False
    scheduler._distributed_lock.acquire.assert_not_called()
    scheduler._publish_semaphore.acquire.assert_not_called()


def test_queued_manual_jobs_are_held(monkeypatch):
    _enable_director_routing(monkeypatch)
    scheduler = _scheduler()
    scheduler._job_service = Mock()

    assert scheduler._process_queued_manual_jobs() == 0
    scheduler._job_service.find_by_brand.assert_not_called()


def test_trigger_manual_does_not_create_a_legacy_job(monkeypatch):
    _enable_director_routing(monkeypatch)
    scheduler = _scheduler()
    scheduler._job_service = Mock()

    result = scheduler.trigger_manual()

    assert result["ok"] is False
    assert result["reason_code"] == "manual_requires_director_intake"
    scheduler._job_service.create.assert_not_called()


def test_legacy_manual_path_is_reachable_only_when_explicitly_disabled(monkeypatch):
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", "false")
    scheduler = _scheduler()
    scheduler._distributed_lock.acquire.return_value = False

    accepted = scheduler._trigger_workflow(source="manual")

    assert accepted is False
    scheduler._distributed_lock.acquire.assert_called_once()
