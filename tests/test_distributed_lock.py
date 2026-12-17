from core.distributed_lock import DistributedLock, LockMode
from core.redis_client import RedisConfig, UpstashRedisClient


def test_memory_fallback_set_nx_and_expiry_are_atomic():
    client = UpstashRedisClient(RedisConfig(enabled=False))
    assert client.set("k", "a", ex=60, nx=True)
    assert not client.set("k", "b", ex=60, nx=True)
    assert client.get("k") == "a"


def test_distributed_lock_uses_nx_and_token_fencing_with_fallback_disabled():
    client = UpstashRedisClient(RedisConfig(enabled=False))
    lock = DistributedLock("x", client, allow_local_fallback=False)
    assert not lock.acquire(require_distributed=True)
    assert lock.mode == LockMode.UNAVAILABLE


def test_distributed_lock_local_mode_is_explicit():
    lock = DistributedLock("x", None, allow_local_fallback=True)
    assert lock.acquire()
    assert lock.mode == LockMode.DEGRADED_LOCAL
    lock.release()


def test_compare_and_delete_never_deletes_new_owner_in_memory():
    client = UpstashRedisClient(RedisConfig(enabled=False))
    client.set("lock:x", "owner-b", ex=60)
    assert not client.compare_and_delete("lock:x", "owner-a")
    assert client.get("lock:x") == "owner-b"
    assert client.compare_and_delete("lock:x", "owner-b")
    assert client.get("lock:x") is None

def test_distributed_set_refuses_in_memory_fallback_when_redis_disabled():
    import pytest
    from core.redis_client import RedisConnectionError

    client = UpstashRedisClient(RedisConfig(enabled=False))
    with pytest.raises(RedisConnectionError, match="Redis unavailable"):
        client.set_distributed("lock:x", "owner", ex=60, nx=True)
    assert client.get("lock:x") is None


def test_distributed_lock_fails_closed_when_real_redis_write_fails():
    class FailingRedis:
        is_available = True

        def set_distributed(self, *args, **kwargs):
            raise RuntimeError("simulated Redis write failure")

        def set(self, *args, **kwargs):
            # A normal client fallback must not be used for distributed locks.
            return True

    lock = DistributedLock("x", FailingRedis(), allow_local_fallback=True)
    assert not lock.acquire(require_distributed=True)
    assert lock.mode == LockMode.UNAVAILABLE



def test_distributed_lock_reports_contention_separately_from_unavailable():
    class ContendedRedis:
        is_available = True

        def set_distributed(self, *args, **kwargs):
            return False

        def inspect_distributed_lock(self, key):
            assert key == "lock:brand:test:publish"
            return {"exists": True, "ttl_seconds": 123, "owner_fingerprint": "abc123"}

    lock = DistributedLock(
        "brand:test:publish",
        ContendedRedis(),
        allow_local_fallback=False,
    )
    assert not lock.acquire(require_distributed=True)
    assert lock.mode == LockMode.CONTENDED


def test_distributed_lock_keeps_unavailable_for_redis_write_errors():
    class FailingRedis:
        is_available = True

        def set_distributed(self, *args, **kwargs):
            raise RuntimeError("simulated transport failure")

    lock = DistributedLock("brand:test:publish", FailingRedis(), allow_local_fallback=False)
    assert not lock.acquire(require_distributed=True)
    assert lock.mode == LockMode.UNAVAILABLE


def test_lock_inspection_is_strict_and_does_not_use_memory_fallback():
    import pytest
    from core.redis_client import RedisConnectionError

    client = UpstashRedisClient(RedisConfig(enabled=False))
    with pytest.raises(RedisConnectionError, match="Redis unavailable"):
        client.inspect_distributed_lock("lock:x")


def test_lock_inspection_reads_upstash_existence_and_ttl_without_owner_token(monkeypatch):
    client = UpstashRedisClient(RedisConfig(enabled=False))
    client.config.enabled = True
    client.mode = "upstash"
    client._available = True
    client._request_budget = 100
    calls = []

    def fake_cmd(*args):
        calls.append(args)
        return {"result": [1, 87, "0123456789abcdef0123456789abcdef01234567"]}

    monkeypatch.setattr(client, "_cmd", fake_cmd)
    result = client.inspect_distributed_lock("lock:brand:test:publish")

    assert result == {
        "exists": True,
        "ttl_seconds": 87,
        "owner_fingerprint": "0123456789ab",
    }
    assert len(calls) == 1
    assert calls[0][0] == "EVAL"
    assert "GET" in calls[0][1]
    assert "TTL" in calls[0][1]
    assert "sha1hex" in calls[0][1]
    assert calls[0][2:] == ("1", "lock:brand:test:publish")
    assert client._requests_used == 1


