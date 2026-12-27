import asyncio
from types import SimpleNamespace

from services.job_service import JobService


class _Query:
    def __init__(self, row):
        self.row = row
        self.filters = {}
        self.payload = None
        self.selected_columns = None

    def update(self, payload):
        self.payload = payload
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def in_(self, key, values):
        self.filters[key] = values
        return self

    def select(self, columns):
        self.selected_columns = columns
        return self

    def execute(self):
        row = self.row
        if not row:
            return SimpleNamespace(data=[])
        for key, expected in self.filters.items():
            actual = row.get(key)
            if isinstance(expected, list):
                if actual not in expected:
                    return SimpleNamespace(data=[])
            elif actual != expected:
                return SimpleNamespace(data=[])
        if self.payload is not None:
            row.update(self.payload)
            # PostgREST UPDATE defaults to return=minimal. A representation is
            # returned only when the query explicitly requests select().
            if self.selected_columns is None:
                return SimpleNamespace(data=[])
        return SimpleNamespace(data=[dict(row)])


class _Client:
    def __init__(self, row):
        self.row = row

    def table(self, _name):
        return _Query(self.row)


def test_cancel_pending_job_is_workspace_scoped_and_atomic():
    row = {
        "id": "db-id",
        "job_id": "job-1",
        "idempotency_key": "key-job-1",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "status": "QUEUED",
    }
    service = JobService(supabase_client=_Client(row))

    cancelled = asyncio.run(service.cancel_pending_job("job-1", "workspace-a"))

    assert cancelled is not None
    assert cancelled.status.value == "CANCELLED"
    assert row["status"] == "CANCELLED"


def test_cancel_pending_job_does_not_cancel_running_or_other_workspace_jobs():
    running = {
        "id": "db-id",
        "job_id": "job-1",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "status": "RUNNING",
    }
    service = JobService(supabase_client=_Client(running))
    assert asyncio.run(service.cancel_pending_job("job-1", "workspace-a")) is None
    assert running["status"] == "RUNNING"

    queued = {
        "id": "db-id",
        "job_id": "job-2",
        "idempotency_key": "key-job-2",
        "workspace_id": "workspace-b",
        "brand_id": "brand-b",
        "status": "QUEUED",
    }
    service = JobService(supabase_client=_Client(queued))
    assert asyncio.run(service.cancel_pending_job("job-2", "workspace-a")) is None
    assert queued["status"] == "QUEUED"


def test_transition_requests_updated_row_and_persists_delegated_state():
    from models.automation_job import AutomationJob, JobStatus

    row = {
        "id": "db-id",
        "job_id": "job-1",
        "idempotency_key": "key-job-1",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "status": "CREATED",
        "workflow_type": "content_publish",
        "platform": "facebook",
        "source": "scheduled",
        "attempt_count": 0,
        "max_attempts": 3,
    }
    service = JobService(supabase_client=_Client(row))
    job = AutomationJob(**dict(row))
    job.result = {"director_delegation": {"status": "received"}}

    delegated = asyncio.run(service.transition(job, JobStatus.DELEGATED))

    assert delegated.status is JobStatus.DELEGATED
    assert row["status"] == "DELEGATED"
    assert row["result"] == {"director_delegation": {"status": "received"}}
