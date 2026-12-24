"""Redis REST endpoint normalization and bounded availability recovery tests."""
from __future__ import annotations

import time

import pytest

from core.redis_client import RedisConfig, RedisConnectionError, UpstashRedisClient


class _Response:
    def __init__(self, status_code: int = 200, payload=None):
        self.status_code = status_code
        self._payload = payload or {"result": "PONG"}
        self.headers = {}
        self.text = "sanitized test response"

    def json(self):
        return self._payload


class _Session:
    def __init__(self, response=None):
        self.headers = {}
        self.response = response or _Response()
        self.get_urls = []
        self.post_urls = []

    def get(self, url, timeout=None):
        self.get_urls.append(url)
        return self.response

    def post(self, url, json=None, timeout=None):
        self.post_urls.append((url, json))
        return self.response


def _client(url="https://test-kdo.upstash.io", *, enabled=False):
    return UpstashRedisClient(
        RedisConfig(url=url, token="test-token", enabled=enabled, max_retries=0)
    )


def test_upstash_ping_normalizes_trailing_slash(monkeypatch):
    session = _Session()
    monkeypatch.setattr("core.redis_client.requests.Session", lambda: session)

    client = _client("https://test-kdo.upstash.io/", enabled=True)

    assert client.is_available is True
    assert session.get_urls == ["https://test-kdo.upstash.io/ping"]


def test_malformed_upstash_path_fails_closed_without_network_request(monkeypatch):
    session = _Session()
    monkeypatch.setattr("core.redis_client.requests.Session", lambda: session)

    client = _client("https://test-kdo.upstash.io/rest/", enabled=True)

    assert client.is_available is False
    assert session.get_urls == []
    assert session.post_urls == []


def test_failed_startup_probe_recovers_after_retry_interval(monkeypatch):
    session = _Session(_Response(status_code=400, payload={"error": "bad request"}))
    monkeypatch.setattr("core.redis_client.requests.Session", lambda: session)

    client = _client(enabled=True)
    assert client.is_available is False
    assert len(session.get_urls) == 1

    session.response = _Response(status_code=200, payload={"result": "PONG"})
    client._last_availability_probe_at = (
        time.monotonic() - client._availability_probe_interval_seconds - 1
    )

    assert client.is_available is True
    assert len(session.get_urls) == 2


def test_failed_probe_is_not_retried_before_cooldown(monkeypatch):
    session = _Session(_Response(status_code=400, payload={"error": "bad request"}))
    monkeypatch.setattr("core.redis_client.requests.Session", lambda: session)

    client = _client(enabled=True)
    assert client.is_available is False
    attempts_after_startup = len(session.get_urls)

    assert client.is_available is False
    assert len(session.get_urls) == attempts_after_startup


def test_failed_recovery_probe_remains_unavailable_and_rate_limited(monkeypatch):
    session = _Session(_Response(status_code=400, payload={"error": "bad request"}))
    monkeypatch.setattr("core.redis_client.requests.Session", lambda: session)

    client = _client(enabled=True)
    assert client.is_available is False
    client._last_availability_probe_at = (
        time.monotonic() - client._availability_probe_interval_seconds - 1
    )

    assert client.is_available is False
    attempts_after_retry = len(session.get_urls)
    assert attempts_after_retry == 2

    assert client.is_available is False
    assert len(session.get_urls) == attempts_after_retry



class _WriteFailureSession:
    def __init__(self):
        self.headers = {}
        self.get_urls = []
        self.post_urls = []

    def get(self, url, timeout=None):
        self.get_urls.append(url)
        return _Response(status_code=200, payload={"result": "PONG"})

    def post(self, url, json=None, timeout=None):
        self.post_urls.append((url, json))
        return _Response(status_code=400, payload={"error": "sanitized write rejection"})


def test_distributed_set_logs_http_status_without_secrets_or_key_material(monkeypatch, caplog):
    session = _WriteFailureSession()
    monkeypatch.setattr("core.redis_client.requests.Session", lambda: session)

    client = _client(enabled=True)

    with pytest.raises(RedisConnectionError):
        client.set_distributed("private-nonce-key", "private-nonce-value", ex=60, nx=True)

    assert "reason_code=http_400" in caplog.text
    assert "test-token" not in caplog.text
    assert "private-nonce-key" not in caplog.text
    assert "private-nonce-value" not in caplog.text


def test_successful_ping_refreshes_cached_availability_immediately(monkeypatch):
    session = _Session(_Response(status_code=200, payload={"result": "PONG"}))
    client = _client(enabled=False)
    client.config.enabled = True
    client._session = session
    client._available = False

    assert client.ping() is True
    assert client._available is True
    assert client.is_available is True
    assert session.get_urls == ["https://test-kdo.upstash.io/ping"]


def test_failed_ping_clears_cached_availability(monkeypatch):
    session = _Session(_Response(status_code=400, payload={"error": "bad request"}))
    client = _client(enabled=False)
    client.config.enabled = True
    client._session = session
    client._available = True

    with pytest.raises(RedisConnectionError):
        client.ping()

    assert client._available is False