def test_lock_inspection_reports_missing_key_with_redis_ttl_sentinel(monkeypatch):
    client = UpstashRedisClient(RedisConfig(enabled=False))
    client.config.enabled = True
    client.mode = "upstash"
    client._available = True
    client._request_budget = 100
    monkeypatch.setattr(client, "_cmd", lambda *args: {"result": [0, -2]})

    assert client.inspect_distributed_lock("lock:missing") == {
        "exists": False,
        "ttl_seconds": -2,
        "owner_fingerprint": None,
    }



def test_distributed_lock_auto_renews_owned_lease_and_stops_on_release():
    import time

    class HeartbeatRedis:
        is_available = True

        def __init__(self):
            self.value = None
            self.renewals = 0

        def set_distributed(self, _key, value, *, ex, nx):
            if nx and self.value is not None:
                return False
            self.value = value
            return True

        def compare_and_expire(self, _key, expected, _seconds):
            if self.value != expected:
                return False
            self.renewals += 1
            return True

        def compare_and_delete(self, _key, expected):
            if self.value != expected:
                return False
            self.value = None
            return True

    redis = HeartbeatRedis()
    lock = DistributedLock(
        "brand:workspace-a:brand-a",
        redis,
        timeout_seconds=3,
        allow_local_fallback=False,
        auto_renew=True,
        renew_interval_seconds=0.01,
    )

    assert lock.acquire(require_distributed=True)
    time.sleep(0.06)
    assert redis.renewals >= 2
    assert lock.is_lease_valid

    lock.release()
    assert redis.value is None
    assert lock.is_lease_valid is False


def test_distributed_lock_fails_closed_when_heartbeat_loses_ownership():
    import time

    class ReplacedLeaseRedis:
        is_available = True

        def __init__(self):
            self.value = None

        def set_distributed(self, _key, value, *, ex, nx):
            if nx and self.value is not None:
                return False
            self.value = value
            return True

        def compare_and_expire(self, _key, expected, _seconds):
            return self.value == expected

        def compare_and_delete(self, _key, expected):
            if self.value != expected:
                return False
            self.value = None
            return True

    redis = ReplacedLeaseRedis()
    lock = DistributedLock(
        "brand:workspace-a:brand-a",
        redis,
        timeout_seconds=3,
        allow_local_fallback=False,
        auto_renew=True,
        renew_interval_seconds=0.01,
    )

    assert lock.acquire(require_distributed=True)
    redis.value = "new-owner-token"
    time.sleep(0.04)

    assert lock.is_lease_valid is False
    lock.release()
    assert redis.value == "new-owner-token"


def test_incr_with_expiry_refuses_memory_fallback_when_redis_disabled():
    import pytest
    from core.redis_client import RedisConnectionError

    client = UpstashRedisClient(RedisConfig(enabled=False))
    with pytest.raises(RedisConnectionError, match="Redis unavailable"):
        client.incr_with_expiry("ratelimit:inspection:read:u:ws", 60)


def test_incr_with_expiry_uses_atomic_eval(monkeypatch):
    client = UpstashRedisClient(RedisConfig(enabled=False))
    client.config.enabled = True
    client.mode = "upstash"
    client._available = True
    client._request_budget = 100
    calls = []

    def fake_cmd(*args):
        calls.append(args)
        return {"result": 2}

    monkeypatch.setattr(client, "_cmd", fake_cmd)
    assert client.incr_with_expiry("ratelimit:inspection:read:u:ws", 60) == 2
    assert calls[0][0] == "EVAL"
    assert calls[0][2] == "1"
    assert calls[0][3] == "ratelimit:inspection:read:u:ws"
    assert calls[0][4] == "60"


def test_incr_with_expiry_fails_closed_on_transport_error(monkeypatch):
    import pytest
    from core.redis_client import RedisConnectionError

    client = UpstashRedisClient(RedisConfig(enabled=False))
    client.config.enabled = True
    client.mode = "upstash"
    client._available = True
    client._request_budget = 100

    def fake_cmd(*args):
        raise RuntimeError("simulated transport failure")

    monkeypatch.setattr(client, "_cmd", fake_cmd)
    with pytest.raises(RedisConnectionError, match="Atomic INCR failed"):
        client.incr_with_expiry("ratelimit:inspection:read:u:ws", 60)
