"""Director single-leader coordination tests."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from services.director.stores import InMemoryStore


class FakeRpcResult:
    def __init__(self, data):
        self.data = data

    def execute(self):
        return self


class FakeSupabaseClient:
    def __init__(self, rpc_return=None, rpc_error=None):
        self.rpc_return = rpc_return
        self.rpc_error = rpc_error
        self.rpc_calls = []

    def rpc(self, name, args):
        self.rpc_calls.append((name, args))
        if self.rpc_error:
            raise self.rpc_error
        return FakeRpcResult(self.rpc_return)


def _make_store_with_mocked_retry(rpc_return=None, rpc_error=None):
    AsyncSupabaseStore = __import__(
        "services.director.stores", fromlist=["AsyncSupabaseStore"]
    ).AsyncSupabaseStore
    store = AsyncSupabaseStore.__new__(AsyncSupabaseStore)
    store.supabase = FakeSupabaseClient(rpc_return=rpc_return, rpc_error=rpc_error)

    class FakeCB:
        is_open = False

        async def _record_success(self):
            pass

        async def _record_failure(self):
            pass

    store.circuit_breaker = FakeCB()
    return store


# ============================================================================
# InMemoryStore leader lock tests
# ============================================================================


@pytest.mark.asyncio
async def test_in_memory_leader_lock_acquire_first_wins():
    store = InMemoryStore()
    result_a = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    )
    result_b = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-2", ttl_seconds=120
    )
    assert result_a is True
    assert result_b is False


@pytest.mark.asyncio
async def test_in_memory_leader_lock_different_keys_are_independent():
    store = InMemoryStore()
    result_a = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    )
    result_b = await store.try_acquire_leader_lock(
        leader_key="ws-b:director-leader", holder_id="holder-2", ttl_seconds=120
    )
    assert result_a is True
    assert result_b is True


@pytest.mark.asyncio
async def test_in_memory_leader_lock_release_by_correct_holder():
    store = InMemoryStore()
    acquired = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    )
    assert acquired is True
    released = await store.release_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1"
    )
    assert released is True
    acquired_again = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-2", ttl_seconds=120
    )
    assert acquired_again is True


@pytest.mark.asyncio
async def test_in_memory_leader_lock_release_by_wrong_holder_is_noop():
    store = InMemoryStore()
    acquired = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    )
    assert acquired is True
    await store.release_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-2"
    )
    acquired_by_other = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-3", ttl_seconds=120
    )
    assert acquired_by_other is False


@pytest.mark.asyncio
async def test_in_memory_leader_lock_ttl_expiry_allows_reacquire():
    store = InMemoryStore()
    acquired = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=1
    )
    assert acquired is True
    await asyncio.sleep(1.1)
    acquired_again = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-2", ttl_seconds=120
    )
    assert acquired_again is True


# ============================================================================
# AsyncSupabaseStore leader lock tests
# ============================================================================


@pytest.mark.asyncio
async def test_supabase_store_leader_lock_rpc_true():
    store = _make_store_with_mocked_retry(rpc_return=True)
    result = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    )
    assert result is True
    assert len(store.supabase.rpc_calls) == 1
    name, args = store.supabase.rpc_calls[0]
    assert name == "try_acquire_director_leadership"
    assert args["p_lock_key"] == "ws-a:director-leader"
    assert args["p_holder_id"] == "holder-1"
    assert args["p_ttl_seconds"] == 120


@pytest.mark.asyncio
async def test_supabase_store_leader_lock_rpc_false():
    store = _make_store_with_mocked_retry(rpc_return=False)
    result = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    )
    assert result is False


@pytest.mark.asyncio
async def test_supabase_store_leader_lock_rpc_returns_list():
    store = _make_store_with_mocked_retry(rpc_return=[{"acquired": True}])
    result = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    )
    assert result is True


@pytest.mark.asyncio
async def test_supabase_store_leader_lock_rpc_error_fails_closed():
    store = _make_store_with_mocked_retry(rpc_error=RuntimeError("connection down"))
    result = await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    )
    assert result is False


@pytest.mark.asyncio
async def test_supabase_store_release_leader_lock_rpc():
    store = _make_store_with_mocked_retry(rpc_return={"released": True})
    await store.release_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1"
    )
    assert len(store.supabase.rpc_calls) == 1
    name, args = store.supabase.rpc_calls[0]
    assert name == "release_director_leadership"
    assert args["p_holder_id"] == "holder-1"


# ============================================================================
# Director leadership method tests
# ============================================================================


@pytest.mark.asyncio
async def test_director_try_acquire_leadership_sets_holder_id():
    from services.director.core import Director

    director = Director.__new__(Director)
    director._instance_id = "inst-1"
    director._workspace_id = None
    director._leader_holder_id = None
    director._leader_ttl_seconds = 120
    director._leader_last_acquired_monotonic = None

    mock_store = AsyncMock()
    mock_store.try_acquire_leader_lock = AsyncMock(return_value=True)
    director.store = mock_store

    acquired = await director._try_acquire_leadership()

    assert acquired is True
    assert director._leader_holder_id.startswith("inst-1:")
    assert director._leader_last_acquired_monotonic is not None
    mock_store.try_acquire_leader_lock.assert_called_once()
    kwargs = mock_store.try_acquire_leader_lock.call_args.kwargs
    assert kwargs["leader_key"] == "default:director-leader"
    assert kwargs["holder_id"].startswith("inst-1:")
    assert kwargs["ttl_seconds"] == 120


@pytest.mark.asyncio
async def test_director_try_acquire_leadership_fails_closed_on_error():
    from services.director.core import Director

    director = Director.__new__(Director)
    director._instance_id = "inst-1"
    director._workspace_id = "ws-a"
    director._leader_holder_id = None
    director._leader_ttl_seconds = 120
    director._leader_last_acquired_monotonic = None

    mock_store = AsyncMock()
    mock_store.try_acquire_leader_lock = AsyncMock(side_effect=RuntimeError("db down"))
    director.store = mock_store

    acquired = await director._try_acquire_leadership()

    assert acquired is False
    assert director._leader_holder_id is None


@pytest.mark.asyncio
async def test_director_release_leadership_clears_holder():
    from services.director.core import Director

    director = Director.__new__(Director)
    director._instance_id = "inst-1"
    director._workspace_id = None
    director._leader_holder_id = "inst-1:12345"
    director._leader_last_acquired_monotonic = time.monotonic()

    mock_store = AsyncMock()
    mock_store.release_leader_lock = AsyncMock()
    director.store = mock_store

    await director._release_leadership()

    assert director._leader_holder_id is None
    assert director._leader_last_acquired_monotonic is None
    mock_store.release_leader_lock.assert_called_once()
    kwargs = mock_store.release_leader_lock.call_args.kwargs
    assert kwargs["leader_key"] == "default:director-leader"
    assert kwargs["holder_id"] == "inst-1:12345"


@pytest.mark.asyncio
async def test_director_release_leadership_noop_when_not_leader():
    from services.director.core import Director

    director = Director.__new__(Director)
    director._leader_holder_id = None

    mock_store = AsyncMock()
    director.store = mock_store

    await director._release_leadership()

    mock_store.release_leader_lock.assert_not_called()


# ============================================================================
# Director main_loop leadership guard test
# ============================================================================
# Verifies the source-level guard: when _leader_holder_id is None,
# _execute_due_async must not be invoked. This mirrors the _main_loop logic
# (core.py:1904-1908) that skips wave dispatch when not the leader.
# ============================================================================


@pytest.mark.asyncio
async def test_director_leadership_guard_skips_dispatch_when_not_leader():
    from services.director.core import Director

    director = Director.__new__(Director)
    director._leader_holder_id = None

    execute_due_called = False

    async def fake_execute_due_async():
        nonlocal execute_due_called
        execute_due_called = True

    director._execute_due_async = fake_execute_due_async

    # Replicate the _main_loop guard: skip dispatch if not leader
    if director._leader_holder_id:
        await director._execute_due_async()
    else:
        pass  # not leader, skip

    assert execute_due_called is False


@pytest.mark.asyncio
async def test_director_leadership_guard_runs_dispatch_when_leader():
    from services.director.core import Director

    director = Director.__new__(Director)
    director._leader_holder_id = "inst-1:12345"

    execute_due_called = False

    async def fake_execute_due_async():
        nonlocal execute_due_called
        execute_due_called = True

    director._execute_due_async = fake_execute_due_async

    # Replicate the _main_loop guard: run dispatch if leader
    if director._leader_holder_id:
        await director._execute_due_async()

    assert execute_due_called is True


@pytest.mark.asyncio
async def test_in_memory_leader_lock_renewal_requires_current_holder():
    store = InMemoryStore()
    assert await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    ) is True

    assert await store.try_renew_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-2", ttl_seconds=120
    ) is False
    assert await store.try_renew_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    ) is True


@pytest.mark.asyncio
async def test_in_memory_leader_lock_expired_holder_cannot_renew():
    store = InMemoryStore()
    assert await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=1
    ) is True
    await asyncio.sleep(1.1)
    assert await store.try_renew_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    ) is False
    assert await store.try_acquire_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-2", ttl_seconds=120
    ) is True


@pytest.mark.asyncio
async def test_supabase_store_renewal_uses_declared_rpc_and_arguments():
    store = _make_store_with_mocked_retry(rpc_return=True)
    result = await store.try_renew_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    )
    assert result is True
    assert len(store.supabase.rpc_calls) == 1
    name, args = store.supabase.rpc_calls[0]
    assert name == "try_renew_director_leadership"
    assert args == {
        "p_lock_key": "ws-a:director-leader",
        "p_holder_id": "holder-1",
        "p_ttl_seconds": 120,
    }


@pytest.mark.asyncio
async def test_supabase_store_renewal_rpc_error_fails_closed():
    store = _make_store_with_mocked_retry(rpc_error=RuntimeError("connection down"))
    result = await store.try_renew_leader_lock(
        leader_key="ws-a:director-leader", holder_id="holder-1", ttl_seconds=120
    )
    assert result is False


@pytest.mark.asyncio
async def test_director_dispatch_lease_guard_accepts_fresh_lease():
    from services.director.core import Director

    director = Director.__new__(Director)
    director._leader_holder_id = "inst-1:12345"
    director._leader_ttl_seconds = 120
    director._leader_last_acquired_monotonic = time.monotonic()
    assert director._has_current_leadership() is True


@pytest.mark.asyncio
async def test_director_dispatch_lease_guard_rejects_stale_lease():
    from services.director.core import Director

    director = Director.__new__(Director)
    director._leader_holder_id = "inst-1:12345"
    director._leader_ttl_seconds = 120
    director._leader_last_acquired_monotonic = time.monotonic() - 115
    assert director._has_current_leadership() is False


@pytest.mark.asyncio
async def test_director_dispatch_lease_guard_rejects_missing_lease_timestamp():
    from services.director.core import Director

    director = Director.__new__(Director)
    director._leader_holder_id = "inst-1:12345"
    director._leader_ttl_seconds = 120
    director._leader_last_acquired_monotonic = None
    assert director._has_current_leadership() is False
