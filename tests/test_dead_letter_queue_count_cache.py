"""The global publish-failure DLQ count is a cached observability read.

``DeadLetterQueue.get_count()`` ran an exact-count PostgREST query on
``public.dead_letter_queue`` filtered by ``kind='publish_failure'``. Every brand
scheduler ran it on every status/health read, which is the ~1.76M-call statement
in pg_stat_statements. These tests pin the TTL cache and prove that queue
operations are untouched.
"""

import threading

import pytest

from scheduler.brand_scheduler import (
    BrandSchedulerManager,
    DeadLetterQueue,
    DeadLetterQueueCountCache,
)


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeCountResult:
    def __init__(self, count):
        self.count = count
        self.data = [{"id": 1}]


class FakeCountQuery:
    def __init__(self, db):
        self._db = db
        self._count_mode = None

    def select(self, *args, **kwargs):
        self._count_mode = kwargs.get("count")
        return self

    def eq(self, *args, **kwargs):
        return self

    def execute(self):
        self._db.queries.append(self._count_mode)
        if self._db.error is not None:
            raise self._db.error
        return FakeCountResult(self._db.count)


class FakeSupabase:
    def __init__(self, count=7):
        self.count = count
        self.error = None
        self.queries = []

    def table(self, name):
        assert name == "dead_letter_queue"
        return FakeCountQuery(self)


def _cache(clock, ttl=30.0, error_ttl=5.0):
    return DeadLetterQueueCountCache(
        ttl_seconds=ttl, error_ttl_seconds=error_ttl, clock=clock,
    )


def _dlq(db, cache, tmp_path):
    return DeadLetterQueue(
        supabase_client=db,
        file_path=str(tmp_path / "dlq.json"),
        count_cache=cache,
    )


def test_repeated_reads_reuse_the_count_within_the_ttl(tmp_path):
    clock = FakeClock()
    cache = _cache(clock)
    db = FakeSupabase(count=12)
    queue = _dlq(db, cache, tmp_path)

    assert [queue.get_count() for _ in range(5)] == [12, 12, 12, 12, 12]
    assert len(db.queries) == 1
    assert cache.hits == 4
    assert all(mode == "exact" for mode in db.queries)


def test_count_refreshes_after_the_ttl_expires(tmp_path):
    clock = FakeClock()
    cache = _cache(clock)
    db = FakeSupabase(count=12)
    queue = _dlq(db, cache, tmp_path)

    assert queue.get_count() == 12
    assert len(db.queries) == 1

    db.count = 15
    clock.advance(29.0)
    assert queue.get_count() == 12
    assert len(db.queries) == 1

    clock.advance(2.0)
    assert queue.get_count() == 15
    assert len(db.queries) == 2


def test_every_scheduler_shares_one_count_per_ttl(tmp_path):
    clock = FakeClock()
    cache = _cache(clock)
    db = FakeSupabase(count=4)
    queues = [_dlq(db, cache, tmp_path) for _ in range(3)]

    # The count is global (no tenant filter), so three schedulers must not
    # issue three identical exact-count queries inside one window.
    for _ in range(2):
        for queue in queues:
            assert queue.get_count() == 4
    assert len(db.queries) == 1


def test_manager_totals_semantics_are_unchanged(tmp_path):
    """Pre-existing behaviour, reported separately and NOT changed here.

    ``total_dead_letter`` sums the same global count once per scheduler, so it
    stays N x count. The cache removes the duplicate queries, not the total.
    """
    clock = FakeClock()
    cache = _cache(clock)
    db = FakeSupabase(count=4)

    class FakeScheduler:
        def __init__(self, queue):
            self._dead_letter_queue = queue
            self._posts_published = 0
            self._posts_failed = 0

    manager = BrandSchedulerManager.__new__(BrandSchedulerManager)
    manager._schedulers = {
        f"brand-{index}": FakeScheduler(_dlq(db, cache, tmp_path)) for index in range(3)
    }
    manager._sync_count = 1

    stats = manager.get_stats()
    assert stats["total_dead_letter"] == 12  # 3 x 4, unchanged
    assert manager.health_check()["stats"]["total_dead_letter"] == 12
    assert len(db.queries) == 1  # one query served both reads


