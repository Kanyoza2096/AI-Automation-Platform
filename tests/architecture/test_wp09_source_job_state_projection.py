from types import SimpleNamespace

import pytest

from services.director.orchestration.store import MissionRuntimeStore


class FakeQuery:
    def __init__(self, row):
        self.row = row
        self.filters = []
        self.selected = None

    def select(self, fields):
        self.selected = fields
        return self

    def eq(self, field, value):
        self.filters.append((field, value))
        return self

    def limit(self, count):
        assert count == 1
        return self

    def execute(self):
        assert self.selected == (
            "id,job_id,workspace_id,brand_id,idempotency_key,status,"
            "platform_post_id,result,updated_at"
        )
        assert self.filters == [
            ("id", "automation-job-a"),
            ("workspace_id", "workspace-a"),
            ("brand_id", "brand-a"),
            ("idempotency_key", "scheduled-content:slot-a"),
        ]
        return SimpleNamespace(data=[self.row] if self.row else [])


class FakeSupabase:
    def __init__(self, row):
        self.query = FakeQuery(row)

    def table(self, name):
        assert name == "automation_jobs"
        return self.query


class FakeDirectorStore:
    def __init__(self, row):
        self.supabase = FakeSupabase(row)

    async def _execute_with_retry(self, _operation, fn):
        return fn()


@pytest.mark.asyncio
async def test_source_automation_job_read_is_bound_to_exact_workspace_brand_and_slot():
    row = {
        "id": "automation-job-a",
        "job_id": "scheduler-job-a",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "idempotency_key": "scheduled-content:slot-a",
        "status": "DELEGATED",
        "platform_post_id": None,
        "result": '{"director_delegation":{"status":"received"}}',
        "updated_at": "2026-12-15T10:00:00Z",
    }
    store = MissionRuntimeStore(FakeDirectorStore(row))

    result = await store.get_source_automation_job(
        automation_job_id="automation-job-a",
        workspace_id="workspace-a",
        brand_id="brand-a",
        idempotency_key="scheduled-content:slot-a",
    )

    assert result == {
        "id": "automation-job-a",
        "job_id": "scheduler-job-a",
        "status": "DELEGATED",
        "platform_post_id": None,
        "result": {"director_delegation": {"status": "received"}},
        "updated_at": "2026-12-15T10:00:00Z",
    }


@pytest.mark.asyncio
async def test_source_automation_job_read_returns_unknown_for_missing_exact_identity():
    store = MissionRuntimeStore(FakeDirectorStore(None))

    result = await store.get_source_automation_job(
        automation_job_id="automation-job-a",
        workspace_id="workspace-a",
        brand_id="brand-a",
        idempotency_key="scheduled-content:slot-a",
    )

    assert result is None


@pytest.mark.asyncio
async def test_source_automation_job_read_rejects_incomplete_identity():
    store = MissionRuntimeStore(FakeDirectorStore(None))

    with pytest.raises(ValueError, match="source_automation_job_identity_required"):
        await store.get_source_automation_job(
            automation_job_id="automation-job-a",
            workspace_id="workspace-a",
            brand_id="",
            idempotency_key="scheduled-content:slot-a",
        )
