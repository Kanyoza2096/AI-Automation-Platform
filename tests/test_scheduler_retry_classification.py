from scheduler.brand_scheduler import _workflow_failure_is_retryable


def test_ai_validation_failure_is_not_retried():
    evidence = {
        "failed_steps": [
            {"step": "generate_content", "error_code": "AI_VALIDATION_ERROR"}
        ]
    }
    assert _workflow_failure_is_retryable(evidence) is False


def test_editorial_quality_rejection_is_not_retried():
    evidence = {
        "failed_steps": [
            {"step": "validate_content", "error_code": "editorial_quality_gate_rejected"}
        ]
    }
    assert _workflow_failure_is_retryable(evidence) is False


def test_transient_or_unclassified_failure_remains_retryable():
    evidence = {
        "failed_steps": [
            {"step": "knowledge_context", "error_code": "database_timeout"}
        ]
    }
    assert _workflow_failure_is_retryable(evidence) is True


def test_empty_failure_evidence_fails_closed():
    assert _workflow_failure_is_retryable({"failed_steps": []}) is False


def test_new_nature_missing_scripture_context_is_not_retried_unchanged():
    evidence = {
        "failed_steps": [
            {
                "step": "knowledge_context",
                "error_code": "new_nature_scripture_context_unavailable",
            }
        ]
    }
    assert _workflow_failure_is_retryable(evidence) is False


def test_transient_knowledge_context_failure_remains_retryable():
    evidence = {
        "failed_steps": [
            {
                "step": "knowledge_context",
                "error_code": "knowledge_context_transient_failure",
            }
        ]
    }
    assert _workflow_failure_is_retryable(evidence) is True


def test_archived_scheduled_slot_is_terminal_before_job_recreation():
    from types import SimpleNamespace

    from scheduler.brand_scheduler import BrandScheduler

    class ArchiveAwareJobService:
        async def find_archived_by_idempotency_key(
            self, idempotency_key, *, brand_id, workspace_id
        ):
            assert idempotency_key == "brand-a-2026-12-05-16-content"
            assert brand_id == "brand-a"
            assert workspace_id == "workspace-a"
            return {"job_id": "pub_20261205_archived"}

        async def find_by_idempotency_key(self, _idempotency_key, **_scope):
            raise AssertionError("archived slot must not be queried as a live job")

    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(id="brand-a", name="Brand A")
    scheduler._job_service = ArchiveAwareJobService()

    job, signal = scheduler._get_or_create_automation_job(
        brand_id="brand-a",
        workspace_id="workspace-a",
        slot_date="2026-12-05",
        slot_hour=16,
        job_id="dlq-retry",
        source="dead_letter_retry",
    )

    assert job is None
    assert signal == "SLOT_TERMINAL"


def test_stale_dead_letter_slot_uses_only_evidence_gated_same_job_recovery():
    from types import SimpleNamespace

    from scheduler.brand_scheduler import BrandScheduler

    original = SimpleNamespace(
        id="row-1",
        job_id="pub_safe",
        idempotency_key="brand-a-2026-12-07-11-content",
        status=__import__("models.automation_job", fromlist=["JobStatus"]).JobStatus.STALE,
        brand_id="brand-a",
        workspace_id="workspace-a",
    )
    recovered = SimpleNamespace(
        id="row-1",
        job_id="pub_safe",
        idempotency_key="brand-a-2026-12-07-11-content",
        status=__import__("models.automation_job", fromlist=["JobStatus"]).JobStatus.QUEUED,
        brand_id="brand-a",
        workspace_id="workspace-a",
    )

    class JobServiceStub:
        called = None

        async def find_by_idempotency_key(self, key, *, brand_id, workspace_id):
            assert key == original.idempotency_key
            assert brand_id == "brand-a"
            assert workspace_id == "workspace-a"
            return original

        async def recover_safe_pre_publish_stale_job(self, **kwargs):
            self.called = kwargs
            return recovered

    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(id="brand-a", name="Brand A")
    scheduler._job_service = JobServiceStub()

    job, signal = scheduler._get_or_create_automation_job(
        brand_id="brand-a",
        workspace_id="workspace-a",
        slot_date="2026-12-07",
        slot_hour=11,
        job_id="retry-request",
        source="dead_letter_retry",
    )

    assert job is recovered
    assert signal == original.idempotency_key
    assert scheduler._job_service.called == {
        "job_id": "pub_safe",
        "brand_id": "brand-a",
        "workspace_id": "workspace-a",
        "idempotency_key": original.idempotency_key,
    }


def test_regular_scheduled_slot_does_not_recover_stale_job():
    from types import SimpleNamespace

    from models.automation_job import JobStatus
    from scheduler.brand_scheduler import BrandScheduler

    stale = SimpleNamespace(
        id="row-1",
        job_id="pub_stale",
        idempotency_key="brand-a-2026-12-07-11-content",
        status=JobStatus.STALE,
        brand_id="brand-a",
        workspace_id="workspace-a",
    )

    class JobServiceStub:
        async def find_by_idempotency_key(self, _key, *, brand_id, workspace_id):
            assert brand_id == "brand-a"
            assert workspace_id == "workspace-a"
            return stale

        async def recover_safe_pre_publish_stale_job(self, **_kwargs):
            raise AssertionError("only DLQ reconciliation may request stale recovery")

    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(id="brand-a", name="Brand A")
    scheduler._job_service = JobServiceStub()

    job, signal = scheduler._get_or_create_automation_job(
        brand_id="brand-a",
        workspace_id="workspace-a",
        slot_date="2026-12-07",
        slot_hour=11,
        job_id="ordinary-scheduled-run",
        source="scheduled",
    )

    assert job is None
    assert signal is None