def test_read_error_serves_the_last_known_count_briefly(tmp_path):
    clock = FakeClock()
    cache = _cache(clock)
    db = FakeSupabase(count=9)
    queue = _dlq(db, cache, tmp_path)

    assert queue.get_count() == 9
    db.error = RuntimeError("statement timeout")
    clock.advance(31.0)

    # The last durable number is better health data than a per-brand fallback.
    assert queue.get_count() == 9
    assert len(db.queries) == 2

    # A failing read re-arms the short error window instead of hammering.
    assert queue.get_count() == 9
    assert len(db.queries) == 2
    assert cache.errors == 1

    # Recovery is observed within the (shorter) error window.
    db.error = None
    db.count = 3
    clock.advance(6.0)
    assert queue.get_count() == 3
    assert len(db.queries) == 3


def test_read_error_without_a_previous_value_uses_the_local_fallback(tmp_path):
    clock = FakeClock()
    cache = _cache(clock)
    db = FakeSupabase(count=9)
    db.error = RuntimeError("statement timeout")
    queue = _dlq(db, cache, tmp_path)
    queue._memory_queue.append({"id": "local-1"})

    # Unchanged behaviour on a cold cache: local memory/file count.
    assert queue.get_count() == 1
    assert queue.get_count() == 1
    assert cache.last_known() is None


def test_local_only_queue_is_never_cached(tmp_path):
    cache = _cache(FakeClock())
    queue = DeadLetterQueue(
        supabase_client=None,
        file_path=str(tmp_path / "dlq.json"),
        count_cache=cache,
    )

    assert queue.get_count() == 0
    queue._memory_queue.append({"id": "local-1"})
    assert queue.get_count() == 1
    assert cache.last_known() is None


def test_cache_updates_are_thread_safe(tmp_path):
    clock = FakeClock()
    cache = _cache(clock)
    errors = []

    def worker(value):
        try:
            for _ in range(200):
                cache.record_success(value)
                cache.get()
                cache.last_known()
        except Exception as exc:  # pragma: no cover - only on a lock regression
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(value,)) for value in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert errors == []
    assert cache.last_known() in set(range(8))


def test_queue_operations_do_not_consult_the_count_cache(tmp_path):
    clock = FakeClock()
    cache = _cache(clock)
    db = FakeSupabase(count=0)
    queue = _dlq(db, cache, tmp_path)

    # Claim/retry/ack paths are never cached: only the observability count is.
    db.count = 5
    assert queue.get_count() == 5
    assert cache.last_known() == 5

    queue.push("brand-a", "publish failed", {"workspace_id": "ws-a"})
    queue.push("brand-b", "publish failed", {"workspace_id": "ws-b"})
    assert len(db.queries) == 1  # no extra count query from the writes

    # Queue mutations leave the cached observability number alone; the TTL
    # bounds how stale a status read can be.
    assert cache.get() == 5

    entries = list(queue._memory_queue) or _read_file_entries(queue)
    assert [entry["payload"]["brand_id"] for entry in entries] == ["brand-a", "brand-b"]
    assert queue.ack(entries[0]["id"]) is True
    assert cache.get() == 5


def _read_file_entries(queue):
    import json
    import os

    if not os.path.exists(queue.file_path):
        return []
    with open(queue.file_path, "r") as handle:
        return json.load(handle)


@pytest.mark.parametrize("ttl", [0.0, 1.0, 30.0])
def test_ttl_zero_disables_reuse(tmp_path, ttl):
    clock = FakeClock()
    cache = _cache(clock, ttl=ttl)
    db = FakeSupabase(count=2)
    queue = _dlq(db, cache, tmp_path)

    assert queue.get_count() == 2
    assert queue.get_count() == 2
    assert len(db.queries) == (2 if ttl == 0.0 else 1)
