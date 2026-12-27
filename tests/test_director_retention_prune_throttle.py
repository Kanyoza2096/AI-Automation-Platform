"""Retention pruning must be throttled per table + ownership scope.

Pruning on every observation write issued an excess-row SELECT plus a DELETE per
write. The destination project answered those with statement timeouts
(GET /director_observations?...&offset=500&limit=1000 -> 500). These tests pin
the throttle contract without touching the retention caps themselves.
"""

import pytest

from services.director.models import Health, Observation, Sector
from services.director.stores import AsyncSupabaseStore


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeResult:
    def __init__(self, data=None, count=None):
        self.data = data if data is not None else []
        self.count = count


class FakeQuery:
    def __init__(self, db, table, operation):
        self._db = db
        self._table = table
        self._operation = operation
        self._id_filter = None
        self._shape = ""

    def select(self, *args, **kwargs):
        return self

    def eq(self, *args, **kwargs):
        return self

    def is_(self, *args, **kwargs):
        return self

    def contains(self, *args, **kwargs):
        return self

    def in_(self, column, values):
        self._id_filter = list(values)
        return self

    def order(self, *args, **kwargs):
        return self

    def range(self, *args, **kwargs):
        self._shape = "range"
        return self

    def limit(self, *args, **kwargs):
        self._shape = "limit"
        return self

    def update(self, payload):
        return self

    def upsert(self, payload):
        return self

    def delete(self):
        return self

    def execute(self):
        self._db.calls.append((self._table, self._operation, self._shape))
        if self._db.fail_retention_select and self._operation == "select" and self._shape == "range":
            raise RuntimeError("statement timeout")
        if self._db.fail_delete and self._operation == "delete":
            raise RuntimeError("statement timeout")
        if self._operation == "select":
            # The retention read is the bounded-range page; the observation
            # dedup lookup uses limit(1) and must not report the excess rows.
            if self._shape == "range":
                return FakeResult(self._db.excess_rows)
            return FakeResult([])
        return FakeResult([])


class FakeTable:
    def __init__(self, db, table):
        self._db = db
        self._table = table

    def select(self, *args, **kwargs):
        return FakeQuery(self._db, self._table, "select")

    def insert(self, payload):
        return FakeQuery(self._db, self._table, "insert")

    def update(self, payload):
        return FakeQuery(self._db, self._table, "update")

    def upsert(self, payload):
        return FakeQuery(self._db, self._table, "upsert")

    def delete(self):
        return FakeQuery(self._db, self._table, "delete")


class FakeDatabase:
    """Records retention statements and can fail reads or deletes."""

    def __init__(self, excess_rows=None):
        self.calls = []
        self.excess_rows = excess_rows if excess_rows is not None else [{"id": 9001}]
        self.fail_retention_select = False
        self.fail_delete = False

    def table(self, name):
        return FakeTable(self, name)

    def rpc(self, name, params):
        return FakeQuery(self, name, "rpc")

    def count_calls(self, table, operation, shape=None):
        return sum(
            1 for row in self.calls
            if row[0] == table and row[1] == operation
            and (shape is None or row[2] == shape)
        )

    def count_retention_prunes(self, table="director_observations"):
        """Retention reads are the bounded-range SELECT, not the dedup lookup."""
        return self.count_calls(table, "select", "range")


def _store(db, clock, interval=60.0):
    # The circuit breaker would open after repeated synthetic failures; a wide
    # threshold keeps the assertion about attempts rather than breaker state.
    store = AsyncSupabaseStore(
        db,
        prune_min_interval_seconds=interval,
        monotonic_clock=clock,
    )
    return store


def _observation(workspace_id=None, source="monitor"):
    return Observation(source=source, sector=Sector.INFRA, status=Health.NOMINAL,
                       workspace_id=workspace_id)


@pytest.mark.asyncio
async def test_repeated_writes_in_one_scope_prune_once_per_interval():
    clock = FakeClock()
    db = FakeDatabase()
    store = _store(db, clock)

    for index in range(5):
        await store.save_observation(_observation(workspace_id="ws-a", source=f"monitor-{index}"))

    assert db.count_retention_prunes() == 1
    assert db.count_calls("director_observations", "delete") == 1

    clock.advance(59.0)
    await store.save_observation(_observation(workspace_id="ws-a", source="monitor-late"))
    assert db.count_retention_prunes() == 1


@pytest.mark.asyncio
async def test_pruning_resumes_after_interval_expiry():
    clock = FakeClock()
    db = FakeDatabase()
    store = _store(db, clock)

    await store.save_observation(_observation(workspace_id="ws-a", source="monitor-1"))
    assert db.count_retention_prunes() == 1

    clock.advance(60.0)
    await store.save_observation(_observation(workspace_id="ws-a", source="monitor-2"))
    assert db.count_retention_prunes() == 2


