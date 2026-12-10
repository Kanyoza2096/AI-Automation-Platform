import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from models.automation_job import JobStatus
from services.job_service import JobService


BASE_CREATED_JOB = {
    "id": "created-row-1",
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


BASE_JOB = {
    "id": "row-1",
    "job_id": "pub_20261207_safe",
    "idempotency_key": "brand-a-2026-12-07-11-content",
    "workspace_id": "workspace-a",
    "brand_id": "brand-a",
    "source": "scheduled",
    "workflow_type": "content_publish",
    "completed_at": None,
    "status": "STALE",
    "attempt_count": 1,
    "max_attempts": 3,
    "last_error_code": "WORKFLOW_FAILED",
    "last_error": "Steps failed: ['knowledge_context']",
    "platform_post_id": None,
    "updated_at": "2026-12-07T11:58:00+00:00",
    "result": {
        "workflow_name": "post_publish",
        "schema_version": 1,
        "duration_ms": 8122,
        "completed_steps": ["select_topic"],
        "failed_steps": [{
            "step": "knowledge_context",
            "error_code": "knowledge_context_transient_failure",
            "error": "Scripture retrieval timed out",
            "detail": {"brand_id": "brand-a"},
            "latency_ms": 8105,
        }],
    },
}


class FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table_name = table
        self.filters = []
        self.limit_value = None
        self.update_values = None
        self.selected = "*"

    def select(self, columns):
        self.selected = columns
        return self

    def eq(self, key, value):
        self.filters.append((key, "eq", value))
        return self

    def is_(self, key, value):
        self.filters.append((key, "is", value))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def update(self, values):
        self.update_values = deepcopy(values)
        return self

    def execute(self):
        rows = self.client.tables.setdefault(self.table_name, [])
        matches = []
        for row in rows:
            ok = True
            for key, op, expected in self.filters:
                actual = row.get(key)
                if op == "eq" and actual != expected:
                    ok = False
                    break
                if op == "is" and ((expected == "null" and actual is not None) or
                                   (expected != "null" and actual is not expected)):
                    ok = False
                    break
            if ok:
                matches.append(row)

        if (
            self.update_values is not None
            and self.table_name == "automation_jobs"
            and self.update_values.get("status") == JobStatus.RETRY_PENDING.value
            and self.client.simulate_retry_cas_miss
        ):
            return SimpleNamespace(data=[])

        if (
            self.update_values is not None
            and self.table_name == "automation_jobs"
            and self.update_values.get("status") == JobStatus.QUEUED.value
            and self.client.simulate_created_cas_miss
        ):
            return SimpleNamespace(data=[])

        if self.update_values is not None:
            for row in matches:
                row.update(deepcopy(self.update_values))
        if self.limit_value is not None:
            matches = matches[: self.limit_value]
        return SimpleNamespace(data=[deepcopy(row) for row in matches])


class FakeSupabase:
    def __init__(self, job=None, outbox=None):
        self.tables = {
            "automation_jobs": [deepcopy(job or BASE_JOB)],
            "publish_outbox": deepcopy(outbox or []),
            "action_outbox": [],
            "external_execution_ledger": [],
        }
        self.calls = []
        self.simulate_retry_cas_miss = False
        self.simulate_created_cas_miss = False

    def table(self, name):
        self.calls.append(name)
        return FakeQuery(self, name)


def _recover(client, **overrides):
    service = JobService(supabase_client=client)
    args = {
        "job_id": BASE_JOB["job_id"],
        "brand_id": BASE_JOB["brand_id"],
        "workspace_id": BASE_JOB["workspace_id"],
        "idempotency_key": BASE_JOB["idempotency_key"],
    }
    args.update(overrides)
    return asyncio.run(service.recover_safe_pre_publish_stale_job(**args))


def test_single_attempt_scripture_retrieval_failure_is_cas_requeued():
    client = FakeSupabase()
    recovered = _recover(client)

    assert recovered is not None
    assert recovered.status == JobStatus.QUEUED
    assert recovered.job_id == BASE_JOB["job_id"]
    assert recovered.idempotency_key == BASE_JOB["idempotency_key"]
    assert recovered.brand_id == BASE_JOB["brand_id"]
    assert recovered.workspace_id == BASE_JOB["workspace_id"]
    assert client.tables["automation_jobs"][0]["attempt_count"] == 1
    assert client.calls.count("publish_outbox") == 2


@pytest.mark.parametrize("changes", [
    {"attempt_count": 2},
    {"result": {"completed_steps": ["select_topic", "generate_content"],
                "failed_steps": [{"step": "knowledge_context",
                                  "error_code": "knowledge_context_transient_failure"}]}},
    {"result": {"completed_steps": ["select_topic"],
                "failed_steps": [{"step": "generate_content",
                                  "error_code": "AI_VALIDATION_ERROR"}]}},
    {"platform_post_id": "facebook-post-123"},
    {"last_error_code": "STALE_JOB"},
    {"max_attempts": 1},
])
def test_ambiguous_or_post_generation_stale_jobs_are_held(changes):
    job = deepcopy(BASE_JOB)
    job.update(deepcopy(changes))
    client = FakeSupabase(job=job)

    assert _recover(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "STALE"


def test_stale_job_with_outbox_record_is_held():
    client = FakeSupabase(outbox=[{
        "id": "outbox-1",
        "automation_job_id": BASE_JOB["job_id"],
        "idempotency_key": BASE_JOB["idempotency_key"],
        "brand_id": BASE_JOB["brand_id"],
        "workspace_id": BASE_JOB["workspace_id"],
    }])

    assert _recover(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "STALE"


def test_cross_workspace_job_cannot_be_recovered():
    client = FakeSupabase()

    assert _recover(client, workspace_id="another-workspace") is None
    assert client.tables["automation_jobs"][0]["status"] == "STALE"


def test_wrong_brand_job_cannot_be_recovered():
    client = FakeSupabase()

    assert _recover(client, brand_id="another-brand") is None
    assert client.tables["automation_jobs"][0]["status"] == "STALE"


def test_missing_result_evidence_fails_closed():
    job = deepcopy(BASE_JOB)
    job["result"] = None
    client = FakeSupabase(job=job)

    assert _recover(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "STALE"


def test_idempotent_second_recovery_does_not_duplicate_or_change_identity():
    client = FakeSupabase()
    first = _recover(client)
    assert first is not None
    second = _recover(client)

    assert second is None
    row = client.tables["automation_jobs"][0]
    assert row["status"] == "QUEUED"
    assert row["job_id"] == BASE_JOB["job_id"]
    assert row["idempotency_key"] == BASE_JOB["idempotency_key"]



def test_compare_and_set_race_loss_keeps_stale_job_held():
    client = FakeSupabase()
    client.simulate_retry_cas_miss = True

    assert _recover(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "STALE"


def test_unexpected_result_fields_fail_closed():
    job = deepcopy(BASE_JOB)
    job["result"]["publish_started"] = True
    client = FakeSupabase(job=job)

    assert _recover(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "STALE"


def test_idempotency_lookup_is_bound_to_both_tenant_dimensions():
    client = FakeSupabase()
    service = JobService(supabase_client=client)

    result = asyncio.run(service.find_by_idempotency_key(
        BASE_JOB["idempotency_key"],
        brand_id="brand-a",
        workspace_id="workspace-a",
    ))
    wrong_workspace = asyncio.run(service.find_by_idempotency_key(
        BASE_JOB["idempotency_key"],
        brand_id="brand-a",
        workspace_id="workspace-b",
    ))

    assert result is not None
    assert result.job_id == BASE_JOB["job_id"]
    assert wrong_workspace is None


def test_idempotency_lookup_rejects_partial_tenant_scope():
    service = JobService(supabase_client=FakeSupabase())

    with pytest.raises(ValueError, match="must be supplied together"):
        asyncio.run(service.find_by_idempotency_key(
            BASE_JOB["idempotency_key"],
            workspace_id="workspace-a",
        ))


def _recover_created(client, **overrides):
    service = JobService(supabase_client=client)
    args = {
        "job_id": BASE_CREATED_JOB["job_id"],
        "brand_id": BASE_CREATED_JOB["brand_id"],
        "workspace_id": BASE_CREATED_JOB["workspace_id"],
        "idempotency_key": BASE_CREATED_JOB["idempotency_key"],
    }
    args.update(overrides)
    return asyncio.run(service.recover_unstarted_created_scheduled_job(**args))


def test_stale_zero_attempt_created_scheduled_job_is_cas_requeued():
    client = FakeSupabase(job=BASE_CREATED_JOB)
    recovered = _recover_created(client)

    assert recovered is not None
    assert recovered.status == JobStatus.QUEUED
    assert recovered.job_id == BASE_CREATED_JOB["job_id"]
    assert recovered.idempotency_key == BASE_CREATED_JOB["idempotency_key"]
    assert client.tables["automation_jobs"][0]["attempt_count"] == 0
    assert client.tables["automation_jobs"][0]["started_at"] is None


@pytest.mark.parametrize("changes", [
    {"attempt_count": 1},
    {"started_at": "2026-12-08T20:01:00+00:00"},
    {"decision_id": "dec-existing"},
    {"platform_post_id": "provider-post"},
    {"result": {"publish_started": True}},
    {"last_error_code": "WORKFLOW_FAILED"},
    {"source": "manual"},
    {"workflow_type": "news_publish"},
])
def test_created_job_with_execution_evidence_or_wrong_type_is_held(changes):
    job = deepcopy(BASE_CREATED_JOB)
    job.update(deepcopy(changes))
    client = FakeSupabase(job=job)

    assert _recover_created(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "CREATED"


def test_created_job_with_publish_outbox_receipt_is_held():
    client = FakeSupabase(job=BASE_CREATED_JOB, outbox=[{
        "id": "outbox-1",
        "automation_job_id": BASE_CREATED_JOB["job_id"],
        "brand_id": BASE_CREATED_JOB["brand_id"],
        "workspace_id": BASE_CREATED_JOB["workspace_id"],
    }])

    assert _recover_created(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "CREATED"


def test_created_job_with_action_kernel_intent_is_held():
    client = FakeSupabase(job=BASE_CREATED_JOB)
    client.tables["action_outbox"].append({
        "id": "action-1",
        "workspace_id": BASE_CREATED_JOB["workspace_id"],
        "action_type": "publish_content",
        "parameters->>automation_job_id": BASE_CREATED_JOB["job_id"],
    })

    assert _recover_created(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "CREATED"


def test_created_job_compare_and_set_race_is_held():
    client = FakeSupabase(job=BASE_CREATED_JOB)
    client.simulate_created_cas_miss = True

    assert _recover_created(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "CREATED"


def test_created_job_recovery_requires_exact_workspace_and_brand():
    client = FakeSupabase(job=BASE_CREATED_JOB)

    assert _recover_created(client, workspace_id="workspace-b") is None
    assert _recover_created(client, brand_id="brand-b") is None
    assert client.tables["automation_jobs"][0]["status"] == "CREATED"


def test_created_job_with_action_kernel_idempotency_record_is_held():
    client = FakeSupabase(job=BASE_CREATED_JOB)
    client.tables["action_outbox"].append({
        "id": "action-2",
        "workspace_id": BASE_CREATED_JOB["workspace_id"],
        "idempotency_key": BASE_CREATED_JOB["idempotency_key"],
    })

    assert _recover_created(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "CREATED"


def test_created_job_with_external_execution_ledger_record_is_held():
    client = FakeSupabase(job=BASE_CREATED_JOB)
    client.tables["external_execution_ledger"].append({
        "execution_id": "exe-1",
        "workspace_id": BASE_CREATED_JOB["workspace_id"],
        "idempotency_key": BASE_CREATED_JOB["idempotency_key"],
        "status": "succeeded",
    })

    assert _recover_created(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "CREATED"
