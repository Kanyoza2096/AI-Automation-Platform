"""Director loops honour the leadership lease and release it on shutdown."""
from __future__ import annotations

import asyncio

import pytest

from services.director.core import Director
from services.director.leadership import DirectorLeadership
from services.director.utils import now


class StubLeadership:
    name = "stub:director:loops"

    def __init__(self, allow: bool = True) -> None:
        self.allow = allow
        self.is_leader = allow
        self.released = 0

    def ensure_leadership(self) -> bool:
        return self.allow

    def release(self) -> None:
        self.released += 1
        self.is_leader = False

    def describe(self) -> dict:
        return {
            "enabled": True,
            "is_leader": self.is_leader,
            "mode": "stub",
            "lease_seconds": 90,
            "lease_valid": self.is_leader,
        }


def _quiet_main_loop(monkeypatch, director, observe):
    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(director, "_observe_async", observe)
    monkeypatch.setattr(director, "_refresh_cognition_mode", noop)
    monkeypatch.setattr(director, "_run_persistent_supervision_if_enabled", noop)
    monkeypatch.setattr(director, "_run_workspace_supervision_if_enabled", noop)
    monkeypatch.setattr(director, "_run_workspace_cognition_if_enabled", noop)
    monkeypatch.setattr(director, "_execute_due_async", noop)
    monkeypatch.setattr(director, "_check_briefings", noop)

    async def stop_after_iteration(_interval):
        director.running = False

    monkeypatch.setattr("services.director.core.asyncio.sleep", stop_after_iteration)


def test_director_without_backend_has_no_leadership():
    assert Director()._leadership is None


def test_director_with_backend_builds_leadership():
    class _Redis:
        is_available = True

    director = Director(redis_client=_Redis())
    assert isinstance(director._leadership, DirectorLeadership)
    assert director._leadership.enabled is True


@pytest.mark.asyncio
async def test_main_loop_skips_work_when_not_leader(monkeypatch):
    director = Director()
    director.running = True
    director.last_plan = now()
    director._last_detector_run = now()
    director._leadership = StubLeadership(allow=False)

    observed: list[str] = []

    async def observe():
        observed.append("observe")

    _quiet_main_loop(monkeypatch, director, observe)

    await director._main_loop()

    assert observed == []


@pytest.mark.asyncio
async def test_main_loop_processes_when_leader(monkeypatch):
    director = Director()
    director.running = True
    director.last_plan = now()
    director._last_detector_run = now()
    director._leadership = StubLeadership(allow=True)

    observed: list[str] = []

    async def observe():
        observed.append("observe")
        director.running = False

    _quiet_main_loop(monkeypatch, director, observe)

    await director._main_loop()

    assert observed == ["observe"]


@pytest.mark.asyncio
async def test_event_drain_loop_skips_when_not_leader(monkeypatch):
    director = Director()
    director.running = True
    director._leadership = StubLeadership(allow=False)
    drained: list[int] = []
    monkeypatch.setattr(director, "_drain_events", lambda: drained.append(1))

    async def stop_after_iteration(_interval):
        director.running = False

    monkeypatch.setattr("services.director.core.asyncio.sleep", stop_after_iteration)

    await director._event_drain_loop()

    assert drained == []


@pytest.mark.asyncio
async def test_stop_releases_leadership_after_loops_stop():
    director = Director()
    stub = StubLeadership(allow=True)
    director._leadership = stub
    director.running = True
    director._loop_task = asyncio.create_task(asyncio.sleep(100))
    director._event_task = asyncio.create_task(asyncio.sleep(100))

    await director.stop()

    assert stub.released == 1
    assert director.running is False


@pytest.mark.asyncio
async def test_health_reports_leadership_state():
    director = Director()
    disabled = await director.check_health_async()
    assert disabled["leadership"]["enabled"] is False

    director._leadership = StubLeadership(allow=True)
    enabled = await director.check_health_async()
    assert enabled["leadership"]["enabled"] is True
    assert enabled["leadership"]["is_leader"] is True
