import asyncio

import pytest

from models.automation_job import JobStatus
from services.job_service import JobService


class FakeQuery:
    def __init__(self, client):
        self.client = client

    def select(self, columns):
        self.client.selected = columns
        return self

    def eq(self, column, value):
        self.client.filters.append((column, value))
        return self

    def order(self, column, desc=False):
        self.client.ordering = (column, desc)
        return self

    def limit(self, limit):
        self.client.limit = limit
        return self

    def execute(self):
        return type("Response", (), {"data": []})()


class FakeSupabase:
    def __init__(self):
        self.filters = []
        self.selected = None
        self.ordering = None
        self.limit = None

    def table(self, name):
        assert name == "automation_jobs"
        return FakeQuery(self)


def test_find_by_brand_applies_exact_workspace_filter():
    client = FakeSupabase()
    service = JobService(supabase_client=client)

    rows = asyncio.run(service.find_by_brand(
        "brand-a", JobStatus.QUEUED, workspace_id="workspace-a",
    ))

    assert rows == []
    assert client.filters == [
        ("brand_id", "brand-a"),
        ("workspace_id", "workspace-a"),
        ("status", JobStatus.QUEUED.value),
    ]


def test_is_slot_claimed_applies_exact_workspace_filter():
    client = FakeSupabase()
    service = JobService(supabase_client=client)

    claimed = asyncio.run(service.is_slot_claimed(
        "brand-a-2026-12-10-09-content", workspace_id="workspace-a",
    ))

    assert claimed is False
    assert client.filters == [
        ("idempotency_key", "brand-a-2026-12-10-09-content"),
        ("workspace_id", "workspace-a"),
    ]


def test_workspace_scoped_job_queries_reject_blank_scope():
    service = JobService(supabase_client=FakeSupabase())

    with pytest.raises(ValueError, match="workspace_id"):
        asyncio.run(service.find_by_brand("brand-a", workspace_id=" "))

    with pytest.raises(ValueError, match="workspace_id"):
        asyncio.run(service.is_slot_claimed("slot-a", workspace_id=" "))
