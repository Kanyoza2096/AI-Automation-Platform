"""Regression tests for tenant context on job lifecycle events."""

import asyncio
from types import SimpleNamespace

import pytest

from models.automation_job import AutomationJob, JobStatus
from services.job_service import JobService


class RecordingEventBus:
    def __init__(self):
        self.events = []

    async def publish(self, name, payload):
        self.events.append((name, payload))


class FakeQuery:
    def __init__(self, row):
        self.row = dict(row)
        self.filters = []
        self.update_data = None

    def insert(self, _data):
        return self

    def update(self, data):
        self.update_data = dict(data)
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def execute(self):
        for key, value in self.filters:
            if key == "status" and str(self.row.get("status")) != str(value):
                return SimpleNamespace(data=[])
        if self.update_data is not None:
            self.row.update(self.update_data)
        return SimpleNamespace(data=[self.row])


class FakeClient:
    def __init__(self, row):
        self.row = row

    def table(self, _name):
        return FakeQuery(self.row)


@pytest.mark.parametrize("creation", ["scheduled", "manual"])
def test_job_created_event_includes_workspace_id(monkeypatch, creation):
    async def run():
        if creation == "scheduled":
            row = AutomationJob.for_scheduled_slot(
                brand_id="brand-1",
                workspace_id="workspace-42",
                slot_date="2026-11-13",
                slot_hour=9,
                job_id="job-scheduled",
            ).to_db_dict()
        else:
            row = AutomationJob.for_manual_trigger(
                brand_id="brand-1",
                workspace_id="workspace-42",
                job_id="job-manual",
            ).to_db_dict()

        bus = RecordingEventBus()
        service = JobService(supabase_client=FakeClient(row), event_bus=bus)
        if creation == "scheduled":
            await service.create_scheduled_job(
                brand_id="brand-1",
                workspace_id="workspace-42",
                slot_date="2026-11-13",
                slot_hour=9,
                job_id="job-scheduled",
            )
        else:
            await service.create_manual_job(
                brand_id="brand-1",
                workspace_id="workspace-42",
                job_id="job-manual",
            )

        name, payload = bus.events[0]
        assert name == "job.created"
        assert payload["workspace_id"] == "workspace-42"

    asyncio.run(run())


def test_job_status_changed_event_includes_workspace_id():
    async def run():
        job = AutomationJob.for_manual_trigger(
            brand_id="brand-1",
            workspace_id="workspace-42",
            job_id="job-transition",
        )
        job.status = JobStatus.QUEUED
        bus = RecordingEventBus()
        service = JobService(
            supabase_client=FakeClient(job.to_db_dict()),
            event_bus=bus,
        )

        await service.transition(job, JobStatus.RUNNING)

        name, payload = bus.events[0]
        assert name == "job.status_changed"
        assert payload["workspace_id"] == "workspace-42"
        assert payload["old_status"] == "QUEUED"
        assert payload["new_status"] == "RUNNING"

    asyncio.run(run())


def test_scheduled_slot_converts_brand_wall_clock_to_utc():
    job = AutomationJob.for_scheduled_slot(
        brand_id="brand-1",
        workspace_id="workspace-42",
        slot_date="2026-11-13",
        slot_hour=9,
        job_id="job-blantyre",
        timezone_name="Africa/Blantyre",
    )

    assert job.scheduled_for.isoformat() == "2026-11-13T07:00:00+00:00"


def test_job_transition_does_not_overwrite_a_concurrent_state_change():
    from core.errors import DatabaseQueryError

    async def run():
        job = AutomationJob.for_manual_trigger(
            brand_id="brand-1",
            workspace_id="workspace-42",
            job_id="job-raced-claim",
        )
        job.status = JobStatus.QUEUED
        database_row = job.model_copy(update={"status": JobStatus.RUNNING}).to_db_dict()
        service = JobService(supabase_client=FakeClient(database_row))

        with pytest.raises(DatabaseQueryError, match="Failed to transition job"):
            await service.transition(job, JobStatus.RUNNING)

    asyncio.run(run())
