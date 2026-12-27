"""Contract tests for the projected `events` poll.

The consumer used to transfer every column of `public.events` on every poll -
including the claim bookkeeping it writes itself and the producer provenance
envelope it never reads. These tests pin the projection and prove the consumer
still behaves identically with only the projected columns present.
"""

import importlib.util
import pathlib

from core.event_consumer import EventConsumer

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class _FakeResult:
    def __init__(self, data):
        self.data = data


class _FakeQuery:
    """Minimal PostgREST builder that records the select projection."""

    def __init__(self, rows, log):
        self._rows = rows
        self._log = log

    def select(self, columns):
        self._log["select"] = columns
        return self

    def eq(self, *args, **kwargs):
        return self

    def gte(self, *args, **kwargs):
        return self

    def or_(self, *args, **kwargs):
        return self

    def order(self, *args, **kwargs):
        return self

    def limit(self, value):
        self._log["limit"] = value
        return self

    def execute(self):
        return _FakeResult(self._rows)


class _FakeTable:
    def __init__(self, rows, log):
        self._rows = rows
        self._log = log

    def select(self, columns):
        self._log["select"] = columns
        return _FakeQuery(self._rows, self._log)


class _FakeSupabase:
    def __init__(self, rows):
        self._rows = rows
        self.log = {}

    def table(self, name):
        self.log["table"] = name
        return _FakeTable(self._rows, self.log)


def _row(**overrides):
    row = {
        "id": "evt-1",
        "event_type": "publish_requested",
        "source_service": "content_engine",
        "payload": {"status": "queued"},
        "created_at": "2026-12-27T10:00:00+00:00",
    }
    row.update(overrides)
    return row


def _consumer(rows):
    client = _FakeSupabase(rows)
    consumer = EventConsumer(supabase_client=client)
    consumer._processed = []
    consumer._process_event = lambda event: consumer._processed.append(event)
    consumer._claim_event = lambda event_id: True
    return consumer, client


def test_poll_requests_only_the_columns_the_consumer_reads():
    consumer, client = _consumer([_row()])
    consumer._poll_events()

    assert client.log["select"] == EventConsumer.POLLED_EVENT_COLUMNS
    requested = set(client.log["select"].split(","))
    assert requested == {"id", "event_type", "source_service", "payload", "created_at"}


def test_projection_excludes_claim_bookkeeping_and_provenance():
    requested = set(EventConsumer.POLLED_EVENT_COLUMNS.split(","))
    for column in (
        "claimed_by",
        "claimed_at",
        "processed",
        "processed_at",
        "processing_error",
        "provenance_envelope",
        "workspace_id",
        "correlation_id",
        "decision_id",
        "brand_id",
        "parent_event_id",
        "schema_version",
        "source_instance",
    ):
        assert column not in requested


def test_projected_rows_still_dispatch_normally():
    consumer, _ = _consumer([_row(), _row(id="evt-2")])
    dispatched = consumer._poll_events()

    assert dispatched == 2
    assert [event["id"] for event in consumer._processed] == ["evt-1", "evt-2"]
    # source_service survives the projection and is what _process_event reads.
    assert consumer._processed[0]["source_service"] == "content_engine"


def test_processed_event_carries_name_source_and_payload():
    consumer, _ = _consumer([_row()])
    consumer._process_event = EventConsumer._process_event.__get__(
        consumer, EventConsumer,
    )
    consumer._poll_events()

    # _process_event normalizes event_type -> event_name and source_service ->
    # source_service, and tracks the payload for correlation.
    assert consumer._recent_events, "processed event was not tracked for correlation"
    tracked = consumer._recent_events[-1]
    assert tracked["event_name"] == "publish_requested"
    assert tracked["payload"] == {"status": "queued"}


def test_benchmark_script_projection_matches_the_consumer():
    """Drift guard: the benchmark measures the projection the code uses."""
    spec = importlib.util.spec_from_file_location(
        "benchmark_supabase_bandwidth",
        REPO_ROOT / "scripts" / "benchmark_supabase_bandwidth.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.POLLED_EVENT_COLUMNS == list(
        EventConsumer.POLLED_EVENT_COLUMNS.split(",")
    )
    assert set(module.POLLED_EVENT_COLUMNS) <= set(module.EVENT_COLUMNS)


def test_benchmark_reports_a_smaller_projected_payload():
    spec = importlib.util.spec_from_file_location(
        "benchmark_supabase_bandwidth_report",
        REPO_ROOT / "scripts" / "benchmark_supabase_bandwidth.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    report = module.measure()
    poll = report["events_poll"]
    assert poll["projected_row_bytes"] < poll["full_row_bytes"]
    assert poll["full_batch"]["projected_bytes"] < poll["full_batch"]["before_bytes"]
    assert poll["full_batch"]["projected_gzip_bytes"] <= poll["full_batch"]["projected_bytes"]
    assert module.render(report)
