"""DELEGATED -> PUBLISHED reconciliation from a durable publish receipt.

The scheduler hands a scheduled slot to Director and records the handoff on
``automation_jobs`` (status DELEGATED). The durable publish_outbox row then
carries ``automation_job_id`` set to ``automation_jobs.id`` (primary key) for
that path, while workflow publishers record ``automation_jobs.job_id``. The
reconciler must resolve either identity inside one tenant, and may only close
the job as PUBLISHED when a durable publish_outbox receipt confirms a real
provider post ID. Mission admission or task completion alone is not evidence.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.publish_outbox import PublishOutbox
from models.automation_job import JobStatus
from services.job_service import (
    DELEGATED_ACTIVE_OUTBOX,
    DELEGATED_AMBIGUOUS_RECEIPTS,
    DELEGATED_NO_PUBLISHED_RECEIPT,
    DELEGATED_NOT_DELEGATED,
    DELEGATED_RECEIPT_REJECTED,
    DELEGATED_RECONCILED,
    JOB_IDENTITY_AMBIGUOUS,
    JOB_IDENTITY_NOT_FOUND,
    JOB_IDENTITY_RESOLVED,
    JobService,
    PublishReceiptError,
    validate_publish_receipt,
)

WORKSPACE = "ws-a"
BRAND = "brand-a"
JOB_PK = "job_pk_0001"
JOB_PUBLIC_ID = "pub_20261222_aaaa1111"
SLOT_IDEMPOTENCY = "brand-a-2026-12-22-09-content"
PUBLISH_IDEMPOTENCY = "director-mission-publish:mission-1"
OUTBOX_ID = "obx_" + "a" * 24
POST_ID = "fb_post_123"
DELEGATION_CORRELATION = "corr-1"


# ═══════════════════════════════════════════════════════════════════════════
# Fake PostgREST surface (in-memory rows, real query semantics)
# ═══════════════════════════════════════════════════════════════════════════


def _matches(row, row_filters) -> bool:
    for key, expected in row_filters:
        actual = row.get(key)
        if actual is None or expected is None:
            if actual is not expected:
                return False
            continue
        if str(actual) != str(expected):
            return False
    return True


class _Response:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, client, table):
        self.client = client
        self.table_name = table
        self.filters = []
        self.limit_value = None
        self.mode = "select"
        self.values = None

    def select(self, columns="*"):
        # PostgREST uses select() after update() to request a returned
        # representation; it must not turn the UPDATE into a SELECT.
        if self.mode != "update":
            self.mode = "select"
        return self

    def update(self, values):
        self.mode = "update"
        self.values = deepcopy(values)
        return self

    def upsert(self, values):
        self.mode = "upsert"
        self.values = deepcopy(values)
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def in_(self, key, values):
        self.filters.append((key, tuple(values)))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def order(self, *args, **kwargs):
        return self

    def maybe_single(self):
        self.limit_value = 1
        return self

    def execute(self):
        rows = self.client.tables.setdefault(self.table_name, [])
        if self.mode == "upsert":
            for index, row in enumerate(rows):
                if row.get("id") == self.values.get("id"):
                    rows[index] = deepcopy(self.values)
                    break
            else:
                rows.append(deepcopy(self.values))
            return _Response([deepcopy(self.values)])
        matches = [row for row in rows if _matches(row, self.filters)]
        if self.mode == "update":
            if not matches:
                return _Response([])
            for row in matches:
                row.update(deepcopy(self.values))
            if self.table_name == "automation_jobs":
                # Observation point: the durable publish_outbox rows and the RPCs
                # already issued at the instant this job write happened. Used to
                # prove reconciliation runs strictly after durable finalization.
                self.client.job_update_snapshots.append({
                    "outbox": deepcopy(self.client.tables["publish_outbox"]),
                    "rpc_calls": list(self.client.rpc_calls),
                })
            return _Response([deepcopy(row) for row in matches])
        if self.limit_value is not None:
            matches = matches[: self.limit_value]
        return _Response([deepcopy(row) for row in matches])


class _Rpc:
    """Models the durable finalization RPCs, including their lease predicate.

    Every finalization RPC only updates a row that is still ``processing`` and
    still leased by the caller. Modelling that here is what makes a test able to
    prove the reconciler re-read a row this worker actually finalized.
    """

    _STATUS_BY_RPC = {
        "complete_publish_outbox": lambda args: args.get("p_status"),
        "quarantine_publish_outbox": lambda args: "uncertain",
        "fail_publish_outbox": lambda args: (
            "dead" if args.get("p_status") == "dead" else "failed"
        ),
    }

    def __init__(self, client, name, args):
        self.client = client
        self.name = name
        self.args = args

    def execute(self):
        self.client.rpc_calls.append((self.name, dict(self.args)))
        if self.client.lease_lost:
            return _Response([{"updated": False}])
        rows = self.client.tables.setdefault("publish_outbox", [])
        row = next(
            (
                candidate for candidate in rows
                if candidate.get("id") == self.args.get("p_id")
                and candidate.get("status") == "processing"
                and candidate.get("locked_by") == self.args.get("p_locked_by")
            ),
            None,
        )
        if row is None:
            return _Response([{"updated": False}])
        row["status"] = self._STATUS_BY_RPC[self.name](self.args)
        post_id = self.args.get("p_platform_post_id")
        if post_id:
            row["platform_post_id"] = post_id
        row["locked_by"] = None
        row["locked_until"] = None
        return _Response([{"updated": True}])


class FakeSupabase:
    def __init__(self, jobs=None, outbox=None):
        self.tables = {
            "automation_jobs": [deepcopy(row) for row in (jobs or [])],
            "publish_outbox": [deepcopy(row) for row in (outbox or [])],
        }
        self.rpc_calls = []
        self.lease_lost = False
        self.outbox_read_error = None
        self.queries = []
        # publish_outbox rows as they stood at each automation_jobs write.
        self.job_update_snapshots = []

    def table(self, name):
        query = _Query(self, name)
        self.queries.append(query)
        if name == "publish_outbox" and self.outbox_read_error is not None:
            query.execute = self._failing_execute
        return query

    def rpc(self, name, args=None):
        return _Rpc(self, name, dict(args or {}))

    def _failing_execute(self):
        raise self.outbox_read_error


def _job_row(**overrides):
    row = {
        "id": JOB_PK,
        "job_id": JOB_PUBLIC_ID,
        "idempotency_key": SLOT_IDEMPOTENCY,
        "workspace_id": WORKSPACE,
        "brand_id": BRAND,
        "status": "DELEGATED",
        "source": "scheduled",
        "workflow_type": "content_publish",
        "platform": "facebook",
        "attempt_count": 1,
        "max_attempts": 3,
        "platform_post_id": None,
        "result": {
            "director_delegation": {
                "status": "received",
                "request_id": "request-1",
                "correlation_id": DELEGATION_CORRELATION,
                "idempotency_key": "scheduled-content:" + SLOT_IDEMPOTENCY,
            }
        },
    }
    row.update(overrides)
    return row


def _handoff_payload(
    *,
    mission_id: str = "mission-1",
    correlation_id: str = DELEGATION_CORRELATION,
    workspace_id: str = WORKSPACE,
    brand_id: str = BRAND,
    idempotency_key: str | None = None,
    extra=None,
) -> dict:
    """A realistic Director handoff payload as persisted on the outbox row.

    The outbox publish key is the mission identity, deliberately distinct from
    the job's ``scheduled-content:<slot>`` delegation key.
    """
    publish_key = idempotency_key or ("director-mission-publish:" + mission_id)
    payload = {
        "director_handoff": {
            "mission_id": mission_id,
            "trigger_source": "scheduled",
            "action_parameters": {
                "workspace_id": workspace_id,
                "brand_id": brand_id,
                "mission_id": mission_id,
                "platform": "facebook",
                "idempotency_key": publish_key,
                "correlation_id": correlation_id,
            },
        }
    }
    if extra:
        payload.update(extra)
    return payload


def _outbox_row(**overrides):
    row = {
        "id": OUTBOX_ID,
        "workspace_id": WORKSPACE,
        "brand_id": BRAND,
        "platform": "facebook",
        "decision_id": "decision-1",
        "correlation_id": DELEGATION_CORRELATION,
        "automation_job_id": JOB_PK,
        "idempotency_key": PUBLISH_IDEMPOTENCY,
        "status": "published",
        "platform_post_id": POST_ID,
        "attempts": 1,
        "payload": _handoff_payload(),
    }
    row.update(overrides)
    return row


def _receipt(**overrides):
    receipt = {
        "outbox_id": OUTBOX_ID,
        "status": "published",
        "platform_post_id": POST_ID,
        "workspace_id": WORKSPACE,
        "brand_id": BRAND,
        "idempotency_key": PUBLISH_IDEMPOTENCY,
        "automation_job_id": JOB_PK,
    }
    receipt.update(overrides)
    return receipt


def _service(client):
    return JobService(supabase_client=client)


def _resolve(client, identifier=JOB_PK, **scope):
    return asyncio.run(_service(client).resolve_job_identity(
        identifier,
        workspace_id=scope.pop("workspace_id", WORKSPACE),
        **scope,
    ))


# ═══════════════════════════════════════════════════════════════════════════
# Identity resolution: primary key, public job_id, tenant scope, ambiguity
# ═══════════════════════════════════════════════════════════════════════════


def test_resolves_job_by_primary_key():
    client = FakeSupabase(jobs=[_job_row()])

    resolution = _resolve(client, JOB_PK)

    assert resolution.reason == JOB_IDENTITY_RESOLVED
    assert resolution.job is not None
    assert resolution.job.id == JOB_PK
    assert resolution.matched_columns == ("id",)


def test_resolves_job_by_public_job_id():
    client = FakeSupabase(jobs=[_job_row()])

    resolution = _resolve(client, JOB_PUBLIC_ID)

    assert resolution.reason == JOB_IDENTITY_RESOLVED
    assert resolution.job is not None
    assert resolution.job.job_id == JOB_PUBLIC_ID
    assert resolution.matched_columns == ("job_id",)


def test_unknown_identity_is_not_found():
    client = FakeSupabase(jobs=[_job_row()])

    resolution = _resolve(client, "pub_does_not_exist")

    assert resolution.reason == JOB_IDENTITY_NOT_FOUND
    assert resolution.job is None


def test_resolution_cannot_cross_workspaces():
    client = FakeSupabase(jobs=[_job_row(workspace_id="ws-b")])

    resolution = _resolve(client, JOB_PK, workspace_id=WORKSPACE)

    assert resolution.reason == JOB_IDENTITY_NOT_FOUND
    assert resolution.job is None


def test_resolution_cannot_cross_brands():
    client = FakeSupabase(jobs=[_job_row(brand_id="brand-b")])

    resolution = _resolve(client, JOB_PK, brand_id=BRAND)

    assert resolution.reason == JOB_IDENTITY_NOT_FOUND
    assert resolution.job is None


def test_rows_returned_outside_the_scope_are_ignored():
    """A weaker query must not leak another tenant's job into reconciliation."""

    class SloppyClient(FakeSupabase):
        def table(self, name):
            class LeakyQuery(_Query):
                def execute(self):
                    rows = self.client.tables.setdefault(self.table_name, [])
                    return _Response([deepcopy(row) for row in rows])

            return LeakyQuery(self, name)

    client = SloppyClient(jobs=[_job_row(workspace_id="ws-b")])

    resolution = _resolve(client, JOB_PK, workspace_id=WORKSPACE)

    assert resolution.reason == JOB_IDENTITY_NOT_FOUND


