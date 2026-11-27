"""Regression tests for idempotent operator escalation task creation."""

import asyncio
import copy
import threading

from services.workforce.consumers.escalation_consumer import EscalationConsumer


class FakeBus:
    def __init__(self):
        self.published = []

    async def publish(self, *args, **kwargs):
        self.published.append((args, kwargs))


class FakeResponse:
    def __init__(self, data):
        self.data = data


class FakeQuery:
    def __init__(self, database):
        self.database = database
        self.equal = {}
        self.membership = {}
        self.containment = {}
        self.maximum = None
        self.insert_value = None

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, column, value):
        self.equal[column] = value
        return self

    def in_(self, column, values):
        self.membership[column] = set(values)
        return self

    def contains(self, column, value):
        self.containment[column] = value
        return self

    def limit(self, value):
        self.maximum = value
        return self

    def insert(self, value):
        self.insert_value = copy.deepcopy(value)
        return self

    def execute(self):
        with self.database.lock:
            if self.insert_value is not None:
                if any(row["id"] == self.insert_value["id"] for row in self.database.tasks):
                    raise RuntimeError("duplicate key value violates unique constraint operator_tasks_pkey")
                self.database.tasks.append(copy.deepcopy(self.insert_value))
                return FakeResponse([copy.deepcopy(self.insert_value)])

            rows = list(self.database.tasks)
            for column, value in self.equal.items():
                rows = [row for row in rows if row.get(column) == value]
            for column, values in self.membership.items():
                rows = [row for row in rows if row.get(column) in values]
            for column, expected in self.containment.items():
                rows = [
                    row for row in rows
                    if isinstance(row.get(column), dict)
                    and all(row[column].get(key) == value for key, value in expected.items())
                ]
            if self.maximum is not None:
                rows = rows[: self.maximum]
            return FakeResponse(copy.deepcopy(rows))


class FakeSupabase:
    def __init__(self):
        self.tasks = []
        self.lock = threading.Lock()

    def table(self, name):
        assert name == "operator_tasks"
        return FakeQuery(self)


def escalation_event(
    engine="job_service",
    reason="warning",
    correlation_id="corr-1",
    workspace_id="platform",
):
    return {
        "event_name": "escalation_request",
        "source": "autonomous_loop",
        "correlation_id": correlation_id,
        "workspace_id": workspace_id,
        "payload": {
            "engine": engine,
            "reason": reason,
            "workspace_id": workspace_id,
            "correlation_id": correlation_id,
        },
    }


def test_existing_legacy_pending_escalation_suppresses_duplicate():
    database = FakeSupabase()
    database.tasks.append({
        "id": "task_legacy",
        "kind": "operator_escalation",
        "status": "pending",
        "workspace_id": "platform",
        "context": {"engine": "job_service", "reason": "warning"},
    })
    bus = FakeBus()
    consumer = EscalationConsumer(bus=bus, supabase_client=database)

    asyncio.run(consumer._on_escalation(event=escalation_event()))

    assert len(database.tasks) == 1
    assert bus.published == []
    assert consumer.get_status()["events_suppressed"] == 1


def test_repeated_escalation_without_database_uses_local_cooldown():
    bus = FakeBus()
    consumer = EscalationConsumer(bus=bus)

    asyncio.run(consumer._on_escalation(event=escalation_event(correlation_id="corr-1")))
    asyncio.run(consumer._on_escalation(event=escalation_event(correlation_id="corr-2")))

    assert len(bus.published) == 1
    assert consumer.get_status()["events_handled"] == 1
    assert consumer.get_status()["events_suppressed"] == 1


def test_distinct_engine_or_reason_is_not_suppressed():
    database = FakeSupabase()
    bus = FakeBus()
    consumer = EscalationConsumer(bus=bus, supabase_client=database)

    asyncio.run(consumer._on_escalation(event=escalation_event(
        engine="job_service",
        reason="warning",
    )))
    asyncio.run(consumer._on_escalation(event=escalation_event(
        engine="job_stats_service",
        reason="warning",
        correlation_id="corr-2",
    )))
    asyncio.run(consumer._on_escalation(event=escalation_event(
        engine="job_service",
        reason="provider connection unavailable",
        correlation_id="corr-3",
    )))

    assert len(database.tasks) == 3
    assert len(bus.published) == 3


def test_concurrent_consumers_create_one_task_for_same_cooldown_bucket():
    database = FakeSupabase()
    bus_a = FakeBus()
    bus_b = FakeBus()
    consumer_a = EscalationConsumer(bus=bus_a, supabase_client=database)
    consumer_b = EscalationConsumer(bus=bus_b, supabase_client=database)

    async def dispatch_concurrently():
        await asyncio.gather(
            consumer_a._on_escalation(event=escalation_event(correlation_id="corr-a")),
            consumer_b._on_escalation(event=escalation_event(correlation_id="corr-b")),
        )

    asyncio.run(dispatch_concurrently())

    assert len(database.tasks) == 1
    assert len(bus_a.published) + len(bus_b.published) == 1
    assert (
        consumer_a.get_status()["events_suppressed"]
        + consumer_b.get_status()["events_suppressed"]
    ) == 1
