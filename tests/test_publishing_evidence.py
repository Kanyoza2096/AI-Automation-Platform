from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from models.automation_job import AutomationJob, JobStatus
from services.job_service import JobService
from services.publishing_evidence import build_publishing_evidence_payload


class _Query:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.filters = []
        self.selected = None
        self.ordering = None
        self.limit_value = None

    def select(self, columns):
        self.selected = columns
        return self

    def eq(self, column, value):
        self.filters.append((column, value))
        return self

    def order(self, column, desc=False):
        self.ordering = (column, desc)
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


class _Client:
    def __init__(self, rows=None):
        self.query = _Query(rows)

    def table(self, name):
        assert name == "automation_jobs"
        return self.query


@pytest.mark.asyncio
async def test_job_service_workspace_reader_requires_tenant_and_applies_workspace_filter():
    client = _Client([])
    service = JobService(supabase_client=client)

    rows = await service.find_by_workspace("workspace-alpha", limit=500)

    assert rows == []
    assert client.query.selected == "*"
    assert ("workspace_id", "workspace-alpha") in client.query.filters
    assert client.query.ordering == ("created_at", True)
    assert client.query.limit_value == 200


@pytest.mark.asyncio
async def test_job_service_workspace_reader_rejects_missing_workspace():
    service = JobService(supabase_client=_Client([]))
    with pytest.raises(ValueError, match="workspace_id is required"):
        await service.find_by_workspace("")


def test_publishing_projection_links_facebook_receipt_to_workspace_job():
    job = AutomationJob(
        id="job-row-1",
        job_id="pub-job-1",
        idempotency_key="brand-a-slot-1",
        workspace_id="workspace-alpha",
        brand_id="brand-a",
        status=JobStatus.PUBLISHED,
        platform="facebook",
        platform_post_id="fb-post-123",
        result={
            "receipt": {
                "platform": "facebook",
                "platform_post_id": "fb-post-123",
                "page_id": "must-not-leak",
                "account_id": "must-not-leak",
            },
            "caption": "must-not-leak",
        },
        updated_at="2026-12-04T10:00:00+00:00",
    )
    payload = build_publishing_evidence_payload(
        workspace_id="workspace-alpha",
        jobs=[job],
        post_history=[{
            "id": "history-1",
            "workspace_id": "workspace-alpha",
            "brand_id": "brand-a",
            "facebook_post_id": "fb-post-123",
            "published_at": "2026-12-04T09:59:00+00:00",
            "decision_id": "decision-1",
        }],
    )

    assert payload["authority"]["read_only"] is True
    assert payload["authority"]["scheduler_remains_authoritative"] is True
    assert payload["summary"]["published_jobs"] == 1
    assert payload["summary"]["confirmed_facebook_receipts"] == 1
    assert payload["summary"]["receipts_linked_to_jobs"] == 1
    receipt = payload["receipts"][0]
    assert receipt["job_id"] == "pub-job-1"
    assert receipt["job_match_status"] == "matched"
    assert "caption" not in receipt
    assert "page_id" not in str(payload)
    assert "account_id" not in str(payload)
    assert "must-not-leak" not in str(payload)


def test_publishing_projection_preserves_unknown_engagement_and_source_failure():
    payload = build_publishing_evidence_payload(
        workspace_id="workspace-alpha",
        jobs=[],
        post_history=[],
        source_errors={"social_engagement_observations": "read_failed"},
    )

    assert payload["sources"]["post_history"]["status"] == "empty"
    assert payload["sources"]["social_engagement_observations"]["status"] == "unavailable"
    assert payload["sources"]["social_engagement_observations"]["row_count"] is None
    assert payload["summary"]["verified_engagement_observation_rows"] is None
    assert payload["engagement"]["metrics"] is None

def test_publishing_projection_does_not_call_jobs_unmatched_when_history_is_unavailable():
    job = AutomationJob(
        id="job-row-2",
        job_id="pub-job-2",
        idempotency_key="brand-a-slot-2",
        workspace_id="workspace-alpha",
        brand_id="brand-a",
        status=JobStatus.PUBLISHED,
        platform="facebook",
        platform_post_id="fb-post-456",
    )
    payload = build_publishing_evidence_payload(
        workspace_id="workspace-alpha",
        jobs=[job],
        post_history=[],
        source_errors={"post_history": "read_failed"},
    )

    assert payload["sources"]["post_history"]["status"] == "unavailable"
    assert payload["summary"]["jobs_without_post_history_match"] is None
    assert payload["unlinked_jobs"] == []