def test_two_rows_answering_to_one_identifier_are_ambiguous():
    client = FakeSupabase(jobs=[
        _job_row(id="job_shared", job_id="pub_row_one"),
        _job_row(id="job_row_two", job_id="job_shared"),
    ])

    resolution = _resolve(client, "job_shared")

    assert resolution.reason == JOB_IDENTITY_AMBIGUOUS
    assert resolution.job is None


def test_resolution_requires_a_concrete_workspace():
    client = FakeSupabase(jobs=[_job_row()])

    with pytest.raises(ValueError, match="workspace_id"):
        _resolve(client, JOB_PK, workspace_id="  ")


def test_resolution_requires_an_identifier():
    client = FakeSupabase(jobs=[_job_row()])

    with pytest.raises(ValueError, match="identifier"):
        _resolve(client, "   ")


# ═══════════════════════════════════════════════════════════════════════════
# mark_published: DELEGATED may only close on a confirmed durable receipt
# ═══════════════════════════════════════════════════════════════════════════


def _mark(client, *, post_id=POST_ID, receipt=None, job_row=None):
    service = _service(client)
    resolution = asyncio.run(service.resolve_job_identity(JOB_PK, workspace_id=WORKSPACE))
    job = resolution.job or SimpleNamespace(job_id="missing")
    return asyncio.run(service.mark_published(
        job,
        post_id=post_id,
        result={"post_url": "https://example.invalid/post"},
        outbox_receipt=receipt,
    ))


