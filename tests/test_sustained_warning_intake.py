from datetime import datetime, timezone, timedelta

from core.event_consumer import EventConsumer


class FakeResponse:
    def __init__(self, data):
        self.data = data


class FakeQuery:
    def __init__(self, rows):
        self.rows = rows
        self.filters = []
        self.selected = None

    def select(self, value):
        self.selected = value
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def gte(self, key, value):
        self.filters.append((key, value))
        return self

    def lte(self, key, value):
        self.filters.append((key, value))
        return self

    def order(self, *args, **kwargs):
        return self

    def limit(self, *args):
        return self

    def execute(self):
        return FakeResponse(self.rows)


class FakeSupabase:
    def __init__(self, rows):
        self.query = FakeQuery(rows)

    def table(self, name):
        assert name == "events"
        return self.query


def _warning(event_id, engine="job_service", created_at=None):
    return {
        "id": event_id,
        "payload": {"status": "warning", "engine": engine},
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
    }


def test_sustained_warning_queries_canonical_source_service_column():
    now = datetime.now(timezone.utc)
    rows = [_warning("one", created_at=(now - timedelta(minutes=2)).isoformat())]
    consumer = EventConsumer(supabase_client=FakeSupabase(rows))
    consumer._handle_critical_alert = lambda *args, **kwargs: True

    assert consumer._handle_sustained_warning(
        {"engine": "job_service", "status": "warning"},
        event_id="one",
        source="meta_engine",
        created_at=now.isoformat(),
    ) is True

    assert ("source_service", "meta_engine") in consumer.supabase.query.filters
    assert ("source", "meta_engine") not in consumer.supabase.query.filters


def test_third_matching_warning_hands_off_read_only_investigation():
    now = datetime.now(timezone.utc)
    rows = [
        _warning("one", created_at=(now - timedelta(minutes=4)).isoformat()),
        _warning("two", created_at=(now - timedelta(minutes=2)).isoformat()),
    ]
    consumer = EventConsumer(supabase_client=FakeSupabase(rows))
    handoffs = []
    consumer._handle_critical_alert = lambda *args, **kwargs: handoffs.append(kwargs) or True

    assert consumer._handle_sustained_warning(
        {"engine": "job_service", "status": "warning"},
        event_id="three",
        source="meta_engine",
        created_at=now.isoformat(),
    ) is True

    assert len(handoffs) == 1
    assert handoffs[0]["allow_sustained_warning"] is True
    assert handoffs[0]["source"] == "meta_engine"


def test_single_warning_does_not_create_investigation():
    now = datetime.now(timezone.utc)
    consumer = EventConsumer(supabase_client=FakeSupabase([]))
    handoffs = []
    consumer._handle_critical_alert = lambda *args, **kwargs: handoffs.append(kwargs) or True

    assert consumer._handle_sustained_warning(
        {"engine": "job_service", "status": "warning"},
        event_id="one",
        source="meta_engine",
        created_at=now.isoformat(),
    ) is True
    assert handoffs == []
