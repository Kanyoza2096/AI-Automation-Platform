import asyncio
from types import SimpleNamespace

from services.job_service import JobService


def test_archived_idempotency_lookup_reads_the_recovery_archive():
    archived_row = {
        "job_id": "pub_20261205_archived",
        "idempotency_key": "brand-a-2026-12-05-16-content",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "attempt_count": 3,
        "max_attempts": 3,
        "last_error_code": "WORKFLOW_FAILED",
        "last_error": "knowledge context unavailable",
        "archive_reason": "three_failed_attempts",
        "archived_at": "2026-12-05T14:14:56Z",
    }

    class Query:
        def __init__(self):
            self.filters = []
            self.table_name = None

        def select(self, columns):
            self.columns = columns
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def limit(self, value):
            self.limit_value = value
            return self

        def execute(self):
            return SimpleNamespace(data=[archived_row])

    class Client:
        def __init__(self):
            self.query = Query()

        def table(self, name):
            self.table_name = name
            return self.query

    client = Client()
    service = JobService(supabase_client=client)

    result = asyncio.run(
        service.find_archived_by_idempotency_key(
            "brand-a-2026-12-05-16-content",
            brand_id="brand-a",
            workspace_id="workspace-a",
        )
    )

    assert result == archived_row
    assert client.table_name == "automation_job_recovery_archive"
    assert client.query.filters == [
        ("idempotency_key", "brand-a-2026-12-05-16-content"),
        ("brand_id", "brand-a"),
        ("workspace_id", "workspace-a"),
    ]
    assert client.query.limit_value == 1


def test_archived_job_id_lookup_uses_the_original_public_job_id():
    archived_row = {
        "job_id": "pub_20261205_manual_archived",
        "idempotency_key": "brand-a-manual-req-77",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "attempt_count": 3,
        "max_attempts": 3,
        "last_error_code": "WORKFLOW_FAILED",
        "last_error": "manual job failure",
        "archive_reason": "three_failed_attempts",
        "archived_at": "2026-12-05T14:14:56Z",
    }

    class Query:
        def select(self, _columns):
            return self

        def eq(self, key, value):
            if not hasattr(self, "filters"):
                self.filters = []
            self.filters.append((key, value))
            return self

        def limit(self, _value):
            return self

        def execute(self):
            return SimpleNamespace(data=[archived_row])

    class Client:
        def __init__(self):
            self.query = Query()

        def table(self, name):
            assert name == "automation_job_recovery_archive"
            return self.query

    service = JobService(supabase_client=Client())
    result = asyncio.run(
        service.find_archived_by_job_id(
            "pub_20261205_manual_archived",
            brand_id="brand-a",
            workspace_id="workspace-a",
        )
    )

    assert result == archived_row
    assert service._client.query.filters == [
        ("job_id", "pub_20261205_manual_archived"),
        ("brand_id", "brand-a"),
        ("workspace_id", "workspace-a"),
    ]