def test_delegated_job_closes_as_published_with_a_confirmed_receipt():
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row()])

    job = _mark(client, receipt=_receipt())

    assert job.status == JobStatus.PUBLISHED
    assert job.platform_post_id == POST_ID
    stored = client.tables["automation_jobs"][0]
    assert stored["status"] == "PUBLISHED"
    assert stored["platform_post_id"] == POST_ID


def test_delegated_job_without_a_receipt_stays_delegated():
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row()])

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=None)

    assert excinfo.value.reason == "receipt_missing"
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_mission_admission_and_task_completion_are_not_publish_evidence():
    """A delegated job whose mission finished is still not PUBLISHED."""
    client = FakeSupabase(
        jobs=[_job_row(result={
            "director_delegation": {"status": "received", "request_id": "request-1"},
            "mission_state": "completed",
            "tasks": [{"task_id": "draft", "status": "completed"}],
        })],
        outbox=[_outbox_row()],
    )

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=None)

    assert excinfo.value.reason == "receipt_missing"
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_receipt_without_a_post_id_cannot_close_a_delegated_job():
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row()])

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt(platform_post_id=None))

    assert excinfo.value.reason == "receipt_post_id_missing"
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_receipt_post_id_must_match_the_transition():
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row()])

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt(platform_post_id="fb_post_other"))

    assert excinfo.value.reason == "receipt_post_id_mismatch"


