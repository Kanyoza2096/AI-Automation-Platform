"""PostScheduler must never bypass workspace-scoped Director content intake."""

import queue
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from scheduler.post_scheduler import PostScheduler


def _scheduler():
    scheduler = PostScheduler.__new__(PostScheduler)
    scheduler._current_pipeline_status = {
        "status": "idle",
        "current_step": "",
        "progress": 0,
        "topic": "",
        "platforms": [],
    }
    scheduler.workflow_factory = Mock(name="legacy_workflow_factory")
    scheduler._publish_lock = Mock()
    scheduler._job_queue = queue.Queue(maxsize=10)
    scheduler._running = True
    scheduler._subthreads_running = True
    scheduler._lock = threading.Lock()
    scheduler._fired_slots = set()
    scheduler.content_hours_utc = [datetime.now(timezone.utc).hour]
    scheduler.news_hours_utc = []
    scheduler.last_post_time = None
    scheduler.last_news_post_time = None
    scheduler.last_engagement_check = None
    scheduler.min_interval = timedelta(minutes=90)
    scheduler._flush_state_file = Mock()
    return scheduler


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_legacy_direct_publish_entrypoints_always_hold(monkeypatch, enabled):
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", enabled)
    scheduler = _scheduler()

    scheduler._publish_content()
    scheduler._do_publish_content()
    assert scheduler.force_post() is False
    result = scheduler.run_content_now()

    assert result["ok"] is False
    assert result["held"] is True
    assert result["reason_code"] == "director_content_intake_required"
    assert scheduler._job_queue.empty()
    scheduler.workflow_factory.assert_not_called()
    scheduler._publish_lock.acquire.assert_not_called()


def test_schedule_producer_does_not_mark_or_enqueue_legacy_content(monkeypatch):
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", "true")
    scheduler = _scheduler()
    scheduler._check_and_enqueue()

    assert scheduler._fired_slots == set()
    assert scheduler._job_queue.empty()
    scheduler._flush_state_file.assert_not_called()
    assert scheduler._current_pipeline_status["status"] == "held"
    assert scheduler._current_pipeline_status["entry_point"] == "scheduled_producer"


def test_content_enqueue_is_rejected_even_when_routing_is_enabled(monkeypatch):
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", "true")
    scheduler = _scheduler()

    scheduler._enqueue_job("content")

    assert scheduler._job_queue.empty()
    assert scheduler._current_pipeline_status["status"] == "held"
    assert scheduler._current_pipeline_status["entry_point"] == "queue_enqueue"


def test_worker_drains_preexisting_content_job_without_calling_publisher(monkeypatch):
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", "true")
    scheduler = _scheduler()
    scheduler._job_queue.put(("content", {}))
    scheduler._job_queue.put(None)
    scheduler._publish_content = Mock()

    scheduler._worker()

    scheduler._publish_content.assert_not_called()
    scheduler.workflow_factory.assert_not_called()
    assert scheduler._current_pipeline_status["status"] == "held"
    assert scheduler._current_pipeline_status["entry_point"] == "queue_worker_drain"


def test_post_now_and_status_report_the_hold_truthfully(monkeypatch):
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", "true")
    scheduler = _scheduler()
    scheduler._publish_lock = threading.Lock()

    message = scheduler.post_now()
    status = scheduler.get_status()

    assert message.startswith("held:")
    assert status["pipeline_status"] == "held"
    assert status["pipeline_reason_code"] == "director_content_intake_required"
    assert status["pipeline_entry_point"] == "post_now"



def test_legacy_news_controls_return_explicit_hold_without_queueing():
    scheduler = _scheduler()

    scheduler._enqueue_job("news", category="technology")
    assert scheduler._job_queue.empty()

    result = scheduler.hold_legacy_news("test_entry")
    assert result["ok"] is False
    assert result["held"] is True
    assert result["reason_code"] == "director_news_intake_required"
    assert scheduler._current_pipeline_status["entry_point"] == "test_entry"

    assert scheduler.force_news("technology") is False
    assert scheduler._job_queue.empty()
    assert scheduler.post_news_now().startswith("held:")
    status = scheduler.get_status()
    assert status["pipeline_status"] == "held"
    assert status["pipeline_reason_code"] == "director_news_intake_required"
    assert status["pipeline_entry_point"] == "post_news_now"


def test_worker_drains_preexisting_news_job_as_safe_hold(monkeypatch):
    scheduler = _scheduler()
    from scheduler import post_scheduler as post_scheduler_module

    post_news = Mock(return_value=True)
    monkeypatch.setattr(post_scheduler_module.news_scraper, "post_news", post_news)
    scheduler._job_queue.put(("news", {"category": "technology"}))
    scheduler._job_queue.put(None)

    scheduler._worker()

    post_news.assert_not_called()
    assert scheduler._current_pipeline_status["status"] == "held"
    assert scheduler._current_pipeline_status["reason_code"] == "director_news_intake_required"
    assert scheduler._current_pipeline_status["entry_point"] == "scheduled_news_worker"
