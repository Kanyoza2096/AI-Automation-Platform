"""The queued drain must never execute or re-enter a workflow.

A QUEUED scheduled job that never started has no persisted step checkpoint, so
running it would replay the pipeline from scratch. These tests pin the only
allowed behaviour: archive an eligible abandoned row under the recovery-archive
policy, or hold it when the archive path declines. Zero workflow invocation.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from models.automation_job import JobStatus, WorkflowType
from scheduler.brand_scheduler import BrandScheduler


def make_job(**overrides):
    slot = datetime.now(timezone.utc) - timedelta(hours=2)
    values = {
        "id": "row-1",
        "job_id": "pub_due_slot",
        "brand_id": "brand-a",
        "workspace_id": "workspace-a",
        "status": JobStatus.QUEUED,
        "workflow_type": WorkflowType.CONTENT_PUBLISH,
        "source": "scheduled",
        "scheduled_for": slot,
        "idempotency_key": f"brand-a-{slot.date().isoformat()}-{slot.hour:02d}-content",
        "created_at": slot,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class ArchiveJobService:
    def __init__(self, job, archive_result=True):
        self.job = job
        self.archive_result = archive_result
        self.archive_calls = []
        self.created = []

    def find_by_brand(self, brand_id, status=None, limit=50, **_kwargs):
        return [self.job]

    def archive_abandoned_unstarted_job(self, **kwargs):
        self.archive_calls.append(kwargs)
        return {"job_id": self.job.job_id, "archived": True} if self.archive_result else None

    def create_scheduled_job(self, **kwargs):
        self.created.append(kwargs)
        raise AssertionError("queued drain must not create a job")


def make_scheduler(job, archive_result=True):
    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(
        id="brand-a", name="Brand A", workspace_id="workspace-a",
    )
    service = ArchiveJobService(job, archive_result=archive_result)
    scheduler._job_service = service
    scheduler._trigger_workflow = Mock(side_effect=AssertionError("no workflow replay"))
    scheduler._execute_workflow = Mock(side_effect=AssertionError("no workflow execution"))
    scheduler._get_or_create_automation_job = Mock(
        side_effect=AssertionError("drain must not resolve or create a job")
    )
    return scheduler, service


def test_due_queued_job_is_archived_with_zero_workflow_invocation():
    job = make_job()
    scheduler, service = make_scheduler(job)

    assert scheduler._process_queued_automation_jobs() == 1

    assert len(service.archive_calls) == 1
    call = service.archive_calls[0]
    assert call["job_id"] == job.job_id
    assert call["brand_id"] == "brand-a"
    assert call["workspace_id"] == "workspace-a"
    assert call["idempotency_key"] == job.idempotency_key
    assert call["expected_status"] == JobStatus.QUEUED
    scheduler._trigger_workflow.assert_not_called()
    scheduler._execute_workflow.assert_not_called()
    scheduler._get_or_create_automation_job.assert_not_called()
    assert service.created == []


def test_held_queued_job_is_not_executed_and_not_mutated():
    job = make_job()
    scheduler, service = make_scheduler(job, archive_result=False)

    assert scheduler._process_queued_automation_jobs() == 0

    assert len(service.archive_calls) == 1
    scheduler._trigger_workflow.assert_not_called()
    scheduler._execute_workflow.assert_not_called()
    assert service.created == []


def test_future_queued_job_is_not_archived_or_executed():
    job = make_job(scheduled_for=datetime.now(timezone.utc) + timedelta(hours=2))
    scheduler, service = make_scheduler(job)

    assert scheduler._process_queued_automation_jobs() == 0
    assert service.archive_calls == []
    scheduler._trigger_workflow.assert_not_called()
    scheduler._execute_workflow.assert_not_called()


def test_workspace_mismatched_queued_job_is_skipped():
    job = make_job(workspace_id="other-workspace")
    scheduler, service = make_scheduler(job)

    assert scheduler._process_queued_automation_jobs() == 0
    assert service.archive_calls == []
    scheduler._trigger_workflow.assert_not_called()