@pytest.mark.parametrize(
    "override,reason",
    [
        ({"workspace_id": "ws-b"}, "receipt_workspace_mismatch"),
        ({"brand_id": "brand-b"}, "receipt_brand_mismatch"),
        ({"idempotency_key": "  "}, "receipt_idempotency_missing"),
        ({"automation_job_id": "job_other"}, "receipt_job_identity_mismatch"),
        ({"status": "uncertain"}, "receipt_not_published"),
        ({"outbox_id": ""}, "receipt_outbox_id_missing"),
    ],
)
def test_receipt_binding_rejections(override, reason):
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row()])

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt(**override))

    assert excinfo.value.reason == reason
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_receipt_with_an_unexpected_shape_is_rejected():
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row()])
    receipt = _receipt()
    receipt["publish_permitted"] = True

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=receipt)

    assert excinfo.value.reason == "receipt_shape_invalid"


def test_receipt_accepts_the_public_job_id_identity_too():
    client = FakeSupabase(
        jobs=[_job_row()], outbox=[_outbox_row(automation_job_id=JOB_PUBLIC_ID)],
    )

    job = _mark(client, receipt=_receipt(automation_job_id=JOB_PUBLIC_ID))

    assert job.status == JobStatus.PUBLISHED


def test_missing_durable_row_blocks_the_transition():
    client = FakeSupabase(jobs=[_job_row()], outbox=[])

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "outbox_receipt_missing"
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_durable_row_in_another_workspace_blocks_the_transition():
    client = FakeSupabase(
        jobs=[_job_row()], outbox=[_outbox_row(workspace_id="ws-b")],
    )

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "outbox_receipt_missing"


def test_durable_row_that_is_not_published_blocks_the_transition():
    client = FakeSupabase(
        jobs=[_job_row()], outbox=[_outbox_row(status="processing")],
    )

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "outbox_receipt_not_published"


def test_durable_row_without_a_post_id_blocks_the_transition():
    client = FakeSupabase(
        jobs=[_job_row()], outbox=[_outbox_row(platform_post_id=None)],
    )

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "outbox_receipt_post_id_missing"


def test_durable_post_id_must_match_the_receipt():
    client = FakeSupabase(
        jobs=[_job_row()], outbox=[_outbox_row(platform_post_id="fb_post_other")],
    )

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "outbox_receipt_post_id_mismatch"


def test_durable_idempotency_must_match_the_receipt():
    client = FakeSupabase(
        jobs=[_job_row()], outbox=[_outbox_row(idempotency_key="director-mission-publish:other")],
    )

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "outbox_receipt_idempotency_mismatch"


def test_durable_row_bound_to_another_job_blocks_the_transition():
    client = FakeSupabase(
        jobs=[_job_row()], outbox=[_outbox_row(automation_job_id="job_other")],
    )

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "outbox_receipt_job_identity_mismatch"


def test_unreadable_durable_row_fails_closed():
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row()])
    client.outbox_read_error = RuntimeError("postgrest unavailable")

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "outbox_receipt_unreadable"
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_reconciliation_is_idempotent_for_the_same_post_id():
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row()])

    first = _mark(client, receipt=_receipt())
    second = _mark(client, receipt=_receipt())

    assert first.status == JobStatus.PUBLISHED
    assert second.status == JobStatus.PUBLISHED
    assert second.platform_post_id == POST_ID
    assert client.tables["automation_jobs"][0]["status"] == "PUBLISHED"


def test_reconciliation_rejects_a_conflicting_post_id_after_publication():
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row()])

    _mark(client, receipt=_receipt())
    with pytest.raises(ValueError, match="Conflicting provider receipt"):
        _mark(
            client,
            post_id="fb_post_other",
            receipt=_receipt(platform_post_id="fb_post_other"),
        )


def test_published_repair_path_is_unchanged_for_non_delegated_rows():
    client = FakeSupabase(jobs=[_job_row(status="PUBLISHED")])

    job = _mark(client, receipt=None)

    assert job.status == JobStatus.PUBLISHED
    assert job.platform_post_id == POST_ID


def test_receipt_validation_is_pure_and_reusable():
    job = asyncio.run(
        _service(FakeSupabase(jobs=[_job_row()]))
        .resolve_job_identity(JOB_PK, workspace_id=WORKSPACE)
    ).job

    validate_publish_receipt(job, _receipt(), post_id=POST_ID)

    with pytest.raises(PublishReceiptError):
        validate_publish_receipt(job, None, post_id=POST_ID)


