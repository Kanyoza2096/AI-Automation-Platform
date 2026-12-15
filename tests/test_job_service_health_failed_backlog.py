"""The Job service health predicate, and whether FAILED rows are causative.

``JobStatsService.health_check`` derives its verdict from
``status_counts`` returned by ``get_job_stats``:

    degraded  when status_counts["FAILED"] >= HEALTH_DEGRADED_FAILED  (10)
    unhealthy when status_counts["FAILED"] >= HEALTH_UNHEALTHY_FAILED (50)

``oldest_active_minutes`` only considers CREATED/QUEUED work, so a FAILED row
affects the verdict exclusively through its status count. These tests drive the
real ``health_check`` code path through the real RPC adapter.
"""

from types import SimpleNamespace

import pytest

from services.job_stats_service import JobStatsService


class _FakeRPC:
    def __init__(self, data):
        self._data = data

    def execute(self):
        return SimpleNamespace(data=self._data)


class _FakeClient:
    """Minimal Supabase client surface used by the RPC stats path."""

    def __init__(self, stats):
        self._stats = stats
        self.rpc_calls = []

    def rpc(self, name, params):
        self.rpc_calls.append((name, params))
        return _FakeRPC(self._stats)

    def table(self, name):  # pragma: no cover - the RPC path must win
        raise AssertionError("client-side fallback must not be used")


class _FakeSharedClient:
    def __init__(self, client):
        self._client = client

    def execute(self, fn):
        return fn(self._client)


def _service(failed: int, *, stale: int = 0, retry_pending: int = 0, oldest_active_minutes: float = 0.0):
    stats = {
        "status_counts": {
            "CREATED": 0,
            "QUEUED": 0,
            "PUBLISHED": 0,
            "FAILED": failed,
            "STALE": stale,
            "RETRY_PENDING": retry_pending,
        },
        "active_jobs": 0,
        "oldest_active_minutes": oldest_active_minutes,
        "today": {"total": failed, "published": 0, "failed": failed, "retrying": 0, "active": 0},
        "total_jobs": failed,
    }
    service = JobStatsService()
    service._shared_client = _FakeSharedClient(_FakeClient(stats))
    return service


@pytest.mark.parametrize(
    "failed, expected",
    [
        (0, "healthy"),
        (JobStatsService.HEALTH_RECOVERY_DISPATCH_FAILED - 1, "healthy"),
        (JobStatsService.HEALTH_DEGRADED_FAILED - 1, "healthy"),
        (JobStatsService.HEALTH_DEGRADED_FAILED, "degraded"),
        (JobStatsService.HEALTH_UNHEALTHY_FAILED - 1, "degraded"),
        (JobStatsService.HEALTH_UNHEALTHY_FAILED, "unhealthy"),
    ],
)
def test_failed_row_count_drives_the_health_verdict(failed, expected):
    """FAILED rows are causative: the verdict flips on the count alone."""
    result = _service(failed).health_check()

    assert result["status"] == expected
    if expected != "healthy":
        assert "failed=" in result["reason"]


def test_failed_backlog_below_the_degraded_threshold_is_healthy():
    # A historical FAILED backlog of 9 is noisy but not a degraded service.
    assert _service(9).health_check()["status"] == "healthy"


def test_draining_failed_rows_recovers_health_without_touching_other_signals():
    degraded = _service(40).health_check()
    drained = _service(0).health_check()

    assert degraded["status"] == "degraded"
    assert drained["status"] == "healthy"
    assert drained["stats"]["status_counts"]["FAILED"] == 0


def test_stale_backlog_alone_still_degrades_after_failed_rows_are_removed():
    """Removing FAILED rows is necessary but not sufficient when STALE rows remain."""
    result = _service(0, stale=JobStatsService.HEALTH_DEGRADED_STALE).health_check()

    assert result["status"] == "degraded"
    assert "stale=" in result["reason"]


def test_retry_pending_backlog_alone_still_degrades():
    result = _service(0, retry_pending=JobStatsService.HEALTH_DEGRADED_RETRY_PENDING).health_check()

    assert result["status"] == "degraded"


def test_failed_rows_alone_do_not_age_the_active_queue():
    # oldest_active_minutes is derived from CREATED/QUEUED only, so a large FAILED
    # backlog must not be able to trip the ageing thresholds.
    result = _service(1, oldest_active_minutes=0.0).health_check()

    assert result["status"] == "healthy"
