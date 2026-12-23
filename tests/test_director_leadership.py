"""Director single-active-owner lease: competing instances, renewal, shutdown."""
from __future__ import annotations

import asyncio
import hashlib
import time

import pytest

from services.director.leadership import DirectorLeadership

LEASE_KEY = "lock:director:loops"


class FakeRedis:
    """Minimal Redis stand-in supporting the distributed-lock primitives."""

    def __init__(self, *, available: bool = True) -> None:
        self.is_available = available
        self._store: dict[str, tuple[str, float | None]] = {}
        self.fail_renew = False
        self.set_calls = 0
        self.expire_calls = 0
        self.delete_calls = 0

    def _now(self) -> float:
        return time.monotonic()

    def _live(self, key: str) -> str | None:
        item = self._store.get(key)
        if item is None:
            return None
        value, expiry = item
        if expiry is not None and self._now() >= expiry:
            del self._store[key]
            return None
        return value

    def set_distributed(self, key, value, ex=None, nx=False):
        if not self.is_available:
            raise RuntimeError("redis unavailable")
        existing = self._live(key)
        if nx and existing is not None:
            return False
        expiry = (self._now() + ex) if ex else None
        self._store[key] = (str(value), expiry)
        self.set_calls += 1
        return True

    def inspect_distributed_lock(self, key):
        value = self._live(key)
        if value is None:
            return {"exists": False, "ttl_seconds": -2, "owner_fingerprint": None}
        _, expiry = self._store[key]
        ttl = int(expiry - self._now()) if expiry is not None else -1
        return {
            "exists": True,
            "ttl_seconds": ttl,
            "owner_fingerprint": hashlib.sha1(value.encode()).hexdigest()[:12],
        }

    def compare_and_expire(self, key, expected, seconds):
        if self.fail_renew:
            return False
        value = self._live(key)
        if value != expected:
            return False
        self._store[key] = (value, self._now() + seconds)
        self.expire_calls += 1
        return True

    def compare_and_delete(self, key, expected):
        value = self._live(key)
        if value != expected:
            return False
        del self._store[key]
        self.delete_calls += 1
        return True

    def get(self, key):
        return self._live(key)

    def delete(self, key):
        self._store.pop(key, None)

    def has_key(self, key) -> bool:
        return self._live(key) is not None


def _leadership(redis, **kwargs) -> DirectorLeadership:
    kwargs.setdefault("acquire_retry_seconds", 0.0)
    kwargs.setdefault("renew_interval_seconds", 0.01)
    return DirectorLeadership(redis, **kwargs)


def test_disabled_without_backend_runs_as_single_owner():
    leadership = DirectorLeadership(None)
    assert leadership.enabled is False
    assert leadership.ensure_leadership() is True
    assert leadership.is_leader is True
    assert leadership.describe()["mode"] == "disabled"


def test_competing_instances_only_one_becomes_leader():
    redis = FakeRedis()
    first = _leadership(redis)
    second = _leadership(redis)

    assert first.ensure_leadership() is True
    assert second.ensure_leadership() is False
    assert first.is_leader is True
    assert second.is_leader is False
    # A live lease cannot be stolen by retrying.
    assert second.ensure_leadership() is False


def test_leadership_handoff_after_clean_release():
    redis = FakeRedis()
    first = _leadership(redis)
    second = _leadership(redis)

    assert first.ensure_leadership() is True
    first.release()
    assert redis.has_key(LEASE_KEY) is False
    assert second.ensure_leadership() is True
    assert second.is_leader is True


def test_unavailable_backend_fails_closed():
    redis = FakeRedis(available=False)
    leadership = _leadership(redis)
    assert leadership.ensure_leadership() is False
    assert leadership.is_leader is False


@pytest.mark.asyncio
async def test_renewal_keeps_leadership_alive():
    redis = FakeRedis()
    leadership = _leadership(redis, lease_seconds=1, renew_interval_seconds=0.01)
    try:
        assert leadership.ensure_leadership() is True
        await asyncio.sleep(0.05)
        assert leadership.ensure_leadership() is True
        assert leadership.is_leader is True
        assert redis.expire_calls >= 1
    finally:
        leadership.release()


@pytest.mark.asyncio
async def test_renewal_failure_steps_down_fail_closed():
    redis = FakeRedis()
    leadership = _leadership(redis, lease_seconds=1, renew_interval_seconds=0.01)
    assert leadership.ensure_leadership() is True

    redis.fail_renew = True
    # Let the heartbeat attempt a renewal, which fails.
    await asyncio.sleep(0.1)

    assert leadership.ensure_leadership() is False
    assert leadership.is_leader is False
    # Fail-closed step-down releases the lease instead of acting as a zombie.
    assert redis.has_key(LEASE_KEY) is False


def test_release_on_shutdown_is_clean_and_idempotent():
    redis = FakeRedis()
    leadership = _leadership(redis)
    assert leadership.ensure_leadership() is True

    leadership.release()
    leadership.release()  # idempotent

    assert leadership.is_leader is False
    assert redis.has_key(LEASE_KEY) is False
    described = leadership.describe()
    assert described["enabled"] is True
    assert described["is_leader"] is False