# ═══════════════════════════════════════════════════════════════════════════
# Durable binding: the receipt must be this job's exact mission handoff
# ═══════════════════════════════════════════════════════════════════════════


def _resolved_job(client, identifier=JOB_PK):
    return asyncio.run(
        _service(client).resolve_job_identity(identifier, workspace_id=WORKSPACE)
    ).job


def test_job_without_a_recorded_delegation_cannot_be_closed():
    client = FakeSupabase(jobs=[_job_row(result={})], outbox=[_outbox_row()])

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "job_delegation_missing"
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_recorded_delegation_must_derive_from_the_job_slot_key():
    client = FakeSupabase(
        jobs=[_job_row(result={
            "director_delegation": {
                "status": "received",
                "request_id": "request-1",
                "correlation_id": DELEGATION_CORRELATION,
                "idempotency_key": "scheduled-content:some-other-slot",
            }
        })],
        outbox=[_outbox_row()],
    )

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "job_delegation_idempotency_mismatch"
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_durable_row_without_director_handoff_evidence_is_rejected():
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row(payload={})])

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "outbox_receipt_handoff_missing"
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


@pytest.mark.parametrize(
    "payload,reason",
    [
        (_handoff_payload(workspace_id="ws-b"), "outbox_receipt_handoff_workspace_mismatch"),
        (_handoff_payload(brand_id="brand-b"), "outbox_receipt_handoff_brand_mismatch"),
    ],
)
def test_durable_handoff_tenant_must_match_the_job(payload, reason):
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row(payload=payload)])

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == reason
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_durable_handoff_mission_must_match_its_action_parameters():
    payload = _handoff_payload()
    payload["director_handoff"]["action_parameters"]["mission_id"] = "mission-2"
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row(payload=payload)])

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "outbox_receipt_mission_mismatch"


def test_durable_handoff_key_must_match_the_outbox_key():
    payload = _handoff_payload()
    payload["director_handoff"]["action_parameters"]["idempotency_key"] = (
        "director-mission-publish:mission-2"
    )
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row(payload=payload)])

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "outbox_receipt_handoff_key_mismatch"


def test_job_slot_key_is_not_accepted_as_the_outbox_publish_key():
    """The outbox key is the mission identity, not the job's slot key."""
    slot_key = "scheduled-content:" + SLOT_IDEMPOTENCY
    client = FakeSupabase(
        jobs=[_job_row()],
        outbox=[_outbox_row(
            idempotency_key=slot_key,
            payload=_handoff_payload(idempotency_key=slot_key),
        )],
    )

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt(idempotency_key=slot_key))

    assert excinfo.value.reason == "outbox_receipt_mission_key_mismatch"


def test_published_receipt_from_another_mission_for_the_same_job_is_rejected():
    """A published row for a different mission of the same job must not close it."""
    other_payload = _handoff_payload(mission_id="mission-2", correlation_id="corr-2")
    client = FakeSupabase(
        jobs=[_job_row()],
        outbox=[_outbox_row(
            idempotency_key="director-mission-publish:mission-2",
            correlation_id="corr-2",
            payload=other_payload,
        )],
    )

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt(
            idempotency_key="director-mission-publish:mission-2",
        ))

    assert excinfo.value.reason == "outbox_receipt_correlation_mismatch"
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_published_receipt_from_another_job_in_the_same_tenant_is_rejected():
    """A fully valid-looking row for another job in the same workspace+brand fails."""
    other_job_pk = "job_pk_0002"
    other_job_public = "pub_20261222_bbbb2222"
    other_slot = "brand-a-2026-12-22-10-content"
    other_payload = _handoff_payload(
        mission_id="mission-2", correlation_id="corr-2",
    )
    client = FakeSupabase(
        jobs=[
            _job_row(),
            _job_row(
                id=other_job_pk,
                job_id=other_job_public,
                idempotency_key=other_slot,
                result={"director_delegation": {
                    "status": "received",
                    "request_id": "request-2",
                    "correlation_id": "corr-2",
                    "idempotency_key": "scheduled-content:" + other_slot,
                }},
            ),
        ],
        outbox=[_outbox_row(
            automation_job_id=other_job_pk,
            idempotency_key="director-mission-publish:mission-2",
            correlation_id="corr-2",
            payload=other_payload,
        )],
    )

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt(
            automation_job_id=JOB_PK,
            idempotency_key="director-mission-publish:mission-2",
        ))

    assert excinfo.value.reason == "outbox_receipt_job_identity_mismatch"
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


