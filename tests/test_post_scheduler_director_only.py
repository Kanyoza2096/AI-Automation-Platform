"""Legacy PostScheduler must never publish directly (Director-only routing).

PR #859's ``c2efe058`` made the global kill switch an unconditional safe hold
when content routing is *disabled*. These regressions cover the *enabled* case:
even with a configured ``workflow_factory`` the legacy singleton must safe-hold
and must not run the legacy publish workflow, because it has no workspace- or
brand-scoped context and therefore cannot route a mission through
Scheduler -> Director -> Swarm. Content must enter through the shared Director
content intake.
"""

from __future__ import annotations

import queue
import threading

import pytest

from scheduler.post_scheduler import PostScheduler

ROUTING_FLAG = "KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED"


class _SpyWorkflow:
    """Stand-in for a legacy publish workflow; records whether it ran."""

    def __init__(self) -> None:
        self.run_called = False
        self.steps: list = []

    def run(self):
        self.run_called = True
        return type("Result", (), {"steps": [], "total_ms": 0.0})()


def _bare_scheduler() -> PostScheduler:
    scheduler = PostScheduler.__new__(PostScheduler)
    scheduler._current_pipeline_status = {
        "status": "idle", "current_step": "", "progress": 0,
        "topic": "", "platforms": [],
    }
    scheduler.workflow_factory = None
    scheduler._job_queue = queue.Queue(maxsize=8)
    scheduler._publish_lock = threading.Lock()
    scheduler.last_post_time = None
    scheduler.last_news_post_time = None
    return scheduler


@pytest.fixture(autouse=True)
def _routing_enabled_by_default(monkeypatch):
    # Content routing is enabled by default; individual tests opt into a hold.
    monkeypatch.delenv(ROUTING_FLAG, raising=False)


def test_run_content_now_holds_even_with_a_configured_workflow_factory():
    scheduler = _bare_scheduler()
    spy = _SpyWorkflow()
    scheduler.workflow_factory = lambda: spy

    result = scheduler.run_content_now()

    assert spy.run_called is False
    assert result["ok"] is False
    assert result["held"] is True
    assert result["reason_code"] == "manual_requires_director_intake"
    assert scheduler._current_pipeline_status["status"] == "held"
    assert scheduler._current_pipeline_status["current_step"] == "director_intake_required"


def test_run_content_now_holds_when_kill_switch_disabled(monkeypatch):
    monkeypatch.setenv(ROUTING_FLAG, "false")
    scheduler = _bare_scheduler()
    spy = _SpyWorkflow()
    scheduler.workflow_factory = lambda: spy

    result = scheduler.run_content_now()

    assert spy.run_called is False
    assert result["held"] is True
    assert result["reason_code"] == "content_routing_disabled_globally"


def test_do_publish_content_never_runs_the_legacy_workflow():
    scheduler = _bare_scheduler()
    spy = _SpyWorkflow()
    scheduler.workflow_factory = lambda: spy

    scheduler._do_publish_content()

    assert spy.run_called is False
    assert scheduler._current_pipeline_status["status"] == "held"
    assert scheduler._current_pipeline_status["current_step"] == "director_intake_required"


def test_publish_content_holds_with_a_configured_workflow_factory():
    scheduler = _bare_scheduler()
    spy = _SpyWorkflow()
    scheduler.workflow_factory = lambda: spy

    scheduler._publish_content()

    assert spy.run_called is False
    assert scheduler._current_pipeline_status["status"] == "held"


def test_publish_content_holds_when_kill_switch_disabled(monkeypatch):
    monkeypatch.setenv(ROUTING_FLAG, "false")
    scheduler = _bare_scheduler()
    spy = _SpyWorkflow()
    scheduler.workflow_factory = lambda: spy

    scheduler._publish_content()

    assert spy.run_called is False
    # The disabled control returns before the legacy fence updates status.
    assert scheduler._current_pipeline_status["status"] == "idle"


def test_force_post_holds_and_enqueues_nothing_when_kill_switch_disabled(monkeypatch):
    monkeypatch.setenv(ROUTING_FLAG, "false")
    scheduler = _bare_scheduler()

    assert scheduler.force_post() is False
    assert scheduler._job_queue.qsize() == 0
