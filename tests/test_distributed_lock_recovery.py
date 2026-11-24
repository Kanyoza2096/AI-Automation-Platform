import hashlib

from core.distributed_lock import DistributedLock


class FakeRedis:
    def __init__(self, token: str, ttl_seconds: int) -> None:
        self.value = token
        self.ttl_seconds = ttl_seconds

    def inspect_distributed_lock(self, key: str) -> dict:
        if self.value is None:
            return {"exists": False, "ttl_seconds": -2, "owner_fingerprint": None}
        fingerprint = hashlib.sha1(self.value.encode("utf-8")).hexdigest()[:12]
        return {
            "exists": True,
            "ttl_seconds": self.ttl_seconds,
            "owner_fingerprint": fingerprint,
        }

    def get(self, key: str):
        return self.value

    def compare_and_delete(self, key: str, expected: str) -> bool:
        if self.value != expected:
            return False
        self.value = None
        return True


def _fingerprint(token: str) -> str:
    return hashlib.sha1(token.encode("utf-8")).hexdigest()[:12]


def test_release_if_fingerprint_releases_only_matching_orphaned_lease():
    redis = FakeRedis("terminated-owner-token", ttl_seconds=900)
    lock = DistributedLock("global:publish", redis_client=redis)

    released = lock.release_if_fingerprint(
        _fingerprint("terminated-owner-token"),
        max_ttl_seconds=1200,
    )

    assert released is True
    assert redis.value is None


def test_release_if_fingerprint_does_not_delete_a_different_owner():
    redis = FakeRedis("current-live-owner-token", ttl_seconds=900)
    lock = DistributedLock("global:publish", redis_client=redis)

    released = lock.release_if_fingerprint(
        _fingerprint("terminated-owner-token"),
        max_ttl_seconds=1200,
    )

    assert released is False
    assert redis.value == "current-live-owner-token"


def test_release_if_fingerprint_does_not_delete_a_fresh_lease():
    redis = FakeRedis("terminated-owner-token", ttl_seconds=1700)
    lock = DistributedLock("global:publish", redis_client=redis)

    released = lock.release_if_fingerprint(
        _fingerprint("terminated-owner-token"),
        max_ttl_seconds=1200,
    )

    assert released is False
    assert redis.value == "terminated-owner-token"
