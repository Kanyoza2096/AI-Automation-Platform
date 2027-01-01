from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from models.automation_job import JobStatus, WorkflowType
from scheduler.brand_scheduler import BrandScheduler


class FakeJobService:
    def __init__(self, jobs, archive_result=True):
        self.jobs = jobs
        self.calls = []
        self.archive_calls = []
        self.archive_result = archive_result

    def archive_abandoned_unstarted_job(self, **kwargs):
        self.archive_calls.append(kwargs)
        return {"job_id": kwargs.get("job_id"), "archived": True} if self.archive_result else None

    def has_recent_provider_outage(self, **_kwargs):
        return False

    def find_by_brand(
        self, brand_id, status=None, limit=50, *, oldest_first=False,
        workspace_id=None, workflow_type=None, source=None,
    ):
        self.calls.append({
            "brand_id": brand_id,
            "status": status,
            "limit": limit,
            "oldest_first": oldest_first,
            "workspace_id": workspace_id,
            "workflow_type": workflow_type,
            "source": source,
        })
        return self.jobs


def make_job(**overrides):
    now = datetime.now(timezone.utc)
    slot = now - timedelta(hours=2)
    values = {
        "id": "db-job-default",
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


def make_scheduler(jobs):
    brand = SimpleNamespace(
        id="brand-a",
        name="Brand A",
        workspace_id="workspace-a",
        timezone="UTC",
        posting_schedule={},
        status="active",
    )
    service = FakeJobService(jobs)
    scheduler = BrandScheduler(
        brand=brand,
        ai_profile=SimpleNamespace(name="Test profile"),
        container=object(),
        job_service=service,
    )
    scheduler._trigger_workflow = Mock(return_value=True)
    return scheduler, service


def test_due_queued_scheduled_job_is_archived_not_resumed():
    job = make_job()
    scheduler, service = make_scheduler([job])

    archived = scheduler._process_queued_automation_jobs()

    assert archived == 1
    assert service.calls == [{
        "brand_id": "brand-a",
        "status": JobStatus.QUEUED,
        "limit": 50,
        "oldest_first": True,
        "workspace_id": "workspace-a",
        "workflow_type": None,
        "source": None,
    }]
    scheduler._trigger_workflow.assert_not_called()
    assert service.archive_calls == [{
        "job_id": job.job_id,
        "brand_id": "brand-a",
        "workspace_id": "workspace-a",
        "idempotency_key": job.idempotency_key,
        "expected_status": JobStatus.QUEUED,
    }]


def test_future_queued_job_is_not_started_early():
    job = make_job(scheduled_for=datetime.now(timezone.utc) + timedelta(hours=1))
    scheduler, _ = make_scheduler([job])

    assert scheduler._process_queued_automation_jobs() == 0
    scheduler._trigger_workflow.assert_not_called()
    assert _.archive_calls == []


def test_wrong_workspace_or_non_scheduled_jobs_are_not_consumed():
    wrong_workspace = make_job(job_id="wrong_workspace", workspace_id="workspace-b")
    manual = make_job(job_id="manual", source="manual")
    wrong_type = make_job(job_id="manual_publish", workflow_type=WorkflowType.MANUAL_PUBLISH)
    scheduler, _ = make_scheduler([wrong_workspace, manual, wrong_type])

    assert scheduler._process_queued_automation_jobs() == 0
    scheduler._trigger_workflow.assert_not_called()
    assert _.archive_calls == []


def test_invalid_slot_key_is_ignored():
    job = make_job(idempotency_key="brand-a-not-a-slot")
    scheduler, _ = make_scheduler([job])

    assert scheduler._process_queued_automation_jobs() == 0
    scheduler._trigger_workflow.assert_not_called()
    assert _.archive_calls == []


def test_held_queued_job_is_not_counted_as_archived():
    job = make_job()
    scheduler, service = make_scheduler([job])
    service.archive_result = False

    assert scheduler._process_queued_automation_jobs() == 0
    scheduler._trigger_workflow.assert_not_called()
    assert len(service.archive_calls) == 1


def test_missing_job_service_is_a_noop():
    brand = SimpleNamespace(
        id="brand-a", name="Brand A", workspace_id="workspace-a",
        timezone="UTC", posting_schedule={}, status="active",
    )
    scheduler = BrandScheduler(
        brand=brand, ai_profile=SimpleNamespace(name="Test"),
        container=object(), job_service=None,
    )

    assert scheduler._process_queued_automation_jobs() == 0



def test_workflow_is_not_executed_when_routing_is_disabled(monkeypatch):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ENABLED", "false")
    job = make_job()
    scheduler, service = make_scheduler([job])
    service.transition = Mock(side_effect=RuntimeError("database unavailable"))
    scheduler._trigger_workflow = BrandScheduler._trigger_workflow.__get__(
        scheduler, BrandScheduler
    )
    scheduler._distributed_lock = SimpleNamespace(
        acquire=Mock(return_value=True),
        release=Mock(),
        is_degraded_local=False,
    )
    scheduler._publish_semaphore = SimpleNamespace(
        acquire=Mock(return_value=True),
        release=Mock(),
    )
    scheduler._container = Mock()

    assert scheduler._trigger_workflow(source="manual", existing_job=job) is False
    service.transition.assert_not_called()
    scheduler._distributed_lock.acquire.assert_not_called()
    scheduler._publish_semaphore.acquire.assert_not_called()
    scheduler._container.resolve.assert_not_called()

def test_disabled_routing_holds_before_publish_lock_and_notifications(monkeypatch):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ENABLED", "false")
    job = make_job()
    scheduler, _ = make_scheduler([job])
    scheduler._trigger_workflow = BrandScheduler._trigger_workflow.__get__(
        scheduler, BrandScheduler
    )
    lock = SimpleNamespace(
        acquire=Mock(return_value=True),
        release=Mock(),
        is_degraded_local=False,
    )
    semaphore = SimpleNamespace(
        acquire=Mock(return_value=True),
        release=Mock(),
    )
    scheduler._distributed_lock = lock
    scheduler._publish_semaphore = semaphore
    scheduler._container = Mock()
    scheduler._execute_workflow = Mock()
    scheduler._emit = Mock()
    job_service = SimpleNamespace(
        transition=Mock(return_value=job),
        mark_published=Mock(),
    )
    scheduler._job_service = job_service

    assert scheduler._trigger_workflow(source="manual", existing_job=job) is False
    lock.acquire.assert_not_called()
    semaphore.acquire.assert_not_called()
    scheduler._execute_workflow.assert_not_called()
    job_service.transition.assert_not_called()
    job_service.mark_published.assert_not_called()

def test_due_manual_jobs_are_held_without_a_legacy_query(monkeypatch):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ENABLED", "false")
    job = make_job(
        job_id="manual-job",
        workflow_type=WorkflowType.MANUAL_PUBLISH,
        source="manual",
    )
    scheduler, service = make_scheduler([job])

    assert scheduler._process_queued_manual_jobs() == 0
    assert service.calls == []

def test_delegated_slot_is_not_recreated_or_retried():
    delegated = make_job(status=JobStatus.DELEGATED)
    scheduler, service = make_scheduler([])
    service.find_by_idempotency_key = Mock(return_value=delegated)

    job, signal = scheduler._get_or_create_automation_job(
        brand_id="brand-a",
        workspace_id="workspace-a",
        slot_date=delegated.scheduled_for.date().isoformat(),
        slot_hour=delegated.scheduled_for.hour,
        job_id="pub_due_slot",
        source="dead_letter_retry",
    )

    assert job is None
    assert signal == "SLOT_DELEGATED"
    service.find_by_idempotency_key.assert_called_once()

def test_scheduled_director_handoff_moves_retry_pending_job_to_delegated(monkeypatch):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ROUTE", "director")
    job = make_job(id="db-job-1", status=JobStatus.RETRY_PENDING)
    scheduler, service = make_scheduler([])
    service.find_by_idempotency_key = Mock(return_value=job)
    service.reset_to_pending = Mock(return_value=job)
    service.transition = Mock(
        side_effect=lambda current, status: (
            setattr(current, "status", status) or current
        )
    )
    scheduler._trigger_workflow = BrandScheduler._trigger_workflow.__get__(
        scheduler, BrandScheduler
    )
    scheduler._distributed_lock = SimpleNamespace(
        acquire=Mock(return_value=True),
        release=Mock(),
        is_degraded_local=False,
    )
    scheduler._publish_semaphore = SimpleNamespace(
        acquire=Mock(return_value=True),
        release=Mock(),
    )
    scheduler._emit = Mock(return_value=True)
    scheduler._container = Mock()
    monkeypatch.delenv(
        "KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False,
    )
    monkeypatch.delenv(
        "KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", raising=False,
    )

    accepted = scheduler._trigger_workflow(
        source="queued_retry",
        today=job.scheduled_for.date(),
        hour=job.scheduled_for.hour,
    )

    assert accepted is True
    assert job.status is JobStatus.DELEGATED
    service.transition.assert_called_once_with(job, JobStatus.DELEGATED)
    scheduler._emit.assert_called_once()
    assert scheduler._emit.call_args.args[0] == "director.scheduled_content_mission.requested"
    scheduler._container.resolve.assert_not_called()

def test_director_handoff_state_write_failure_keeps_slot_retryable(monkeypatch):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ROUTE", "director")
    job = make_job(id="db-job-2", status=JobStatus.RETRY_PENDING)
    scheduler, service = make_scheduler([])
    service.find_by_idempotency_key = Mock(return_value=job)
    service.reset_to_pending = Mock(return_value=job)
    service.transition = Mock(side_effect=RuntimeError("database unavailable"))
    scheduler._trigger_workflow = BrandScheduler._trigger_workflow.__get__(
        scheduler, BrandScheduler
    )
    scheduler._distributed_lock = SimpleNamespace(
        acquire=Mock(return_value=True),
        release=Mock(),
        is_degraded_local=False,
    )
    scheduler._publish_semaphore = SimpleNamespace(
        acquire=Mock(return_value=True),
        release=Mock(),
    )
    scheduler._emit = Mock(return_value=True)
    scheduler._container = Mock()
    monkeypatch.delenv(
        "KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False,
    )
    monkeypatch.delenv(
        "KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", raising=False,
    )

    accepted = scheduler._trigger_workflow(
        source="queued_retry",
        today=job.scheduled_for.date(),
        hour=job.scheduled_for.hour,
    )

    assert accepted is False
    assert job.status is JobStatus.RETRY_PENDING
    assert scheduler._emit.call_count == 1
    assert scheduler._emit.call_args.args[0] == "director.scheduled_content_mission.requested"
    scheduler._container.resolve.assert_not_called()

