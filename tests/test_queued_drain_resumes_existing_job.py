"""Prove the QUEUED drain resumes the durable job instead of recreating it.

The drain passes only the slot to ``_trigger_workflow``. These tests assert the
existing QUEUED row is re-read by its idempotency key, transitioned, and run
through the idempotent workflow with the row's own job identity, and that no
new job is created and no CREATED-recovery path is invoked.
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


class DurableJobService:
    """Minimal durable JobService double for the queued drain path."""

    def __init__(self, job):
        self.job = job
        self.transitions = []
        self.created = []
        self.published = []
        self.recovery_calls = []

    def find_by_brand(self, brand_id, status=None, limit=50, **_kwargs):
        return [self.job]

    def has_recent_provider_outage(self, **_kwargs):
        return False

    def find_by_idempotency_key(self, key, *, brand_id, workspace_id):
        return self.job if key == self.job.idempotency_key else None

    def create_scheduled_job(self, **kwargs):
        self.created.append(kwargs)
        raise AssertionError("queued drain must not create a new job")

    def transition(self, job, status):
        self.transitions.append((job.job_id, status))
        return job

    def mark_published(self, job, **kwargs):
        self.published.append((job.job_id, kwargs))
        return job

    def recover_unstarted_created_scheduled_job(self, **kwargs):
        self.recovery_calls.append(kwargs)
        raise AssertionError("queued drain must not invoke CREATED recovery")


def make_scheduler(job):
    brand = SimpleNamespace(
        id="brand-a", name="Brand A", workspace_id="workspace-a",
        timezone="UTC", posting_schedule={}, status="active",
    )
    service = DurableJobService(job)
    scheduler = BrandScheduler(
        brand=brand, ai_profile=SimpleNamespace(name="Test profile"),
        container=Mock(), job_service=service,
    )
    scheduler._distributed_lock = SimpleNamespace(
        acquire=Mock(return_value=True), release=Mock(), is_degraded_local=False,
    )
    scheduler._publish_semaphore = SimpleNamespace(
        acquire=Mock(return_value=True), release=Mock(),
    )
    scheduler._container.resolve.return_value = lambda **kwargs: object()
    scheduler._emit = Mock()
    scheduler._emit_dashboard = Mock()
    scheduler._notify_webhooks = Mock()
    scheduler._metrics.record_publish_success = Mock()
    return scheduler, service


def test_queued_drain_executes_the_existing_job_with_its_own_identity():
    job = make_job()
    scheduler, service = make_scheduler(job)
    captured = {}

    def fake_execute(workflow, wf_kwargs):
        captured.update(wf_kwargs)
        return SimpleNamespace(steps=[
            SimpleNamespace(step_name="select_topic", ok=True, output={"topic": "Test"}),
            SimpleNamespace(
                step_name="publish", ok=True,
                output={"ok": True, "status": "published", "post_id": "provider-post-1"},
            ),
        ])

    scheduler._execute_workflow = fake_execute

    assert scheduler._process_queued_automation_jobs() == 1

    assert service.created == []
    assert service.recovery_calls == []
    assert service.transitions == [(job.job_id, JobStatus.RUNNING)]
    assert captured["job_id"] == job.job_id
    assert captured["publish_idempotency_key"] == job.idempotency_key
    assert captured["source"] == "queued_retry"
    assert service.published[0][0] == job.job_id


def test_queued_drain_holds_when_the_slot_is_no_longer_queued():
    job = make_job()
    scheduler, service = make_scheduler(job)
    scheduler._execute_workflow = Mock(side_effect=AssertionError("must not run"))

    # The re-read by idempotency key sees a terminal/claimed slot.
    service.find_by_idempotency_key = lambda *a, **k: None

    assert scheduler._process_queued_automation_jobs() == 0
    assert service.created == []
    assert service.transitions == []
    scheduler._execute_workflow.assert_not_called()
