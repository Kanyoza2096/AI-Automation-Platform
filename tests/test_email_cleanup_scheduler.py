from __future__ import annotations

from services import email_cleanup_scheduler as scheduler


def test_cleanup_scheduler_waits_for_google_oauth_configuration(monkeypatch):
    monkeypatch.setenv("KDO_EMAIL_CLEANUP_AUTOMATION_ENABLED", "true")
    for name in (
        "GOOGLE_OAUTH_CLIENT_ID",
        "GOOGLE_OAUTH_CLIENT_SECRET",
        "GOOGLE_OAUTH_REDIRECT_URI",
    ):
        monkeypatch.delenv(name, raising=False)
    assert scheduler._enabled() is False


def test_cleanup_scheduler_honours_explicit_disable(monkeypatch):
    monkeypatch.setenv("KDO_EMAIL_CLEANUP_AUTOMATION_ENABLED", "false")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "client")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("GOOGLE_OAUTH_REDIRECT_URI", "https://kdo.test/callback")
    assert scheduler._enabled() is False


def test_cleanup_scheduler_enables_after_oauth_configuration(monkeypatch):
    monkeypatch.setenv("KDO_EMAIL_CLEANUP_AUTOMATION_ENABLED", "true")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "client")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("GOOGLE_OAUTH_REDIRECT_URI", "https://kdo.test/callback")
    assert scheduler._enabled() is True


def test_cleanup_interval_is_bounded(monkeypatch):
    monkeypatch.setenv("KDO_EMAIL_CLEANUP_INTERVAL_SECONDS", "1")
    assert scheduler._interval_seconds() == scheduler.MIN_INTERVAL_SECONDS
    monkeypatch.setenv("KDO_EMAIL_CLEANUP_INTERVAL_SECONDS", "999999")
    assert scheduler._interval_seconds() == scheduler.MAX_INTERVAL_SECONDS


def test_cleanup_cycle_is_hard_capped_at_100_messages_per_account():
    assert scheduler.MAX_MESSAGES_PER_ACCOUNT_CYCLE == 100
    assert scheduler.CLEANUP_BATCH_SIZE == 20
    assert scheduler.CLEANUP_BATCHES_PER_CYCLE == 5
