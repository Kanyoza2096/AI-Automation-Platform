from models.automation_job import (
    ACTIVE_STATES,
    TERMINAL_STATES,
    AutomationJob,
    JobStatus,
)


def test_queued_job_transitions_to_explicit_director_delegated_state():
    job = AutomationJob(
        job_id="pub-director-delegation",
        idempotency_key="brand-a-2026-12-14-09-content",
        workspace_id="workspace-a",
        brand_id="brand-a",
        status=JobStatus.QUEUED,
    )

    assert job.transition_to(JobStatus.DELEGATED) is True
    assert job.status is JobStatus.DELEGATED
    assert job.started_at is None
    assert job.completed_at is None
    assert JobStatus.DELEGATED in ACTIVE_STATES
    assert JobStatus.DELEGATED not in TERMINAL_STATES


def test_delegated_job_is_not_requeued_or_marked_published_implicitly():
    job = AutomationJob(
        job_id="pub-director-delegation",
        idempotency_key="brand-a-2026-12-14-09-content",
        workspace_id="workspace-a",
        brand_id="brand-a",
        status=JobStatus.DELEGATED,
    )

    assert job.transition_to(JobStatus.QUEUED) is False
    assert job.status is JobStatus.DELEGATED
    assert job.completed_at is None


def test_delegated_job_can_be_reconciled_to_terminal_outcome():
    job = AutomationJob(
        job_id="pub-director-delegation",
        idempotency_key="brand-a-2026-12-14-09-content",
        workspace_id="workspace-a",
        brand_id="brand-a",
        status=JobStatus.DELEGATED,
    )

    assert job.transition_to(JobStatus.PUBLISHED) is True
    assert job.completed_at is not None
    assert job.status is JobStatus.PUBLISHED


def test_scheduler_created_job_can_be_durably_delegated_to_director():
    job = AutomationJob(
        job_id="pub-scheduled-director-delegation",
        idempotency_key="brand-a-2026-12-16-15-content",
        workspace_id="workspace-a",
        brand_id="brand-a",
        status=JobStatus.CREATED,
    )

    assert job.transition_to(JobStatus.DELEGATED) is True
    assert job.status is JobStatus.DELEGATED
    assert job.started_at is None
    assert job.completed_at is None
    assert JobStatus.DELEGATED in ACTIVE_STATES
    assert JobStatus.DELEGATED not in TERMINAL_STATES
