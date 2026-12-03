import asyncio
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

    for _ in range(3):
        assert await director._run_persistent_supervision_if_enabled() is None

    runner = director._persistent_supervision_runner
    assert len(runner.calls) == 3
    assert director._persistent_supervision_failures == 3
    assert director._persistent_supervision_circuit_open is True

    assert await director._run_persistent_supervision_if_enabled() is None
    assert len(runner.calls) == 3
    assert director._loop_task is None
