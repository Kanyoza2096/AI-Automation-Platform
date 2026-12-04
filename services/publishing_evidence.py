"""Read-only, workspace-scoped publishing evidence projection for Director.

This module deliberately projects only identifiers, lifecycle states, receipt
timestamps and verified engagement aggregates. It never returns captions,
tokens, account/page identifiers or raw provider payloads.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping


def _value(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _text(value: Any) -> str:
    if value is None:
        return ""
    raw = getattr(value, "value", value)
    return str(raw).strip()


def _job_post_ids(job: Any) -> set[str]:
    candidates = {
        _text(_value(job, "platform_post_id")),
    }
    result = _value(job, "result")
    if not isinstance(result, Mapping):
        result = {}
    for key in ("platform_post_id", "provider_post_id", "post_id"):
        candidates.add(_text(result.get(key)))
    receipt = result.get("receipt")
    if isinstance(receipt, Mapping):
        for key in ("platform_post_id", "provider_post_id", "post_id"):
            candidates.add(_text(receipt.get(key)))
    return {item for item in candidates if item}


def _source(rows: list[dict], *, timestamp: str, unavailable: bool = False) -> dict:
    return {
        "status": "unavailable" if unavailable else ("available" if rows else "empty"),
        "row_count": None if unavailable else len(rows),
        "latest_observed_at": None if unavailable else max(
            (_text(row.get(timestamp)) for row in rows if row.get(timestamp)),
            default=None,
        ),
        "read_only": True,
    }


def build_publishing_evidence_payload(
    *,
    workspace_id: str,
    jobs: Iterable[Any],
    post_history: Iterable[Mapping[str, Any]],
    deliveries: Iterable[Mapping[str, Any]] = (),
    engagement_observations: Iterable[Mapping[str, Any]] = (),
    post_records: Iterable[Mapping[str, Any]] = (),
    campaign_outcomes: Iterable[Mapping[str, Any]] = (),
    observed_at: str | None = None,
    source_errors: Mapping[str, str] | None = None,
) -> dict:
    """Project bounded rows that have already been filtered by workspace."""
    if not _text(workspace_id):
        raise ValueError("workspace_id is required")

    job_rows = list(jobs or [])
    history_rows = [dict(row) for row in (post_history or [])]
    delivery_rows = [dict(row) for row in (deliveries or [])]
    engagement_rows = [dict(row) for row in (engagement_observations or [])]
    post_rows = [dict(row) for row in (post_records or [])]
    outcome_rows = [dict(row) for row in (campaign_outcomes or [])]
    source_errors = dict(source_errors or {})
    history_unavailable = bool(source_errors.get("post_history"))

    jobs_by_post_id: dict[str, Any] = {}
    job_status_counts: Counter[str] = Counter()
    for job in job_rows:
        job_status = _text(_value(job, "status", "UNKNOWN")).upper() or "UNKNOWN"
        job_status_counts[job_status] += 1
        for post_id in _job_post_ids(job):
            jobs_by_post_id.setdefault(post_id, job)

    receipts: list[dict] = []
    matched_job_ids: set[str] = set()
    for row in history_rows:
        post_id = _text(row.get("facebook_post_id"))
        published_at = _text(row.get("published_at")) or None
        matched_job = jobs_by_post_id.get(post_id) if post_id else None
        job_id = _text(_value(matched_job, "job_id")) if matched_job is not None else ""
        if job_id:
            matched_job_ids.add(job_id)
        receipts.append({
            "history_id": _text(row.get("id")) or None,
            "brand_id": _text(row.get("brand_id")) or None,
            "platform": "facebook",
            "platform_post_id": post_id or None,
            "published_at": published_at,
            "created_at": _text(row.get("created_at")) or None,
            "decision_id": _text(row.get("decision_id")) or None,
            "degraded": row.get("degraded"),
            "media_status": _text(row.get("media_status")) or None,
            "intelligence_mode": _text(row.get("intelligence_mode")) or None,
            "receipt_confirmed": bool(post_id and published_at),
            "receipt_source": "post_history",
            "job_match_status": "matched" if matched_job is not None else "no_matching_job",
            "job_id": job_id or None,
            "job_status": (
                _text(_value(matched_job, "status")).upper()
                if matched_job is not None else None
            ),
            "job_updated_at": (
                _text(_value(matched_job, "updated_at")) or None
                if matched_job is not None else None
            ),
        })

    receipts.sort(key=lambda row: row.get("published_at") or "", reverse=True)

    unlinked_jobs = []
    if not history_unavailable:
        for job in job_rows:
            job_id = _text(_value(job, "job_id"))
            post_ids = _job_post_ids(job)
            if job_id in matched_job_ids:
                continue
            unlinked_jobs.append({
                "job_id": job_id or None,
                "brand_id": _text(_value(job, "brand_id")) or None,
                "status": _text(_value(job, "status", "UNKNOWN")).upper() or "UNKNOWN",
                "platform": _text(_value(job, "platform")) or None,
                "platform_post_id_present": bool(post_ids),
                "updated_at": _text(_value(job, "updated_at")) or None,
                "reason": "no_matching_post_history_receipt",
            })

    verified_engagement = [
        row for row in engagement_rows if row.get("verified") is True
    ]
    engagement_unavailable = bool(source_errors.get("social_engagement_observations"))
    history_unavailable = bool(source_errors.get("post_history"))
    engagement_summary = {
        "row_count": None if engagement_unavailable else len(engagement_rows),
        "verified_row_count": None if engagement_unavailable else len(verified_engagement),
        "unverified_or_unknown_row_count": (
            None if engagement_unavailable
            else len(engagement_rows) - len(verified_engagement)
        ),
        "metrics": (
            None if engagement_unavailable or not verified_engagement else {
                key: sum(int(row.get(key) or 0) for row in verified_engagement)
                for key in ("likes", "comments", "shares", "impressions", "reach", "clicks")
            }
        ),
        "latest_measured_at": None if engagement_unavailable else max(
            (_text(row.get("measured_at")) for row in engagement_rows if row.get("measured_at")),
            default=None,
        ),
    }

    published_jobs = sum(
        1 for job in job_rows if _text(_value(job, "status")).upper() == "PUBLISHED"
    )
    jobs_with_post_id = sum(1 for job in job_rows if _job_post_ids(job))
    confirmed_receipts = sum(1 for row in receipts if row["receipt_confirmed"])
    matched_receipts = sum(1 for row in receipts if row["job_match_status"] == "matched")

    observed = observed_at or datetime.now(timezone.utc).isoformat()
    return {
        "workspace_id": _text(workspace_id),
        "observed_at": observed,
        "authority": {
            "read_only": True,
            "scheduler_remains_authoritative": True,
            "execution_performed": False,
            "publishing_resumed": False,
        },
        "sources": {
            "automation_jobs": _source(
                [{"updated_at": _text(_value(job, "updated_at"))} for job in job_rows],
                timestamp="updated_at",
                unavailable=bool(source_errors.get("automation_jobs")),
            ),
            "post_history": _source(history_rows, timestamp="published_at", unavailable=bool(source_errors.get("post_history"))),
            "content_social_deliveries": _source(delivery_rows, timestamp="updated_at", unavailable=bool(source_errors.get("content_social_deliveries"))),
            "social_engagement_observations": _source(engagement_rows, timestamp="measured_at", unavailable=bool(source_errors.get("social_engagement_observations"))),
            "posts": _source(post_rows, timestamp="updated_at", unavailable=bool(source_errors.get("posts"))),
            "social_campaign_outcomes": _source(outcome_rows, timestamp="updated_at", unavailable=bool(source_errors.get("social_campaign_outcomes"))),
        },
        "summary": {
            "automation_jobs": len(job_rows),
            "published_jobs": published_jobs,
            "jobs_with_platform_post_id": jobs_with_post_id,
            "jobs_without_post_history_match": None if history_unavailable else len(unlinked_jobs),
            "facebook_post_history_receipts": None if history_unavailable else len(receipts),
            "confirmed_facebook_receipts": None if history_unavailable else confirmed_receipts,
            "receipts_linked_to_jobs": None if history_unavailable else matched_receipts,
            "receipts_without_matching_job": None if history_unavailable else len(receipts) - matched_receipts,
            "content_social_delivery_rows": None if source_errors.get("content_social_deliveries") else len(delivery_rows),
            "engagement_observation_rows": None if engagement_unavailable else len(engagement_rows),
            "verified_engagement_observation_rows": None if engagement_unavailable else len(verified_engagement),
            "post_analytics_rows": None if source_errors.get("posts") else len(post_rows),
            "social_campaign_outcome_rows": None if source_errors.get("social_campaign_outcomes") else len(outcome_rows),
            "job_status_counts": dict(sorted(job_status_counts.items())),
        },
        "receipts": receipts,
        "unlinked_jobs": unlinked_jobs,
        "engagement": engagement_summary,
        "engagement_observations": [
            {
                "observation_id": _text(row.get("observation_id")) or None,
                "platform": _text(row.get("platform")) or None,
                "verified": row.get("verified"),
                "measured_at": _text(row.get("measured_at")) or None,
                **{
                    key: row.get(key)
                    for key in ("likes", "comments", "shares", "impressions", "reach", "clicks", "engagement_rate")
                    if row.get(key) is not None
                },
                "source": _text(row.get("source")) or None,
            }
            for row in engagement_rows[:20]
        ],
        "campaign_outcomes": [
            {
                "outcome_record_id": _text(row.get("outcome_record_id")) or None,
                "outcome_state": _text(row.get("outcome_state")) or None,
                "business_success": row.get("business_success"),
                "attribution_basis": _text(row.get("attribution_basis")) or None,
                "explicit_campaign_attribution": row.get("explicit_campaign_attribution"),
                "confidence": row.get("confidence"),
                "updated_at": _text(row.get("updated_at")) or None,
            }
            for row in outcome_rows[:20]
        ],
    }


__all__ = ["build_publishing_evidence_payload"]
