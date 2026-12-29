import asyncio
import time
from types import SimpleNamespace

import pytest

from services.director.core import Director
from services.director.supervision.contracts import ScopeType


class _FakePlatformReader:
    async def get_snapshot(self):
        return None


class _FakePersistentStore:
    def __init__(self, director_store):
        self.director_store = director_store


class _FakeRunner:
    def __init__(self, *, store, platform_state, **kwargs):
        self.store = store
        self.platform_state = platform_state
        self.kwargs = kwargs
        self.calls = []

    async def run_cycle(self, identity):
        self.calls.append(identity)
        return {"status": "committed", "cycle_id": "cycle-test"}


class _FailingRunner(_FakeRunner):
    async def run_cycle(self, identity):
        self.calls.append(identity)
        raise RuntimeError("synthetic supervisor store unavailable")


@pytest.mark.asyncio
async def test_director_persistent_supervision_is_off_by_default(monkeypatch):
    monkeypatch.delenv("KDO_DIRECTOR_PERSISTENT_SUPERVISION_ENABLED", raising=False)
    director = Director()

    result = await director._run_persistent_supervision_if_enabled()

    assert result is None
    assert director._persistent_supervision_runner is None
    assert director._persistent_supervision_identity is None
    assert director._persistent_supervision_initialization_failed is False
    assert director._loop_task is None