# ═══════════════════════════════════════════════════════════════════════════
# Crash-window recovery: published outbox row, job still DELEGATED
# ═══════════════════════════════════════════════════════════════════════════


def _recover(client, job=None):
    service = _service(client)
    job = job or _resolved_job(client)
    return asyncio.run(service.reconcile_delegated_from_durable_outbox(job))


def test_recovery_closes_a_delegated_job_from_its_single_published_row():
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row()])

    result = _recover(client)

    assert result.reason == DELEGATED_RECONCILED
    assert result.job.status == JobStatus.PUBLISHED
    stored = client.tables["automation_jobs"][0]
    assert stored["status"] == "PUBLISHED"
    assert stored["platform_post_id"] == POST_ID
    # Recovery must never publish, claim, or replay: the outbox row is unchanged.
    assert client.rpc_calls == []
    assert client.tables["publish_outbox"][0]["status"] == "published"
    assert client.tables["publish_outbox"][0]["platform_post_id"] == POST_ID


def test_recovery_keeps_the_delegation_evidence_on_the_job():
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row()])

    result = _recover(client)

    assert result.reason == DELEGATED_RECONCILED
    stored = client.tables["automation_jobs"][0]
    assert stored["result"]["director_delegation"]["correlation_id"] == DELEGATION_CORRELATION


def test_recovery_without_a_published_row_is_held():
    client = FakeSupabase(jobs=[_job_row()], outbox=[_outbox_row(status="uncertain")])

    result = _recover(client)

    assert result.reason == DELEGATED_ACTIVE_OUTBOX
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_recovery_with_no_outbox_rows_is_held():
    client = FakeSupabase(jobs=[_job_row()], outbox=[])

    result = _recover(client)

    assert result.reason == DELEGATED_NO_PUBLISHED_RECEIPT
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_recovery_with_multiple_published_rows_is_ambiguous():
    client = FakeSupabase(
        jobs=[_job_row()],
        outbox=[
            _outbox_row(),
            _outbox_row(id="obx_" + "b" * 24, platform_post_id="fb_post_other"),
        ],
    )

    result = _recover(client)

    assert result.reason == DELEGATED_AMBIGUOUS_RECEIPTS
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_recovery_rejects_a_published_row_from_another_mission():
    other_payload = _handoff_payload(mission_id="mission-2", correlation_id="corr-2")
    client = FakeSupabase(
        jobs=[_job_row()],
        outbox=[_outbox_row(
            idempotency_key="director-mission-publish:mission-2",
            correlation_id="corr-2",
            payload=other_payload,
        )],
    )

    result = _recover(client)

    assert result.reason == DELEGATED_RECEIPT_REJECTED
    assert result.detail == "outbox_receipt_correlation_mismatch"
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_recovery_of_an_already_published_job_is_a_noop():
    client = FakeSupabase(jobs=[_job_row(status="PUBLISHED")], outbox=[_outbox_row()])
    job = _resolved_job(client)

    result = asyncio.run(
        _service(client).reconcile_delegated_from_durable_outbox(job)
    )

    assert result.reason == DELEGATED_NOT_DELEGATED
    assert client.tables["automation_jobs"][0]["status"] == "PUBLISHED"


# ═══════════════════════════════════════════════════════════════════════════
# Outbox wiring: process_item resolves either identity and reconciles
# ═══════════════════════════════════════════════════════════════════════════


def _outbox_with_item(
    client,
    *,
    automation_job_id=JOB_PK,
    brand_id=BRAND,
    monkeypatch=None,
    handoff=None,
):
    if monkeypatch is not None:
        # The deep DecisionGate re-validation of a real Director handoff is
        # exercised elsewhere; here we isolate the DELEGATED reconciliation
        # binding, so only the handoff identity payload is required.
        monkeypatch.setattr(
            PublishOutbox, "_validate_director_handoff", lambda self, item: None
        )
    outbox = PublishOutbox(supabase_client=client)
    item = outbox.enqueue(
        workspace_id=WORKSPACE,
        decision_id="decision-1",
        correlation_id=DELEGATION_CORRELATION,
        brand_id=brand_id,
        platform="facebook",
        caption="A scheduled devotional.",
        topic="devotional",
        idempotency_key=PUBLISH_IDEMPOTENCY,
        automation_job_id=automation_job_id,
        payload={**(handoff or _handoff_payload()), "page_id": "page-1"},
    )
    # Mirror a real claim: the durable row must be `processing` and leased by
    # this worker, otherwise every finalization RPC legitimately refuses it.
    item.status = "processing"
    item.attempts = 1
    item.locked_by = "worker-1"
    item.locked_until = datetime.now(timezone.utc) + timedelta(seconds=300)
    outbox._save(item)
    return outbox, item