def test_ineligible_stale_dead_letter_slot_returns_held_signal():
    from types import SimpleNamespace

    from models.automation_job import JobStatus
    from scheduler.brand_scheduler import BrandScheduler

    stale = SimpleNamespace(
        id="row-1",
        job_id="pub_ambiguous",
        idempotency_key="brand-a-2026-12-07-11-content",
        status=JobStatus.STALE,
        brand_id="brand-a",
        workspace_id="workspace-a",
    )

    class JobServiceStub:
        async def find_by_idempotency_key(self, _key, *, brand_id, workspace_id):
            assert brand_id == "brand-a"
            assert workspace_id == "workspace-a"
            return stale

        async def recover_safe_pre_publish_stale_job(self, **_kwargs):
            return None

    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(id="brand-a", name="Brand A")
    scheduler._job_service = JobServiceStub()

    job, signal = scheduler._get_or_create_automation_job(
        brand_id="brand-a",
        workspace_id="workspace-a",
        slot_date="2026-12-07",
        slot_hour=11,
        job_id="retry-request",
        source="dead_letter_retry",
    )

    assert job is None
    assert signal == "STALE_HELD"


def test_abandoned_created_scheduled_slot_is_archived_not_requeued():
    from types import SimpleNamespace

    from models.automation_job import JobStatus
    from scheduler.brand_scheduler import BrandScheduler

    original = SimpleNamespace(
        id="row-created",
        job_id="pub-created",
        idempotency_key="brand-a-2026-12-08-20-content",
        status=JobStatus.CREATED,
        brand_id="brand-a",
        workspace_id="workspace-a",
    )

    class JobServiceStub:
        called = None

        async def find_by_idempotency_key(self, key, *, brand_id, workspace_id):
            assert key == original.idempotency_key
            assert brand_id == "brand-a"
            assert workspace_id == "workspace-a"
            return original

        async def archive_abandoned_unstarted_job(self, **kwargs):
            self.called = kwargs
            return {"job_id": original.job_id, "archived": True}

    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(id="brand-a", name="Brand A")
    scheduler._job_service = JobServiceStub()

    job, signal = scheduler._get_or_create_automation_job(
        brand_id="brand-a",
        workspace_id="workspace-a",
        slot_date="2026-12-08",
        slot_hour=20,
        job_id="scheduled-recovery",
        source="scheduled",
    )

    # Terminal slot: no job is returned, so no workflow can be started.
    assert job is None
    assert signal == "SLOT_TERMINAL"
    assert scheduler._job_service.called == {
        "job_id": "pub-created",
        "brand_id": "brand-a",
        "workspace_id": "workspace-a",
        "idempotency_key": original.idempotency_key,
        "expected_status": JobStatus.CREATED,
    }


def test_created_slot_stays_held_when_recovery_has_no_proof():
    from types import SimpleNamespace

    from models.automation_job import JobStatus
    from scheduler.brand_scheduler import BrandScheduler

    existing = SimpleNamespace(
        id="row-created",
        job_id="pub-created",
        idempotency_key="brand-a-2026-12-08-20-content",
        status=JobStatus.CREATED,
        brand_id="brand-a",
        workspace_id="workspace-a",
    )

    class JobServiceStub:
        async def find_by_idempotency_key(self, *_args, **_kwargs):
            return existing

        async def archive_abandoned_unstarted_job(self, **_kwargs):
            return None

    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(id="brand-a", name="Brand A")
    scheduler._job_service = JobServiceStub()

    job, signal = scheduler._get_or_create_automation_job(
        brand_id="brand-a",
        workspace_id="workspace-a",
        slot_date="2026-12-08",
        slot_hour=20,
        job_id="scheduled-recovery",
        source="scheduled",
    )

    assert job is None
    assert signal == "CREATED_HELD"


def test_archived_slot_blocks_normal_scheduled_and_queued_retry_recreation():
    from types import SimpleNamespace

    from scheduler.brand_scheduler import BrandScheduler

    class ArchiveAwareJobService:
        def __init__(self):
            self.archive_calls = []
            self.live_lookup_calls = 0
            self.create_calls = 0

        async def find_archived_by_idempotency_key(
            self, idempotency_key, *, brand_id, workspace_id
        ):
            self.archive_calls.append((idempotency_key, brand_id, workspace_id))
            return {
                "job_id": "pub_20261205_archived",
                "archive_reason": "abandoned_unstarted_created",
            }

        async def find_by_idempotency_key(self, *_args, **_kwargs):
            self.live_lookup_calls += 1
            raise AssertionError("an archived slot must not be looked up or recreated")

        async def create_scheduled_job(self, **_kwargs):
            self.create_calls += 1
            raise AssertionError("an archived slot must never create a replacement job")

    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(id="brand-a", name="Brand A")
    scheduler._job_service = ArchiveAwareJobService()

    for source in ("scheduled", "queued_retry", "dead_letter_retry"):
        job, signal = scheduler._get_or_create_automation_job(
            brand_id="brand-a",
            workspace_id="workspace-a",
            slot_date="2026-12-05",
            slot_hour=16,
            job_id=f"{source}-duplicate",
            source=source,
        )
        assert job is None
        assert signal == "SLOT_TERMINAL"

    assert scheduler._job_service.archive_calls == [
        ("brand-a-2026-12-05-16-content", "brand-a", "workspace-a"),
        ("brand-a-2026-12-05-16-content", "brand-a", "workspace-a"),
        ("brand-a-2026-12-05-16-content", "brand-a", "workspace-a"),
    ]
    assert scheduler._job_service.live_lookup_calls == 0
    assert scheduler._job_service.create_calls == 0
