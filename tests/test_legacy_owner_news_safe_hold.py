"""Legacy owner News/trending routes are an explicit safe hold.

The obsolete News publishing feature must not perform any external publish
through the legacy owner commands (``!news`` / ``!technews`` / ``!malawinews`` /
``!trending`` and ``/news``). Its provider entry points are fenced; these
regressions lock that in without re-enabling the disabled news pipeline.
"""

from __future__ import annotations

import queue
import threading

import pytest

from scheduler.post_scheduler import PostScheduler
from services import news_scraper as news_module


def _forbid_fetch(*_args, **_kwargs):
    raise AssertionError("fenced news path must not fetch or publish")


def test_news_scraper_post_news_is_fenced_without_fetching(monkeypatch):
    scraper = news_module.NewsScraper()
    monkeypatch.setattr(scraper, "_fetch_from_rss", _forbid_fetch)
    monkeypatch.setattr(scraper, "_scrape_pages", _forbid_fetch)

    assert scraper.post_news(category="technology") is False


def test_news_scraper_post_trending_is_fenced_without_fetching(monkeypatch):
    scraper = news_module.NewsScraper()
    monkeypatch.setattr(scraper, "_fetch_from_rss", _forbid_fetch)

    assert scraper.post_trending() is False


def test_post_scheduler_publish_news_is_a_noop(monkeypatch):
    scheduler = PostScheduler.__new__(PostScheduler)
    scheduler.last_post_time = None
    scheduler.last_news_post_time = None

    provider_calls: list = []

    class _SpyScraper:
        def post_news(self, category=None):
            provider_calls.append(category)
            return True

    monkeypatch.setattr("scheduler.post_scheduler.news_scraper", _SpyScraper())

    scheduler._publish_news(category="technology")

    assert provider_calls == []
    assert scheduler.last_news_post_time is None
    assert scheduler.last_post_time is None


def test_owner_force_news_reports_without_publishing(monkeypatch):
    import routes.owner as owner_module

    sent: list = []

    class _FakeFacebook:
        def send_message(self, sender_id, text):
            sent.append(text)

    requested: list = []

    class _FencedScheduler:
        def force_news(self, category=None):
            requested.append(category)
            return False

    monkeypatch.setattr(owner_module, "facebook", _FakeFacebook())
    monkeypatch.setattr(owner_module, "scheduler", _FencedScheduler())

    owner_module.OwnerCommands()._do_force_news("owner-1", "technology")

    assert requested == ["technology"]
    assert sent and "technology" in sent[-1]


def test_owner_trending_uses_the_fenced_scraper(monkeypatch):
    import routes.owner as owner_module

    sent: list = []

    class _FakeFacebook:
        def send_message(self, sender_id, text):
            sent.append(text)

    monkeypatch.setattr(owner_module, "facebook", _FakeFacebook())
    # Real singleton post_trending() is fenced; forbid any network fetch.
    monkeypatch.setattr(news_module.news_scraper, "_fetch_from_rss", _forbid_fetch)

    owner_module.OwnerCommands()._do_force_trending("owner-1")

    assert sent and "Trending" in sent[-1]


def test_owner_slash_news_holds_without_a_provider_publish(monkeypatch):
    from routes.owner_commands import OwnerCommands

    sent: list = []

    class _FakeFacebook:
        def send_message(self, sender_id, text):
            sent.append(text)

    scheduler = PostScheduler.__new__(PostScheduler)
    scheduler._job_queue = queue.Queue(maxsize=8)
    scheduler._publish_lock = threading.Lock()
    scheduler.last_post_time = None
    scheduler.last_news_post_time = None
    scheduler.workflow_factory = None
    scheduler._current_pipeline_status = {
        "status": "idle", "current_step": "", "progress": 0,
        "topic": "", "platforms": [],
    }

    provider_calls: list = []

    class _SpyScraper:
        def post_news(self, category=None):
            provider_calls.append(category)
            return True

    monkeypatch.setattr("scheduler.post_scheduler.news_scraper", _SpyScraper())

    commands = OwnerCommands(facebook_service=_FakeFacebook(), post_scheduler=scheduler)
    commands._run_news_now("owner-1")

    # The command queued a news job but did not publish.
    assert provider_calls == []
    assert sent

    # Draining the queued job through the worker's publish step stays a no-op.
    job_type, kwargs = scheduler._job_queue.get_nowait()
    assert job_type == "news"
    scheduler._publish_news(kwargs.get("category"))
    assert provider_calls == []