def _publish_returns(monkeypatch, result):
    async def _fake_publish(**kwargs):
        return result

    monkeypatch.setattr(
        "services.publish_orchestration.execute_governed_publish",
        _fake_publish,
    )


def _published_result():
    return {
        "status": "ok",
        "platform_post_id": POST_ID,
        "page_id": "page-1",
        "account_id": "account-1",
        "mode": "live",
    }


def test_outbox_closes_a_delegated_job_identified_by_primary_key(monkeypatch):
    client = FakeSupabase(jobs=[_job_row()], outbox=[])
    outbox, item = _outbox_with_item(client, monkeypatch=monkeypatch)
    _publish_returns(monkeypatch, _published_result())

    published = asyncio.run(outbox.process_item(item))

    assert published is True
    assert client.tables["automation_jobs"][0]["status"] == "PUBLISHED"
    assert client.tables["automation_jobs"][0]["platform_post_id"] == POST_ID
    assert [call[0] for call in client.rpc_calls] == ["complete_publish_outbox"]


def test_outbox_closes_a_job_identified_by_public_job_id(monkeypatch):
    client = FakeSupabase(jobs=[_job_row()], outbox=[])
    outbox, item = _outbox_with_item(client, monkeypatch=monkeypatch, automation_job_id=JOB_PUBLIC_ID)
    _publish_returns(monkeypatch, _published_result())

    published = asyncio.run(outbox.process_item(item))

    assert published is True
    assert client.tables["automation_jobs"][0]["status"] == "PUBLISHED"


def test_outbox_keeps_the_handoff_when_durable_finalization_is_lost(monkeypatch):
    """A lost worker lease must never reach the job as a PUBLISHED claim."""
    client = FakeSupabase(jobs=[_job_row()], outbox=[])
    client.lease_lost = True
    outbox, item = _outbox_with_item(client, monkeypatch=monkeypatch)
    _publish_returns(monkeypatch, _published_result())

    published = asyncio.run(outbox.process_item(item))

    assert published is False
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"
    assert client.tables["automation_jobs"][0]["platform_post_id"] is None


def test_outbox_keeps_the_handoff_when_the_item_brand_is_missing(monkeypatch):
    client = FakeSupabase(jobs=[_job_row()], outbox=[])
    outbox, item = _outbox_with_item(client, monkeypatch=monkeypatch, brand_id=None)
    _publish_returns(monkeypatch, _published_result())

    published = asyncio.run(outbox.process_item(item))

    assert published is True
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_outbox_does_not_guess_between_ambiguous_identities(monkeypatch):
    client = FakeSupabase(
        jobs=[
            _job_row(id="job_shared", job_id="pub_row_one"),
            _job_row(id="job_row_two", job_id="job_shared"),
        ],
        outbox=[],
    )
    outbox, item = _outbox_with_item(client, monkeypatch=monkeypatch, automation_job_id="job_shared")
    _publish_returns(monkeypatch, _published_result())

    published = asyncio.run(outbox.process_item(item))

    assert published is True
    assert [row["status"] for row in client.tables["automation_jobs"]] == [
        "DELEGATED", "DELEGATED",
    ]


def test_outbox_failure_leaves_a_delegated_job_untouched(monkeypatch):
    client = FakeSupabase(jobs=[_job_row()], outbox=[])
    outbox, item = _outbox_with_item(client, monkeypatch=monkeypatch)
    _publish_returns(monkeypatch, {"status": "error", "error": "provider rejected"})

    published = asyncio.run(outbox.process_item(item))

    assert published is False
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"
    assert client.tables["automation_jobs"][0]["platform_post_id"] is None


def test_outbox_still_fails_a_non_delegated_job(monkeypatch):
    client = FakeSupabase(jobs=[_job_row(status="RUNNING", attempt_count=3)], outbox=[])
    outbox, item = _outbox_with_item(client, monkeypatch=monkeypatch)
    _publish_returns(monkeypatch, {"status": "error", "error": "provider rejected"})

    published = asyncio.run(outbox.process_item(item))

    assert published is False
    assert client.tables["automation_jobs"][0]["status"] == "FAILED"


# ═══════════════════════════════════════════════════════════════════════════
# Ordering, lost lease, ambiguity and no-republish guarantees
# ═══════════════════════════════════════════════════════════════════════════


def test_one_row_answering_to_both_identities_is_not_ambiguous():
    """The same row matching both columns is one job, not two candidates."""
    client = FakeSupabase(jobs=[_job_row(id="job_same", job_id="job_same")])

    resolution = _resolve(client, "job_same")

    assert resolution.reason == JOB_IDENTITY_RESOLVED
    assert resolution.job is not None
    assert resolution.matched_columns == ("id", "job_id")


