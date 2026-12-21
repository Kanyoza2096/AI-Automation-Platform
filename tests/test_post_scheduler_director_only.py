"""PostScheduler legacy entry points must never invoke a direct publishing workflow.

The workspace-scoped BrandScheduler owns Director intake. PostScheduler has no
trusted brand/workspace request context, so its content/news controls must hold.
"""
from unittest.mock import Mock

from scheduler.post_scheduler import PostScheduler


def _scheduler():
    scheduler = PostScheduler.__new__(PostScheduler)
    scheduler.workflow_factory = Mock(return_value=Mock())
    scheduler._publish_lock = Mock()
    scheduler._job_queue = Mock()
    scheduler._current_pipeline_status = {}
    return scheduler


def test_publish_content_holds_before_lock_or_workflow():
    scheduler = _scheduler()

    result = scheduler._publish_content()

    assert result is None
    scheduler._publish_lock.acquire.assert_not_called()
    scheduler.workflow_factory.assert_not_called()


def test_inner_legacy_publish_method_is_fenced_even_when_called_directly():
    scheduler = _scheduler()

    result = scheduler._do_publish_content()

    assert result is None
    scheduler.workflow_factory.assert_not_called()
    assert scheduler._current_pipeline_status["status"] == "held"
    assert scheduler._current_pipeline_status["current_step"] == "director_intake_required"


def test_manual_content_controls_do_not_enqueue_or_run_legacy_workflow():
    scheduler = _scheduler()

    assert scheduler.force_post() is False
    response = scheduler.run_content_now()

    assert response["ok"] is False
    assert response["held"] is True
    assert response["reason_code"] == "director_intake_required"
    scheduler._job_queue.put.assert_not_called()
    scheduler._publish_lock.acquire.assert_not_called()
    scheduler.workflow_factory.assert_not_called()


def test_unsupported_news_control_does_not_enqueue_legacy_news():
    scheduler = _scheduler()

    assert scheduler.force_news(category="politics") is False
    scheduler._job_queue.put.assert_not_called()