@pytest.mark.asyncio
async def test_director_persistent_supervision_fails_closed_without_canonical_supabase_store(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_PERSISTENT_SUPERVISION_ENABLED", "true")
    director = Director()
    director._platform_state_reader = _FakePlatformReader()

    result = await director._run_persistent_supervision_if_enabled()

    assert result is None
    assert director._persistent_supervision_runner is None
    assert director._persistent_supervision_initialization_failed is True
    assert director._loop_task is None


@pytest.mark.asyncio
async def test_director_loop_hook_constructs_only_platform_scoped_runner_when_explicitly_enabled(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_PERSISTENT_SUPERVISION_ENABLED", "true")
    monkeypatch.setenv("KDO_DIRECTOR_SUPERVISION_POLICY_VERSION", "supervision/test-v2")
    monkeypatch.setattr(
        "services.director.supervision.store.PersistentSupervisorStore",
        _FakePersistentStore,
    )
    monkeypatch.setattr(
        "services.director.supervision.runner.PersistentSupervisionCycleRunner",
        _FakeRunner,
    )
    director = Director()
    director.store = SimpleNamespace(
        supabase=object(),
        _execute_with_retry=lambda *_args, **_kwargs: None,
    )
    reader = _FakePlatformReader()
    director._platform_state_reader = reader

    result = await director._run_persistent_supervision_if_enabled()

    runner = director._persistent_supervision_runner
    assert result == {"status": "committed", "cycle_id": "cycle-test"}
    assert isinstance(runner, _FakeRunner)
    assert runner.platform_state._reader is reader
    assert runner.kwargs == {
        "read_timeout_seconds": 8.0,
        "cycle_window_seconds": 60,
        "max_receipts": 100,
    }
    assert len(runner.calls) == 1
    identity = runner.calls[0]
    assert identity.scope.scope_type is ScopeType.PLATFORM
    assert identity.scope.scope_id == "platform"
    assert identity.supervisor_id == "director-platform-supervisor"
    assert identity.policy_version == "supervision/test-v2"
    assert director._loop_task is None


@pytest.mark.asyncio
async def test_director_supervision_hook_is_rate_limited_to_one_attempt_per_cycle_window(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_PERSISTENT_SUPERVISION_ENABLED", "true")
    monkeypatch.setattr(
        "services.director.supervision.store.PersistentSupervisorStore",
        _FakePersistentStore,
    )
    monkeypatch.setattr(
        "services.director.supervision.runner.PersistentSupervisionCycleRunner",
        _FakeRunner,
    )
    clock = {"now": 100.0}
    monkeypatch.setattr("services.director.core.time.monotonic", lambda: clock["now"])
    director = Director()
    director.store = SimpleNamespace(
        supabase=object(),
        _execute_with_retry=lambda *_args, **_kwargs: None,
    )
    director._platform_state_reader = _FakePlatformReader()

    first = await director._run_persistent_supervision_if_enabled()
    repeated = await director._run_persistent_supervision_if_enabled()

    assert first == {"status": "committed", "cycle_id": "cycle-test"}
    assert repeated is None
    assert len(director._persistent_supervision_runner.calls) == 1

    clock["now"] += 60.0
    next_window = await director._run_persistent_supervision_if_enabled()
    assert next_window == {"status": "committed", "cycle_id": "cycle-test"}
    assert len(director._persistent_supervision_runner.calls) == 2


async def test_director_supervision_hook_opens_local_circuit_after_three_failures(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_PERSISTENT_SUPERVISION_ENABLED", "true")
    monkeypatch.setattr(
        "services.director.supervision.store.PersistentSupervisorStore",
        _FakePersistentStore,
    )
    monkeypatch.setattr(
        "services.director.supervision.runner.PersistentSupervisionCycleRunner",
        _FailingRunner,
    )
    director = Director()
    director.store = SimpleNamespace(
        supabase=object(),
        _execute_with_retry=lambda *_args, **_kwargs: None,
    )
    director._platform_state_reader = _FakePlatformReader()

    clock = {"now": 100.0}
    monkeypatch.setattr("services.director.core.time.monotonic", lambda: clock["now"])
    for _ in range(3):
        assert await director._run_persistent_supervision_if_enabled() is None
        clock["now"] += 60.0

    runner = director._persistent_supervision_runner
    assert len(runner.calls) == 3
    assert director._persistent_supervision_failures == 3
    assert director._persistent_supervision_circuit_open is True

    assert await director._run_persistent_supervision_if_enabled() is None
    assert len(runner.calls) == 3
    assert director._loop_task is None


@pytest.mark.asyncio
async def test_director_main_loop_calls_supervision_hook_in_existing_iteration(monkeypatch):
    from services.director.utils import now

    director = Director()
    director.running = True
    director.last_plan = now()
    director._last_detector_run = now()
    calls = []
    # Dispatch is fenced on a live leadership lease; grant one so the hook
    # ordering assertions below still exercise the dispatch call site.
    director._leader_holder_id = "test-holder"
    director._leader_last_acquired_monotonic = time.monotonic()

    async def observe():
        calls.append("observe")

    async def supervise():
        calls.append("supervise")
        director.running = False

    async def execute_due():
        calls.append("execute_due")

    async def check_briefings():
        calls.append("briefings")

    async def stop_after_iteration(_interval):
        director.running = False

    monkeypatch.setattr(director, "_observe_async", observe)
    monkeypatch.setattr(director, "_run_persistent_supervision_if_enabled", supervise)
    monkeypatch.setattr(director, "_execute_due_async", execute_due)
    monkeypatch.setattr(director, "_check_briefings", check_briefings)
    monkeypatch.setattr("services.director.core.asyncio.sleep", stop_after_iteration)

    await director._main_loop()

    assert calls[:3] == ["observe", "supervise", "execute_due"]
    assert calls.count("supervise") == 1
    assert director._loop_task is None
    assert director._event_task is None


@pytest.mark.asyncio
async def test_director_main_loop_skips_dispatch_without_leadership_lease(monkeypatch):
    """A Director without a live lease must not dispatch, but must still supervise."""
    from services.director.utils import now

    director = Director()
    director.running = True
    director.last_plan = now()
    director._last_detector_run = now()
    calls = []

    async def observe():
        calls.append("observe")

    async def supervise():
        calls.append("supervise")
        director.running = False

    async def execute_due():
        calls.append("execute_due")

    async def stop_after_iteration(_interval):
        director.running = False

    monkeypatch.setattr(director, "_observe_async", observe)
    monkeypatch.setattr(director, "_run_persistent_supervision_if_enabled", supervise)
    monkeypatch.setattr(director, "_execute_due_async", execute_due)
    monkeypatch.setattr("services.director.core.asyncio.sleep", stop_after_iteration)

    await director._main_loop()

    assert "execute_due" not in calls
    assert "supervise" in calls
