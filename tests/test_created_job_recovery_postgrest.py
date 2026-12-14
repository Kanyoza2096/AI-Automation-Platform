"""Regression coverage for the evidence-gated CREATED job recovery.

Production held every stale CREATED job with ``error=APIError`` because the
external_execution_ledger lookup filtered ``workspace_id`` with the platform's
raw text workspace id while the deployed column is UUID-typed. PostgREST
rejected the request with 22P02, and the broad handler collapsed it to a bare
class name. These tests model PostgREST type/JSON-path semantics so the
recovery contract, not a permissive fake, is what is exercised.
"""

import asyncio
import logging
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid5, NAMESPACE_DNS

from models.automation_job import JobStatus
from services.job_service import JobService, _bounded_error_fields


WORKSPACE = "ws-e6eb6528d5b9"
BRAND = "brand-shipsandshrugs-550cb543"


class FakeAPIError(Exception):
    """Mirrors postgrest.exceptions.APIError's public attributes."""

    def __init__(self, code, message, details=None, hint=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.hint = hint


def _uuid5(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return str(uuid5(NAMESPACE_DNS, str(value)))


def _created_job(**overrides):
    updated = (datetime.now(timezone.utc) - timedelta(minutes=50)).isoformat()
    row = {
        "id": "created-row-1",
        "job_id": "pub_20261214_c8b1a282",
        "idempotency_key": f"{BRAND}-2026-12-14-12-content",
        "workspace_id": WORKSPACE,
        "brand_id": BRAND,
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
        "updated_at": updated,
        "caption": "private caption that must never be logged",
    }
    row.update(overrides)
    return row


class FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table_name = table
        self.filters = []
        self.columns = "*"
        self.update_values = None
        self.limit_value = None

    def select(self, columns):
        self.columns = columns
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

    def _matches(self, row):
        for key, op, expected in self.filters:
            if key == "parameters->>automation_job_id":
                parameters = row.get("parameters") or {}
                actual = parameters.get("automation_job_id")
            else:
                actual = row.get(key)
            if op == "eq" and actual != expected:
                return False
            if op == "is":
                if expected == "null" and actual is not None:
                    return False
                if expected != "null" and actual is not expected:
                    return False
        return True

    def execute(self):
        self.client.queries.append({
            "table": self.table_name,
            "filters": list(self.filters),
            "columns": self.columns,
            "is_update": self.update_values is not None,
        })

        fail = self.client.fail_tables.get(self.table_name)
        if fail is not None:
            raise fail

        # The live ledger column is UUID-typed. PostgREST rejects any non-UUID
        # value supplied to it with 22P02 instead of returning zero rows.
        if self.table_name == "external_execution_ledger":
            for key, op, expected in self.filters:
                if key == "workspace_id" and op == "eq":
                    try:
                        UUID(str(expected))
                    except (ValueError, TypeError):
                        raise FakeAPIError(
                            "22P02",
                            f'invalid input syntax for type uuid: "{expected}"',
                        )

        rows = self.client.tables.setdefault(self.table_name, [])
        matches = [row for row in rows if self._matches(row)]

        if self.update_values is not None:
            for row in matches:
                row.update(deepcopy(self.update_values))

        if self.limit_value is not None:
            matches = matches[: self.limit_value]
        return SimpleNamespace(data=[deepcopy(row) for row in matches])


class FakeClient:
    def __init__(self, job=None):
        self.tables = {
            "automation_jobs": [job or _created_job()],
            "publish_outbox": [],
            "action_outbox": [],
            "external_execution_ledger": [],
        }
        self.queries = []
        self.fail_tables = {}

    def table(self, name):
        return FakeQuery(self, name)

    def filters_for(self, table):
        return [
            query["filters"] for query in self.queries
            if query["table"] == table
        ]


def _recover(client, **overrides):
    job = client.tables["automation_jobs"][0]
    args = {
        "job_id": job["job_id"],
        "brand_id": job["brand_id"],
        "workspace_id": job["workspace_id"],
        "idempotency_key": job["idempotency_key"],
    }
    args.update(overrides)
    return asyncio.run(
        JobService(supabase_client=client).recover_unstarted_created_scheduled_job(**args)
    )


def test_uuid_typed_ledger_no_longer_breaks_created_recovery():
    """The observed production failure: raw workspace filter -> 22P02 -> hold."""
    client = FakeClient()

    recovered = _recover(client)

    assert recovered is not None
    assert recovered.status == JobStatus.QUEUED
    assert recovered.job_id == "pub_20261214_c8b1a282"
    assert recovered.idempotency_key == f"{BRAND}-2026-12-14-12-content"
    ledger_filters = client.filters_for("external_execution_ledger")
    assert ledger_filters == [[("idempotency_key", "eq", f"{BRAND}-2026-12-14-12-content")]]
    assert all(
        key != "workspace_id"
        for filters in ledger_filters
        for key, _op, _value in filters
    )


def test_ledger_row_with_uuid_normalized_workspace_still_holds():
    client = FakeClient()
    client.tables["external_execution_ledger"].append({
        "execution_id": "exe-1",
        "workspace_id": _uuid5(WORKSPACE),
        "idempotency_key": f"{BRAND}-2026-12-14-12-content",
        "status": "succeeded",
    })

    assert _recover(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "CREATED"


def test_ledger_row_for_another_tenant_is_ambiguous_and_holds():
    client = FakeClient()
    client.tables["external_execution_ledger"].append({
        "execution_id": "exe-2",
        "workspace_id": _uuid5("ws-some-other-tenant"),
        "idempotency_key": f"{BRAND}-2026-12-14-12-content",
        "status": "started",
    })

    assert _recover(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "CREATED"


def test_action_outbox_json_path_filter_guards_publish_handoff():
    client = FakeClient()
    client.tables["action_outbox"].append({
        "intent_id": "act-1",
        "workspace_id": WORKSPACE,
        "action_type": "publish_content",
        "idempotency_key": "different-key",
        "parameters": {"automation_job_id": "pub_20261214_c8b1a282"},
    })

    assert _recover(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "CREATED"
    json_filters = [
        filters for filters in client.filters_for("action_outbox")
        if any(key == "parameters->>automation_job_id" for key, _op, _v in filters)
    ]
    assert json_filters
    assert ("parameters->>automation_job_id", "eq", "pub_20261214_c8b1a282") in json_filters[0]


def test_empty_evidence_surfaces_recover_without_touching_attempts():
    client = FakeClient()

    recovered = _recover(client)

    assert recovered is not None
    row = client.tables["automation_jobs"][0]
    assert row["status"] == "QUEUED"
    assert row["attempt_count"] == 0
    assert row["started_at"] is None


def test_missing_evidence_table_holds_and_logs_structured_surface(caplog):
    client = FakeClient()
    client.fail_tables["publish_outbox"] = FakeAPIError(
        "PGRST205",
        "Could not find the table 'public.publish_outbox' in the schema cache",
        details="schema cache stale",
        hint="reload the schema cache",
    )

    with caplog.at_level(logging.WARNING, logger="kanyoza.services.job_service"):
        assert _recover(client) is None

    assert client.tables["automation_jobs"][0]["status"] == "CREATED"
    record = next(
        item for item in caplog.records
        if "Evidence-gated CREATED job recovery held" in item.getMessage()
    )
    message = record.getMessage()
    assert "surface=publish_outbox" in message
    assert "error=FakeAPIError" in message
    assert "code=PGRST205" in message
    assert "details=schema cache stale" in message
    assert "hint=reload the schema cache" in message
    # Row content is never part of the diagnostic.
    assert "private caption" not in message


def test_ledger_lookup_failure_holds_with_postgrest_detail(caplog):
    client = FakeClient()
    client.fail_tables["external_execution_ledger"] = FakeAPIError(
        "22P02",
        'invalid input syntax for type uuid: "' + WORKSPACE + '"',
    )

    with caplog.at_level(logging.WARNING, logger="kanyoza.services.job_service"):
        assert _recover(client) is None

    assert client.tables["automation_jobs"][0]["status"] == "CREATED"
    message = next(
        item.getMessage() for item in caplog.records
        if "Evidence-gated CREATED job recovery held" in item.getMessage()
    )
    assert "surface=external_execution_ledger" in message
    assert "code=22P02" in message
    assert "invalid input syntax for type uuid" in message


def test_cas_race_after_clean_evidence_holds():
    class RacingQuery(FakeQuery):
        def execute(self):
            if (
                self.table_name == "automation_jobs"
                and self.update_values is not None
                and self.update_values.get("status") == JobStatus.QUEUED.value
            ):
                # Another worker won the CAS; this caller sees no row and the
                # winner's state is not overwritten.
                return SimpleNamespace(data=[])
            return super().execute()

    class RacingClient(FakeClient):
        def table(self, name):
            return RacingQuery(self, name)

    client = RacingClient()

    assert _recover(client) is None
    assert client.tables["automation_jobs"][0]["status"] == "CREATED"


def test_bounded_error_fields_collapse_and_truncate():
    exc = FakeAPIError("22P02", "line one\nline two\t" + "x" * 1000)

    fields = _bounded_error_fields(exc)

    assert fields["error_code"] == "22P02"
    assert "\n" not in fields["error_message"]
    assert len(fields["error_message"]) == 300
    assert fields["error_details"] is None
    assert fields["error_hint"] is None
