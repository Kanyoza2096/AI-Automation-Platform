"""Regression tests for the selectable routine BrandScheduler / Director routes.

The default route is the established BrandScheduler workflow. Director mission
routing remains an explicit opt-in, and a separate global publishing switch
holds both routes.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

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
    scheduler._container = Mock()
    scheduler._emit = Mock()
    scheduler._metrics = SimpleNamespace(retry_attempts_total=0)
    return scheduler


def _enable_director_routing(monkeypatch):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ROUTE", "director")
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", raising=False)


def _disable_director_routing(monkeypatch):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ROUTE", "director")
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ENABLED", "true")
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", "false")


# -- Enabled path: manual content is fenced toward Director intake ------------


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


# -- Disabled path: every entry point is a safe hold, never legacy publish ----


def test_disabled_trigger_workflow_holds_before_any_side_effect(monkeypatch):
    _disable_director_routing(monkeypatch)
    scheduler = _scheduler()
    scheduler._job_service = Mock()

    accepted = scheduler._trigger_workflow(source="scheduled", today=None, hour=None)

    assert accepted is False
    scheduler._distributed_lock.acquire.assert_not_called()
    scheduler._publish_semaphore.acquire.assert_not_called()
    scheduler._job_service.find_by_idempotency_key.assert_not_called()
    scheduler._job_service.create.assert_not_called()
    scheduler._container.resolve.assert_not_called()
    scheduler._emit.assert_not_called()


def test_disabled_trigger_workflow_holds_for_manual_source(monkeypatch):
    _disable_director_routing(monkeypatch)
    scheduler = _scheduler()
    scheduler._job_service = Mock()

    assert scheduler._trigger_workflow(source="manual") is False
    scheduler._distributed_lock.acquire.assert_not_called()
    scheduler._publish_semaphore.acquire.assert_not_called()
    scheduler._container.resolve.assert_not_called()


def test_disabled_dead_letter_retry_holds_before_claiming(monkeypatch):
    _disable_director_routing(monkeypatch)
    scheduler = _scheduler()
    scheduler._dead_letter_queue = Mock()

    scheduler._retry_dead_letter_queue()

    scheduler._dead_letter_queue.pop_retryable.assert_not_called()
    scheduler._dead_letter_queue.ack.assert_not_called()
    scheduler._dead_letter_queue.reschedule.assert_not_called()


def test_disabled_queued_manual_jobs_hold_without_reading(monkeypatch):
    _disable_director_routing(monkeypatch)
    scheduler = _scheduler()
    scheduler._job_service = Mock()

    assert scheduler._process_queued_manual_jobs() == 0
    scheduler._job_service.find_by_brand.assert_not_called()


def test_disabled_trigger_manual_holds_without_creating_a_job(monkeypatch):
    _disable_director_routing(monkeypatch)
    scheduler = _scheduler()
    scheduler._job_service = Mock()

    result = scheduler.trigger_manual()

    assert result["ok"] is False
    assert result["reason_code"] == "director_content_routing_disabled"
    scheduler._job_service.create_manual_job.assert_not_called()
    scheduler._job_service.create.assert_not_called()


def test_disabled_scheduled_posts_hold_before_claiming(monkeypatch):
    _disable_director_routing(monkeypatch)
    scheduler = _scheduler()
    scheduler._job_service = Mock()
    scheduler._supabase_circuit = Mock(is_open=False)
    fake_client = Mock()
    monkeypatch.setattr(
        "services.supabase.supabase_service",
        SimpleNamespace(client=fake_client),
    )

    scheduler._check_scheduled_posts()

    fake_client.table.assert_not_called()
    fake_client.rpc.assert_not_called()


def test_disabled_schedule_tick_holds_before_slot_work(monkeypatch):
    _disable_director_routing(monkeypatch)
    scheduler = _scheduler()
    scheduler.timezone = SimpleNamespace()
    scheduler._fired_slots = set()
    scheduler._trigger_workflow = Mock()
    scheduler._trigger_news = Mock()

    scheduler._check_schedule()

    scheduler._trigger_workflow.assert_not_called()
    scheduler._trigger_news.assert_not_called()


# -- API regressions: both manual endpoints hold, never call the scheduler ----


class _FakeRepo:
    def __init__(self, value):
        self.find_by_id = Mock(return_value=value)


class _FakeContainer:
    def __init__(self, brand, profile):
        from repositories.ai_profile_repository import AIProfileRepository
        from repositories.brand_repository import BrandRepository

        self._map = {
            BrandRepository: _FakeRepo(brand),
            AIProfileRepository: _FakeRepo(profile),
        }

    def resolve(self, cls):
        return self._map[cls]

    def try_resolve(self, cls):
        raise AssertionError(f"legacy scheduler manager must not be resolved: {cls}")


def _brand():
    return SimpleNamespace(
        id=BRAND_ID,
        name="Test Brand",
        workspace_id="workspace-a",
        status="active",
        ai_profile_id="profile-1",
    )


def _request(workspace_id="workspace-a"):
    return SimpleNamespace(
        state=SimpleNamespace(
            request_context=SimpleNamespace(workspace_id=workspace_id),
        ),
        headers={"Idempotency-Key": "request-key-1"},
    )


def _assert_held(response):
    assert response.status_code == 409
    payload = json.loads(response.body)
    assert payload["ok"] is False
    assert "disabled" in payload["error"].lower()


@pytest.mark.asyncio
async def test_workflow_trigger_endpoint_holds_when_disabled(monkeypatch):
    _disable_director_routing(monkeypatch)
    from api.routers.workflows import workflow_trigger

    container = _FakeContainer(
        _brand(), SimpleNamespace(name="profile", workspace_id="workspace-a")
    )
    response = await workflow_trigger(
        request=_request(),
        body={"brand_id": BRAND_ID},
        container=container,
        _auth=SimpleNamespace(workspace_id="workspace-a"),
    )

    _assert_held(response)


@pytest.mark.asyncio
async def test_bot_post_endpoint_holds_when_disabled(monkeypatch):
    _disable_director_routing(monkeypatch)
    from api.routers.bot_control import force_post

    container = _FakeContainer(
        _brand(), SimpleNamespace(name="profile", workspace_id="workspace-a")
    )
    response = await force_post(
        request=_request(),
        body={"brand_id": BRAND_ID},
        container=container,
        _auth=SimpleNamespace(workspace_id="workspace-a"),
    )

    _assert_held(response)


def test_routine_publishing_defaults_to_brand_scheduler(monkeypatch):
    monkeypatch.delenv("KDO_CONTENT_PUBLISHING_ROUTE", raising=False)
    from services.content_routing import content_publishing_route

    assert content_publishing_route() == "brand_scheduler"


def test_default_manual_route_persists_one_durable_job(monkeypatch):
    from models.automation_job import JobStatus

    monkeypatch.delenv("KDO_CONTENT_PUBLISHING_ROUTE", raising=False)
    scheduler = _scheduler()
    job = SimpleNamespace(status=JobStatus.QUEUED, job_id="manual-job-1")
    scheduler._job_service = Mock()
    scheduler._job_service.create_manual_job.return_value = job

    result = scheduler.trigger_manual(idempotency_key="same-request")

    assert result["ok"] is True
    assert result["queued"] is True
    assert result["job_id"] == "manual-job-1"
    scheduler._job_service.create_manual_job.assert_called_once()
    kwargs = scheduler._job_service.create_manual_job.call_args.kwargs
    assert kwargs["brand_id"] == BRAND_ID
    assert kwargs["workspace_id"] == "workspace-a"
    assert kwargs["idempotency_key"] == "same-request"


def test_retry_pending_manual_job_is_requeued_before_returning(monkeypatch):
    from models.automation_job import JobStatus

    monkeypatch.delenv("KDO_CONTENT_PUBLISHING_ROUTE", raising=False)
    scheduler = _scheduler()
    retry_job = SimpleNamespace(status=JobStatus.RETRY_PENDING, job_id="manual-job-retry")
    queued_job = SimpleNamespace(status=JobStatus.QUEUED, job_id="manual-job-retry")
    scheduler._job_service = Mock()
    scheduler._job_service.create_manual_job.return_value = retry_job
    scheduler._job_service.reset_to_pending.return_value = queued_job

    result = scheduler.trigger_manual(idempotency_key="retry-key")

    assert result["ok"] is True
    assert result["queued"] is True
    assert result["status"] == JobStatus.QUEUED.value
    scheduler._job_service.reset_to_pending.assert_called_once_with("manual-job-retry")


def test_default_manual_workflow_reaches_brand_scheduler_lock(monkeypatch):
    monkeypatch.delenv("KDO_CONTENT_PUBLISHING_ROUTE", raising=False)
    scheduler = _scheduler()
    scheduler._distributed_lock.acquire.return_value = False

    assert scheduler._trigger_workflow(source="manual") is False
    scheduler._distributed_lock.acquire.assert_called_once_with(require_distributed=True)


class _FakePublishingContainer(_FakeContainer):
    def __init__(self, brand, profile, manager):
        super().__init__(brand, profile)
        from scheduler.brand_scheduler import BrandSchedulerManager
        self._map[BrandSchedulerManager] = manager

    def try_resolve(self, cls):
        return self._map.get(cls)

    def resolve(self, cls):
        return self._map[cls]


@pytest.mark.asyncio
async def test_workflow_trigger_uses_brand_scheduler_by_default(monkeypatch):
    monkeypatch.delenv("KDO_CONTENT_PUBLISHING_ROUTE", raising=False)
    from api.routers.workflows import workflow_trigger

    manager = SimpleNamespace(
        set_container=Mock(),
        trigger_for_brand=AsyncMock(return_value={
            "ok": True, "queued": True, "status": "QUEUED", "job_id": "manual-job-2",
        }),
    )
    container = _FakePublishingContainer(
        _brand(), SimpleNamespace(name="profile", workspace_id="workspace-a"), manager
    )
    response = await workflow_trigger(
        request=_request(),
        body={"brand_id": BRAND_ID},
        container=container,
        _auth=SimpleNamespace(workspace_id="workspace-a"),
    )

    payload = json.loads(response.body)
    assert response.status_code == 202
    assert payload["ok"] is True
    assert payload["publishing_route"] == "brand_scheduler"
    manager.set_container.assert_called_once_with(container)
    manager.trigger_for_brand.assert_awaited_once_with(
        BRAND_ID, idempotency_key="request-key-1"
    )


@pytest.mark.asyncio
async def test_bot_post_uses_brand_scheduler_by_default(monkeypatch):
    monkeypatch.delenv("KDO_CONTENT_PUBLISHING_ROUTE", raising=False)
    from api.routers.bot_control import force_post

    manager = SimpleNamespace(
        set_container=Mock(),
        trigger_for_brand=AsyncMock(return_value={
            "ok": True, "queued": True, "status": "QUEUED", "job_id": "manual-job-3",
        }),
    )
    container = _FakePublishingContainer(
        _brand(), SimpleNamespace(name="profile", workspace_id="workspace-a"), manager
    )
    response = await force_post(
        request=_request(),
        body={"brand_id": BRAND_ID},
        container=container,
        _auth=SimpleNamespace(workspace_id="workspace-a"),
    )

    payload = json.loads(response.body)
    assert response.status_code == 202
    assert payload["ok"] is True
    assert payload["publishing_route"] == "brand_scheduler"
    manager.set_container.assert_called_once_with(container)
    manager.trigger_for_brand.assert_awaited_once_with(
        BRAND_ID, idempotency_key="request-key-1"
    )


def test_routine_scheduled_workflow_requires_a_durable_slot_identity(monkeypatch):
    monkeypatch.delenv("KDO_CONTENT_PUBLISHING_ROUTE", raising=False)
    scheduler = _scheduler()

    assert scheduler._trigger_workflow(source="scheduled") is False
    scheduler._distributed_lock.acquire.assert_not_called()
    scheduler._publish_semaphore.acquire.assert_not_called()
    scheduler._container.resolve.assert_not_called()
