import asyncio

import pytest

from services.verification.supervisor_health import VerificationReadinessProbe


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, response=None, error=None, calls=None):
        self.response = response
        self.error = error
        self.calls = calls if calls is not None else []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url):
        self.calls.append(url)
        if self.error:
            raise self.error
        return self.response


def test_private_probe_reports_ready_and_only_allowlisted_checks():
    calls = []

    def factory(**kwargs):
        assert kwargs == {"timeout": 3.0}
        return FakeClient(
            FakeResponse(200, {
                "status": "ready",
                "checks": {
                    "database": "ok",
                    "reviewer": "ok",
                    "secret": "do-not-leak",
                },
                "connection": "postgresql://user:secret@db",
            }),
            calls=calls,
        )

    result = asyncio.run(VerificationReadinessProbe(client_factory=factory).check())

    assert result == {
        "status": "ready",
        "checks": {"database": "ok", "reviewer": "ok"},
    }
    assert calls == ["http://127.0.0.1:10001/health/ready"]
    assert "secret" not in str(result)


def test_private_probe_preserves_not_ready_dependency_statuses():
    def factory(**kwargs):
        return FakeClient(FakeResponse(503, {
            "status": "not_ready",
            "checks": {"database": "ok", "dpop_redis": "unavailable"},
        }))

    result = asyncio.run(VerificationReadinessProbe(client_factory=factory).check())

    assert result == {
        "status": "not_ready",
        "checks": {"database": "ok", "dpop_redis": "unavailable"},
    }


def test_private_probe_fails_closed_without_leaking_exception_text():
    def factory(**kwargs):
        return FakeClient(error=RuntimeError("token=secret postgres://user:pw@db"))

    result = asyncio.run(VerificationReadinessProbe(client_factory=factory).check())

    assert result == {
        "status": "unavailable",
        "checks": {},
        "reason": "private_probe_unreachable",
    }
    assert "secret" not in str(result)


def test_private_probe_caches_successful_and_failed_observations():
    calls = []

    def factory(**kwargs):
        return FakeClient(
            FakeResponse(200, {"status": "ready", "checks": {"database": "ok"}}),
            calls=calls,
        )

    probe = VerificationReadinessProbe(client_factory=factory, cache_seconds=30)

    async def run():
        first = await probe.check()
        second = await probe.check()
        return first, second

    first, second = asyncio.run(run())
    assert first == second == {"status": "ready", "checks": {"database": "ok"}}
    assert len(calls) == 1