@pytest.mark.asyncio
async def test_different_scopes_do_not_suppress_one_another():
    clock = FakeClock()
    db = FakeDatabase()
    store = _store(db, clock)

    await store.save_observation(_observation(workspace_id="ws-a", source="monitor-a"))
    await store.save_observation(_observation(workspace_id="ws-b", source="monitor-b"))
    await store.save_observation(_observation(workspace_id=None, source="monitor-platform"))

    # One prune per distinct scope, even though all three happened in one window.
    assert db.count_retention_prunes() == 3

    # A second write in the already-pruned scope is still suppressed.
    await store.save_observation(_observation(workspace_id="ws-a", source="monitor-a2"))
    assert db.count_retention_prunes() == 3


@pytest.mark.asyncio
async def test_failed_prune_is_retried_on_the_next_write():
    # One failed retention read is one attempt plus two transport retries.
    ATTEMPT = 3
    clock = FakeClock()
    db = FakeDatabase()
    db.fail_retention_select = True
    store = _store(db, clock)

    await store.save_observation(_observation(workspace_id="ws-a", source="monitor-1"))
    assert db.count_retention_prunes() == ATTEMPT
    assert store._prune_last_success == {}

    # A failed attempt must not consume the interval.
    await store.save_observation(_observation(workspace_id="ws-a", source="monitor-2"))
    assert db.count_retention_prunes() == 2 * ATTEMPT

    db.fail_retention_select = False
    await store.save_observation(_observation(workspace_id="ws-a", source="monitor-3"))
    assert db.count_retention_prunes() == 2 * ATTEMPT + 1

    # The successful attempt now throttles.
    await store.save_observation(_observation(workspace_id="ws-a", source="monitor-4"))
    assert db.count_retention_prunes() == 2 * ATTEMPT + 1


@pytest.mark.asyncio
async def test_failed_delete_is_not_remembered_as_a_successful_prune():
    clock = FakeClock()
    db = FakeDatabase()
    db.fail_delete = True
    store = _store(db, clock)

    await store.save_observation(_observation(workspace_id="ws-a", source="monitor-1"))
    assert db.count_retention_prunes() == 1
    # One failed delete is one attempt plus two transport retries.
    assert db.count_calls("director_observations", "delete") == 3
    assert store._prune_last_success == {}

    await store.save_observation(_observation(workspace_id="ws-a", source="monitor-2"))
    assert db.count_calls("director_observations", "delete") == 6


@pytest.mark.asyncio
async def test_save_still_succeeds_when_retention_is_unavailable():
    clock = FakeClock()
    db = FakeDatabase()
    db.fail_retention_select = True
    store = _store(db, clock)

    observation = _observation(workspace_id="ws-a", source="monitor-1")
    await store.save_observation(observation)

    assert db.count_calls("director_observations", "insert") == 1
    assert store._prune_last_success == {}


@pytest.mark.asyncio
async def test_throttle_is_disabled_when_interval_is_zero():
    clock = FakeClock()
    db = FakeDatabase()
    store = _store(db, clock, interval=0.0)

    for index in range(3):
        await store.save_observation(_observation(workspace_id="ws-a", source=f"monitor-{index}"))

    assert db.count_retention_prunes() == 3


@pytest.mark.asyncio
async def test_throttle_state_is_bounded_across_many_workspaces():
    clock = FakeClock()
    db = FakeDatabase()
    store = _store(db, clock)
    store.PRUNE_THROTTLE_MAX_SCOPES = 2

    await store.save_observation(_observation(workspace_id="ws-a", source="monitor-a"))
    clock.advance(60.0)
    await store.save_observation(_observation(workspace_id="ws-b", source="monitor-b"))
    clock.advance(60.0)
    await store.save_observation(_observation(workspace_id="ws-c", source="monitor-c"))

    assert len(store._prune_last_success) <= 2


@pytest.mark.asyncio
async def test_decision_and_trace_pruning_is_throttled_per_table():
    clock = FakeClock()
    db = FakeDatabase()
    store = _store(db, clock)

    await store._prune_recent_records(
        "director_decision_traces", 200, scope_type="workspace", workspace_id="ws-a",
    )
    await store._prune_recent_records(
        "director_decision_traces", 200, scope_type="workspace", workspace_id="ws-a",
    )
    await store._prune_recent_records(
        "director_decision_memory", 2000, scope_type="workspace", workspace_id="ws-a",
    )

    assert db.count_retention_prunes("director_decision_traces") == 1
    assert db.count_retention_prunes("director_decision_memory") == 1
