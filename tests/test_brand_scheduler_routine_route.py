"""Regression coverage for the default routine BrandScheduler route."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from models.automation_job import JobStatus, WorkflowType
from scheduler.brand_scheduler import BrandScheduler


def test_scheduled_posts_route_reuses_one_workspace_scoped_source_job(monkeypatch):
    monkeypatch.delenv("KDO_CONTENT_PUBLISHING_ROUTE", raising=False)
    monkeypatch.delenv("KDO_CONTENT_PUBLISHING_ENABLED", raising=False)

    scheduled_for = datetime.now(timezone.utc) - timedelta(days=1)
    post_row = {
        "id": "scheduled-post-a",
        "caption": "A grounded post",
        "brand_id": "brand-a",
        "workspace_id": "workspace-a",
        "scheduled_for": scheduled_for.isoformat(),
        "status": "processing",
    }
    query_result = SimpleNamespace(data=[post_row])

    class Query:
        def select(self, *_args, **_kwargs):
            return self

        def order(self, *_args, **_kwargs):
            return self

        def eq(self, *_args, **_kwargs):
            return self

        def lte(self, *_args, **_kwargs):
            return self

        def limit(self, *_args, **_kwargs):
            return self

        def update(self, *_args, **_kwargs):
            return self

        def execute(self):
            return query_result

    class Rpc:
        def __init__(self, data):
            self.data = data

        def execute(self):
            return SimpleNamespace(data=self.data)

    class Client:
        def table(self, name):
            assert name == "scheduled_posts"
            return Query()

        def rpc(self, name, _params):
            if name == "recover_scheduled_post_claims":
                return Rpc([])
            if name == "claim_scheduled_post":
                return Rpc([post_row])
            raise AssertionError(f"unexpected RPC: {name}")

    from services import supabase as supabase_module

    monkeypatch.setattr(
        supabase_module,
        "supabase_service",
        SimpleNamespace(client=Client()),
    )

    job = SimpleNamespace(
        id="job-row-a",
        job_id="scheduled-job-a",
        brand_id="brand-a",
        workspace_id="workspace-a",
        source="scheduled",
        workflow_type=WorkflowType.CONTENT_PUBLISH,
        status=JobStatus.CREATED,
        idempotency_key="scheduled-post-key-a",
    )
    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(
        id="brand-a",
        workspace_id="workspace-a",
        name="Brand A",
        status="active",
        platform="facebook",
    )
    scheduler._job_service = Mock()
    scheduler._job_service.create_scheduled_post_job.return_value = job
    scheduler._supabase_circuit = SimpleNamespace(
        is_open=False,
        record_success=Mock(),
        record_failure=Mock(),
    )
    scheduler.timezone = timezone.utc
    scheduler.timezone_name = "UTC"
    scheduler._worker_id = "scheduler-test-worker"
    scheduler._trigger_workflow = Mock(return_value=True)

    scheduler._check_scheduled_posts_brand_scheduler()

    scheduler._job_service.create_scheduled_post_job.assert_called_once()
    create_args = scheduler._job_service.create_scheduled_post_job.call_args.kwargs
    assert create_args["workspace_id"] == "workspace-a"
    assert create_args["brand_id"] == "brand-a"
    assert create_args["source_record_id"] == "scheduled-post-a"
    assert create_args["job_id"] == "scheduled-job-a"
    scheduler._trigger_workflow.assert_called_once()
    assert scheduler._trigger_workflow.call_args.kwargs["existing_job"] is job
    assert scheduler._trigger_workflow.call_args.kwargs["scheduled_post_id"] == "scheduled-post-a"
