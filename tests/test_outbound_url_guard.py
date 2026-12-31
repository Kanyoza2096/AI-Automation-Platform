"""The outbound URL guard must be functional *and* wired.

`core/ssrf_guard.py` existed but was never called, and it could not have been:
`_is_private_ip` returned True for anything that was not an address literal, so
every DNS hostname was rejected as `private_ip_literal`. The first test in this
file is the regression test for that defect.
"""
import socket

import pytest

from core.ssrf_guard import (
    SSRFBlockedError,
    guard_outbound_url,
    validate_public_http_url,
)
from utils.http_client import AsyncHttpClient, HttpClient

PUBLIC_URL = "https://graph.facebook.com/v19.0/me"


# ── the guard itself ──────────────────────────────────────────────────────────


def test_public_hostname_is_allowed():
    """Regression: a hostname is not an address literal and must not be blocked."""
    assert validate_public_http_url(PUBLIC_URL, resolve_dns=False) == (True, "ok")
    assert validate_public_http_url("https://api.notion.com/v1/search", resolve_dns=False) == (True, "ok")


@pytest.mark.parametrize(
    "url,reason",
    [
        ("http://127.0.0.1/admin", "private_ip_literal"),
        ("http://10.1.2.3/internal", "private_ip_literal"),
        ("http://192.168.0.5/", "private_ip_literal"),
        ("http://169.254.169.254/latest/meta-data/", "private_ip_literal"),
        ("http://localhost/", "blocked_host"),
        ("http://metadata.google.internal/", "blocked_host"),
        ("http://service.internal/", "blocked_host"),
        ("http://printer.local/", "blocked_host"),
        ("file:///etc/passwd", "scheme_not_allowed"),
        ("", "empty_url"),
        ("https:///no-host", "missing_host"),
    ],
)
def test_non_public_destinations_are_rejected(url, reason):
    ok, actual = validate_public_http_url(url, resolve_dns=False)
    assert ok is False
    assert actual == reason


def test_dns_resolution_blocks_a_hostname_that_resolves_to_a_private_address(monkeypatch):
    def _fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    ok, reason = validate_public_http_url(PUBLIC_URL, resolve_dns=True)
    assert ok is False
    assert reason == "resolves_to_private:10.0.0.7"


def test_dns_resolution_allows_a_public_address(monkeypatch):
    def _fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("31.13.71.36", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    assert validate_public_http_url(PUBLIC_URL, resolve_dns=True) == (True, "ok")


def test_guard_raises_with_a_machine_readable_reason():
    with pytest.raises(SSRFBlockedError) as excinfo:
        guard_outbound_url("http://127.0.0.1:8080/x")
    assert excinfo.value.reason == "private_ip_literal"


def test_guard_escape_hatch_permits_private_hosts():
    guard_outbound_url("http://127.0.0.1:8080/x", allow_private_hosts=True)


# ── the wired boundary ────────────────────────────────────────────────────────


class _RecordingSession:
    """Stands in for requests.Session so no test opens a socket."""

    def __init__(self):
        self.calls = []
        self.headers = {}

    def mount(self, *args, **kwargs):
        pass

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        raise AssertionError(f"network call attempted: {url}")

    def close(self):
        pass


def _client_with_recording_session(**kwargs) -> tuple[HttpClient, _RecordingSession]:
    client = HttpClient("test", default_timeout=5, **kwargs)
    session = _RecordingSession()
    client._session = session
    return client, session


def test_sync_client_blocks_private_targets_before_any_request():
    client, session = _client_with_recording_session()
    with pytest.raises(SSRFBlockedError):
        client.get("http://169.254.169.254/latest/meta-data/")
    assert session.calls == []


def test_sync_client_still_sends_public_requests():
    client, session = _client_with_recording_session()
    with pytest.raises(AssertionError, match="network call attempted"):
        client.get(PUBLIC_URL)
    assert session.calls == [("GET", PUBLIC_URL)]


def test_sync_client_escape_hatch_reaches_the_private_target():
    client, session = _client_with_recording_session(allow_private_hosts=True)
    with pytest.raises(AssertionError, match="network call attempted"):
        client.get("http://127.0.0.1:8000/health")
    assert session.calls == [("GET", "http://127.0.0.1:8000/health")]


@pytest.mark.asyncio
async def test_async_client_blocks_private_targets_before_any_request():
    class _NeverCalled:
        async def request(self, *args, **kwargs):
            raise AssertionError("network call attempted")

    client = AsyncHttpClient("test")
    client._client = _NeverCalled()
    with pytest.raises(SSRFBlockedError):
        await client.request("GET", "http://127.0.0.1/")
