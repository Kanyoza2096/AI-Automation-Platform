"""Bounded advisory coverage for aged CREATED/QUEUED automation jobs.

The 6h attention threshold and status derivation are unchanged. The advisory
names stuck lifecycle states for operators and must never dispatch a retry,
mutate a job, or reuse the Director recovery trigger (whose consumer runs a
failed-job sweep).
"""

import asyncio
import logging

from services.job_stats_service import JobStatsService


class FakeBus:
    def __init__(self):
        self.published = []
        self._loop = None

    async def publish(self, event_name, payload, **kwargs):
        self.published.append((event_name, payload, kwargs))


def _service(stats, bus=None):
    service = JobStatsService(supabase_client=object(), event_bus=bus)
    service.get_stats = lambda brand_id=None: stats
    return service


def _aged_stats(created=2, queued=1, oldest=410.0, failed=0, stale=0, retry_pending=0):
    status_counts = {"CREATED": created, "QUEUED": queued}
    if failed:
        status_counts["FAILED"] = failed
    if stale:
        status_counts["STALE"] = stale
    if retry_pending:
        status_counts["RETRY_PENDING"] = retry_pending
    return {
        "today": {"total": 0, "published": 0, "failed": 0, "retrying": 0, "active": 0},
        "status_counts": status_counts,
        "active_jobs": created + queued + failed + stale + retry_pending,
        "oldest_active_minutes": oldest,
    }


def test_aged_created_and_queued_jobs_produce_a_read_only_advisory():
    bus = FakeBus()
    service = _service(_aged_stats(), bus=bus)

    result = service.health_check()

    # 410 minutes >= the preserved 6h attention threshold.
    assert result["status"] == "degraded"
    advisory = result["advisory"]
    assert advisory["code"] == "aged_active_jobs"
    assert advisory["created"] == 2
    assert advisory["queued"] == 1
    assert advisory["oldest_active_minutes"] == 410.0
    assert advisory["attention_threshold_minutes"] == 360
    assert advisory["automatic_retry"] is False
    assert advisory["mutation"] == "none"
    # Active age alone is not a Director recovery trigger.
    assert bus.published == []


def test_no_advisory_below_the_attention_threshold():
    service = _service(_aged_stats(created=3, queued=0, oldest=59.0))

    result = service.health_check()

    assert result["status"] == "healthy"
    assert "advisory" not in result


def test_no_advisory_when_only_non_created_states_are_aged():
    stats = _aged_stats(created=0, queued=0, oldest=500.0)
    stats["status_counts"]["RUNNING"] = 2
    service = _service(stats)

    result = service.health_check()

    assert result["status"] == "degraded"
    assert "advisory" not in result


def test_advisory_is_logged_once_per_episode(caplog):
    service = _service(_aged_stats())

    with caplog.at_level(logging.WARNING, logger="kanyoza.services.job_stats_service"):
        service.health_check()
        service.health_check()

    advisories = [
        record for record in caplog.records
        if "aged_active_jobs_advisory" in record.getMessage()
    ]
    assert len(advisories) == 1


def test_failed_threshold_still_dispatches_the_existing_recovery_event():
    async def scenario():
        bus = FakeBus()
        service = _service(
            _aged_stats(created=0, queued=0, oldest=30.0, failed=9), bus=bus,
        )
        result = service.health_check()
        await asyncio.sleep(0)
        return result, bus

    result, bus = asyncio.run(scenario())

    # Dispatch happens one job before the degraded boundary (>=10 FAILED).
    assert result["status"] == "healthy"
    assert "advisory" not in result
    assert len(bus.published) == 1
    event_name, payload, _kwargs = bus.published[0]
    assert event_name == "director.automation_job_recovery.requested"
    assert payload["trigger"] == "automation_job_failure_threshold"
    assert payload["failed_jobs"] == 9
    assert payload["automatic_retry"] is False
    assert payload["publication_replay_allowed"] is False
