"""PostgREST-contract regressions for abandoned-job archiving.

The production failure was a PostgREST request rejected before it reached the
table because ``external_execution_ledger.workspace_id`` was filtered with the
raw text workspace id (UUID column -> 22P02). These tests pin the type-safe
lookup, the fail-closed hold, and the bounded diagnostics that replaced the
old ``error=APIError`` black box.
"""

import asyncio
import logging
import uuid
from copy import deepcopy
from types import SimpleNamespace

from models.automation_job import JobStatus
from services.job_service import JobService


class PostgrestAPIError(Exception):
    def __init__(self, message, *, code=None, details=None, hint=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = details
        self.hint = hint


JOB = {
    "id": "row-created",
    "job_id": "pub_20261208_created",
    "idempotency_key": "brand-a-2026-12-08-20-content",
    "workspace_id": "workspace-a",
    "brand_id": "brand-a",
    "source": "scheduled",
    "workflow_type": "content_publish",
    "status": "CREATED",
    "attempt_count": 0,
    "max_attempts": 3,
    "started_at": None,
    "completed_at": None,
    "decision_id": None,
    "platform_post_id": None,
    "result": None,
    "last_error_code": None,
    "updated_at": "2026-12-08T20:00:00+00:00",
}


class Query:
    def __init__(self, client, table):
        self.client = client
        self.table_name = table
        self.mode = "select"
        self.filters = []
        self.columns = "*"
        self.insert_values = None

    def select(self, columns):
        self.columns = columns
        return self

    def insert(self, values):
        self.mode = "insert"
        self.insert_values = deepcopy(values)
        return self

    def delete(self):
        self.mode = "delete"
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def is_(self, key, value):
        self.filters.append((key, value))
        return self

    def limit(self, _value):
        return self

    def execute(self):
        self.client.queries.append(
            (self.table_name, self.mode, list(self.filters), self.columns)
        )
        if self.client.fail_table == self.table_name:
            raise self.client.fail_exc
        rows = self.client.tables.setdefault(self.table_name, [])

        if self.mode == "insert":
            if self.client.duplicate_archive:
                raise PostgrestAPIError("duplicate key value", code="23505")
            rows.append(deepcopy(self.insert_values))
            return SimpleNamespace(data=[deepcopy(self.insert_values)])

        matches = []
        for row in rows:
            if all(
                (row.get(key) is None if expected == "null" else row.get(key) == expected)
                for key, expected in self.filters
            ):
                matches.append(row)

        if self.mode == "delete":
            for row in list(matches):
                rows.remove(row)
            return SimpleNamespace(data=[deepcopy(row) for row in matches])
        return SimpleNamespace(data=[deepcopy(row) for row in matches])


class FakeClient:
    def __init__(self, *, job=None, ledger=None, fail_table=None, fail_exc=None,
                 duplicate_archive=False):
        self.tables = {
            "automation_jobs": [deepcopy(job or JOB)],
            "publish_outbox": [],
            "action_outbox": [],
            "external_execution_ledger": deepcopy(ledger or []),
            "automation_job_recovery_archive": [],
        }
        self.queries = []
        self.fail_table = fail_table
        self.fail_exc = fail_exc
        self.duplicate_archive = duplicate_archive

    def table(self, name):
        return Query(self, name)


def _archive(client):
    return asyncio.run(JobService(supabase_client=client).archive_abandoned_unstarted_job(
        job_id=JOB["job_id"],
        brand_id=JOB["brand_id"],
        workspace_id=JOB["workspace_id"],
        idempotency_key=JOB["idempotency_key"],
        expected_status=JobStatus.CREATED,
    ))


def test_ledger_lookup_is_not_filtered_by_raw_workspace_id():
    client = FakeClient()

    archived = _archive(client)

    assert archived is not None
    ledger_queries = [q for q in client.queries if q[0] == "external_execution_ledger"]
    assert ledger_queries, "ledger evidence must be checked"
    for _table, _mode, filters, _columns in ledger_queries:
        assert all(key != "workspace_id" for key, _value in filters)
    assert client.tables["automation_jobs"] == []
    assert client.tables["automation_job_recovery_archive"][0]["job_id"] == JOB["job_id"]


def test_ledger_api_error_holds_and_logs_bounded_surface(caplog):
    failure = PostgrestAPIError(
        "invalid input syntax for type uuid: workspace-a",
        code="22P02",
        details="Failing row contains (exe-1).",
        hint="Cast the workspace identifier before filtering.",
    )
    client = FakeClient(fail_table="external_execution_ledger", fail_exc=failure)

    with caplog.at_level(logging.WARNING):
        assert _archive(client) is None

    assert client.tables["automation_jobs"][0]["status"] == "CREATED"
    assert client.tables["automation_job_recovery_archive"] == []
    assert "surface=external_execution_ledger" in caplog.text
    assert "code=22P02" in caplog.text
    assert "invalid input syntax for type uuid" in caplog.text
    # No row snapshot or content payload is logged.
    assert "Failing row contains" not in caplog.text


def test_ledger_row_holds_even_when_bound_to_uuid_v5_workspace():
    client = FakeClient(ledger=[{
        "execution_id": "exe-1",
        "workspace_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, JOB["workspace_id"])),
        "idempotency_key": JOB["idempotency_key"],
    }])

    assert _archive(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "CREATED"
    assert client.tables["automation_job_recovery_archive"] == []


def test_duplicate_archive_row_is_tolerated_then_live_row_deleted():
    client = FakeClient(duplicate_archive=True)

    archived = _archive(client)

    assert archived is not None
    assert archived["archived"] is True
    assert client.tables["automation_jobs"] == []


def test_unsupported_expected_status_is_rejected_without_queries():
    client = FakeClient()

    result = asyncio.run(JobService(supabase_client=client).archive_abandoned_unstarted_job(
        job_id=JOB["job_id"],
        brand_id=JOB["brand_id"],
        workspace_id=JOB["workspace_id"],
        idempotency_key=JOB["idempotency_key"],
        expected_status=JobStatus.PUBLISHED,
    ))

    assert result is None
    assert client.queries == []