def test_two_durable_rows_for_one_outbox_id_are_rejected():
    """A duplicated durable row is ambiguous and must not close the job."""
    client = FakeSupabase(
        jobs=[_job_row()],
        outbox=[_outbox_row(), _outbox_row(platform_post_id="fb_post_other")],
    )

    with pytest.raises(PublishReceiptError) as excinfo:
        _mark(client, receipt=_receipt())

    assert excinfo.value.reason == "outbox_receipt_ambiguous"
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"


def test_reconciliation_observes_the_durably_finalized_outbox_row(monkeypatch):
    """The job write must happen after the row is durably `published`.

    If reconciliation were moved before ``complete_publish_outbox``, the
    re-read would see the still-`processing` claim and the job would stay
    DELEGATED, so this ordering assertion is load-bearing.
    """
    client = FakeSupabase(jobs=[_job_row()], outbox=[])
    outbox, item = _outbox_with_item(client, monkeypatch=monkeypatch)
    _publish_returns(monkeypatch, _published_result())

    assert asyncio.run(outbox.process_item(item)) is True

    # Exactly one job write: the DELEGATED -> PUBLISHED CAS. A PUBLISHING
    # transition would have produced a second write.
    assert len(client.job_update_snapshots) == 1
    snapshot = client.job_update_snapshots[0]
    assert [name for name, _ in snapshot["rpc_calls"]] == ["complete_publish_outbox"]
    assert [
        (row["status"], row["platform_post_id"]) for row in snapshot["outbox"]
    ] == [("published", POST_ID)]
    assert client.tables["automation_jobs"][0]["status"] == "PUBLISHED"


def test_lost_lease_never_writes_the_outbox_row(monkeypatch):
    """A worker that lost the lease must not upsert its way to `published`."""
    client = FakeSupabase(jobs=[_job_row()], outbox=[])
    outbox, item = _outbox_with_item(client, monkeypatch=monkeypatch)
    before = deepcopy(client.tables["publish_outbox"])
    client.lease_lost = True
    _publish_returns(monkeypatch, _published_result())

    assert asyncio.run(outbox.process_item(item)) is False

    assert client.tables["publish_outbox"] == before
    assert client.job_update_snapshots == []
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"
    assert client.tables["automation_jobs"][0]["platform_post_id"] is None


def test_reconciliation_never_republishes(monkeypatch):
    calls = []

    async def _recording_publish(**kwargs):
        calls.append(kwargs)
        return _published_result()

    client = FakeSupabase(jobs=[_job_row()], outbox=[])
    outbox, item = _outbox_with_item(client, monkeypatch=monkeypatch)
    monkeypatch.setattr(
        "services.publish_orchestration.execute_governed_publish",
        _recording_publish,
    )

    assert asyncio.run(outbox.process_item(item)) is True

    assert len(calls) == 1
    assert len(client.tables["publish_outbox"]) == 1
    assert [name for name, _ in client.rpc_calls] == ["complete_publish_outbox"]
    assert client.tables["automation_jobs"][0]["status"] == "PUBLISHED"


def test_crash_between_finalization_and_reconciliation_is_recoverable(monkeypatch):
    """Durable publish + still-DELEGATED job is recoverable, never republished."""
    client = FakeSupabase(jobs=[_job_row()], outbox=[])
    outbox, item = _outbox_with_item(client, monkeypatch=monkeypatch)
    _publish_returns(monkeypatch, _published_result())

    async def _died_before_reconcile(self, item, result):
        return None

    monkeypatch.setattr(
        PublishOutbox, "_reconcile_published_job", _died_before_reconcile,
    )
    assert asyncio.run(outbox.process_item(item)) is True

    # The outbox is durably published but the job was never closed.
    assert [row["status"] for row in client.tables["publish_outbox"]] == ["published"]
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"

    monkeypatch.undo()
    asyncio.run(outbox._reconcile_published_job(item, None))

    assert client.tables["automation_jobs"][0]["status"] == "PUBLISHED"
    assert client.tables["automation_jobs"][0]["platform_post_id"] == POST_ID
    assert len(client.tables["publish_outbox"]) == 1


def test_uncertain_publish_keeps_the_delegated_handoff(monkeypatch):
    client = FakeSupabase(jobs=[_job_row()], outbox=[])
    outbox, item = _outbox_with_item(client, monkeypatch=monkeypatch)
    _publish_returns(monkeypatch, {"status": "uncertain", "error": "provider timeout"})

    assert asyncio.run(outbox.process_item(item)) is False

    assert [name for name, _ in client.rpc_calls] == ["quarantine_publish_outbox"]
    assert client.tables["automation_jobs"][0]["status"] == "DELEGATED"
    assert client.tables["automation_jobs"][0]["platform_post_id"] is None
    assert len(client.tables["publish_outbox"]) == 1
