import asyncio

from domain.analytics.event_recorder import EventRecorder


class FakeBus:
    async def subscribe(self, _event_name, _handler):
        return lambda: None


class FakeRepository:
    def __init__(self, storage_readable=True):
        self.storage_readable = storage_readable

    def check_storage(self):
        return self.storage_readable


def test_event_recorder_reports_degraded_before_subscriptions_start():
    recorder = EventRecorder(FakeRepository(), FakeBus())

    report = recorder.health_check()

    assert report["status"] == "degraded"
    assert report["metrics"]["started"] is False
    assert "event_subscriptions_incomplete" in {
        issue["type"] for issue in report["issues"]
    }


def test_event_recorder_reports_healthy_only_with_subscriptions_and_readable_storage():
    recorder = EventRecorder(FakeRepository(storage_readable=True), FakeBus())

    asyncio.run(recorder.start())
    report = recorder.health_check()
    asyncio.run(recorder.stop())

    assert report["status"] == "healthy"
    assert report["metrics"]["active_subscriptions"] == 4
    assert report["metrics"]["storage_readable"] is True


def test_event_recorder_reports_degraded_when_analytics_storage_is_unavailable():
    recorder = EventRecorder(FakeRepository(storage_readable=False), FakeBus())

    asyncio.run(recorder.start())
    report = recorder.check_health()
    asyncio.run(recorder.stop())

    assert report["status"] == "degraded"
    assert report["metrics"]["storage_readable"] is False
    assert "analytics_storage_unavailable" in {
        issue["type"] for issue in report["issues"]
    }


class FakeQuery:
    def __init__(self, client):
        self.client = client

    def select(self, columns):
        self.client.selected_columns = columns
        return self

    def limit(self, count):
        self.client.limit_count = count
        return self

    def insert(self, row):
        self.client.inserted_row = row
        return self

    def eq(self, column, value):
        self.client.filters.append((column, value))
        return self

    def order(self, column, desc=False):
        self.client.ordering = (column, desc)
        return self

    def execute(self):
        return type("Response", (), {"data": self.client.rows})()


class FakeSupabase:
    def __init__(self):
        self.filters = []
        self.rows = []
        self.ordering = None
        self.inserted_row = None
        self.selected_columns = None
        self.limit_count = None

    def table(self, name):
        assert name == "analytics_events"
        return FakeQuery(self)


def test_analytics_repository_health_probe_checks_persisted_schema_contract():
    from repositories.analytics_repository import AnalyticsRepository

    repository = AnalyticsRepository()
    client = FakeSupabase()
    repository._client = client

    assert repository.check_storage() is True
    assert "metadata" in client.selected_columns
    assert "recorded_at" in client.selected_columns
    assert client.limit_count == 1


def test_analytics_repository_preserves_non_column_event_fields_in_metadata():
    from repositories.analytics_repository import AnalyticsRepository

    repository = AnalyticsRepository()
    client = FakeSupabase()
    repository._client = client

    repository.save({
        "event": "post_generated",
        "topic": "security",
        "theme": "engineering",
        "provider": "test-provider",
        "latency_ms": 42,
    })

    assert client.inserted_row["event"] == "post_generated"
    assert client.inserted_row["topic"] == "security"
    assert client.inserted_row["metadata"] == {
        "theme": "engineering",
        "provider": "test-provider",
        "latency_ms": 42,
    }



def test_analytics_repository_records_workspace_identity_for_published_posts_and_messages():
    from repositories.analytics_repository import AnalyticsRepository

    repository = AnalyticsRepository()
    client = FakeSupabase()
    repository._client = client

    repository.record_post_published(
        "workspace topic", "facebook", "post-1", workspace_id="workspace-a",
    )
    assert client.inserted_row["workspace_id"] == "workspace-a"

    repository.record_message(
        "sender-1", "inbound", workspace_id="workspace-b",
    )
    assert client.inserted_row["workspace_id"] == "workspace-b"


def test_analytics_repository_filters_recent_reads_and_buffer_fallback_by_workspace():
    from repositories.analytics_repository import AnalyticsRepository

    repository = AnalyticsRepository()
    client = FakeSupabase()
    repository._client = client
    client.rows = [
        {"event": "post_published", "workspace_id": "workspace-a"},
        {"event": "message", "workspace_id": "workspace-b"},
        {"event": "message", "workspace_id": "workspace-a"},
    ]

    rows = repository.get_recent(workspace_id="workspace-a")

    assert rows == [
        {"event": "post_published", "workspace_id": "workspace-a"},
        {"event": "message", "workspace_id": "workspace-a"},
    ]
    assert client.filters == [("workspace_id", "workspace-a")]
    assert repository.get_counts(workspace_id="workspace-a") == {
        "buffered_events": 2,
        "posts_published": 1,
        "messages_handled": 1,
    }


def test_analytics_repository_rejects_blank_workspace_filter():
    import pytest
    from repositories.analytics_repository import AnalyticsRepository

    repository = AnalyticsRepository()
    with pytest.raises(ValueError, match="workspace_id"):
        repository.get_recent(workspace_id=" ")



def test_analytics_repository_filters_workspace_buffer_fallback():
    from repositories.analytics_repository import AnalyticsRepository

    repository = AnalyticsRepository()
    repository._buffer.extend([
        {"event": "post_published", "workspace_id": "workspace-a"},
        {"event": "message", "workspace_id": "workspace-b"},
    ])

    assert repository.get_recent(workspace_id="workspace-a") == [
        {"event": "post_published", "workspace_id": "workspace-a"},
    ]
