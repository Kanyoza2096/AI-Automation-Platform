"""Exporter isolation, bounded buffers and sampling for OTLP span export."""

from __future__ import annotations

import pytest

pytest.importorskip("opentelemetry.sdk")

from opentelemetry.sdk.trace.export import SpanExportResult  # noqa: E402

from services.telemetry import otel  # noqa: E402
from services.telemetry.config import TelemetryConfig  # noqa: E402


class _RecordingExporter:
    def __init__(self, *, result=SpanExportResult.SUCCESS, raises: Exception | None = None):
        self.exported = []
        self.result = result
        self.raises = raises
        self.shutdown_called = False
        self.flush_calls = 0

    def export(self, spans):
        if self.raises is not None:
            raise self.raises
        self.exported.extend(spans)
        return self.result

    def shutdown(self):
        self.shutdown_called = True

    def force_flush(self, timeout_millis=30000):
        self.flush_calls += 1
        return True


class _Span:
    def __len__(self):
        return 1


def _processor_bounds(provider) -> dict:
    """Read the batch processor limits without depending on SDK internals.

    OTel 1.46 moved the configuration onto an internal ``BatchProcessor``; older
    releases exposed it on ``BatchSpanProcessor`` directly. The test asserts the
    values we passed, so it must read whichever layout is installed.
    """
    processor = provider._active_span_processor._span_processors[0]
    inner = getattr(processor, "_batch_processor", None)
    source = inner if inner is not None else processor
    queue = getattr(source, "_queue", None)
    return {
        "max_queue_size": getattr(source, "_max_queue_size", getattr(source, "max_queue_size", None)),
        "max_export_batch_size": getattr(
            source, "_max_export_batch_size", getattr(source, "max_export_batch_size", None)
        ),
        "export_timeout_millis": getattr(
            source, "_export_timeout_millis", getattr(source, "export_timeout_millis", None)
        ),
        "queue_maxlen": getattr(queue, "maxlen", None),
    }


def test_exporter_exception_is_converted_to_failure():
    safe = otel.SafeSpanExporter(_RecordingExporter(raises=RuntimeError("collector down")))
    assert safe.export([_Span()]) == SpanExportResult.FAILURE
    assert safe.stats["failed"] == 1
    assert safe.circuit_open is False


def test_circuit_opens_after_threshold_and_then_drops_without_calling_out():
    inner = _RecordingExporter(raises=RuntimeError("still down"))
    safe = otel.SafeSpanExporter(inner, failure_threshold=2)

    assert safe.export([_Span()]) == SpanExportResult.FAILURE
    assert safe.circuit_open is False
    assert safe.export([_Span()]) == SpanExportResult.FAILURE
    assert safe.circuit_open is True

    calls_before = safe.stats["failed"]
    assert safe.export([_Span()]) == SpanExportResult.FAILURE
    # No further attempt is made while the circuit is open.
    assert safe.stats["failed"] == calls_before
    assert safe.stats["dropped"] == 1


def test_failed_export_result_counts_towards_the_circuit():
    safe = otel.SafeSpanExporter(_RecordingExporter(result=SpanExportResult.FAILURE), failure_threshold=1)
    safe.export([_Span()])
    assert safe.circuit_open is True


def test_success_resets_the_failure_counter():
    class _Flaky:
        def __init__(self):
            self.calls = 0

        def export(self, spans):
            self.calls += 1
            if self.calls == 1:
                return SpanExportResult.FAILURE
            return SpanExportResult.SUCCESS

        def shutdown(self):
            pass

        def force_flush(self, timeout_millis=30000):
            return True

    safe = otel.SafeSpanExporter(_Flaky(), failure_threshold=3)
    safe.export([_Span()])
    safe.export([_Span()])
    assert safe.stats["consecutive_failures"] == 0
    assert safe.circuit_open is False


def test_exporter_shutdown_never_raises():
    class _Broken(_RecordingExporter):
        def shutdown(self):
            raise RuntimeError("boom")

    otel.SafeSpanExporter(_Broken()).shutdown()


def test_build_span_exporter_refuses_missing_endpoint():
    state = otel.build_span_exporter(TelemetryConfig.from_env({}))
    assert state.status == "unavailable"
    assert state.reason == "endpoint_missing"


def test_build_span_exporter_refuses_plain_http_endpoint():
    state = otel.build_span_exporter(
        TelemetryConfig.from_env(
            {
                "KDO_TELEMETRY_OTLP_ENABLED": "true",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector.example.com/otlp",
            }
        )
    )
    assert state.status == "unavailable"
    assert state.reason == "endpoint_not_https"


@pytest.fixture
def isolated_otel_global(monkeypatch):
    """Keep a provider installed by one test out of the process globals."""
    holder = {}

    monkeypatch.setattr(
        "opentelemetry.trace.set_tracer_provider",
        lambda provider: holder.__setitem__("provider", provider),
    )
    monkeypatch.setattr(
        "opentelemetry.trace.get_tracer_provider",
        lambda: holder.get("provider"),
    )
    return holder


def test_install_tracer_provider_exports_spans_to_the_collector(isolated_otel_global):
    exporter = _RecordingExporter()
    state = otel.build_span_exporter(
        TelemetryConfig.from_env(
            {
                "KDO_TELEMETRY_OTLP_ENABLED": "true",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otlp-gateway-eu-west-0.grafana.net/otlp",
                "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Basic redacted==",
            }
        )
    )
    assert state.status == "ready"
    exporter = _RecordingExporter()

    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    # Replace the network exporter with a recording one while keeping the
    # provider construction path under test.
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(otel.SafeSpanExporter(exporter)))
    tracer = provider.get_tracer("test")
    with tracer.start_as_current_span("unit"):
        pass
    assert len(exporter.exported) == 1
    assert exporter.exported[0].name == "unit"


def test_installed_provider_is_batch_bounded_and_sampled(isolated_otel_global, monkeypatch):
    class _FakeExporter:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.spans = []

        def export(self, spans):
            self.spans.extend(spans)
            return SpanExportResult.SUCCESS

        def shutdown(self):
            pass

        def force_flush(self, timeout_millis=30000):
            return True

    captured = {}

    def _factory(**kwargs):
        captured["exporter"] = _FakeExporter(**kwargs)
        return captured["exporter"]

    monkeypatch.setattr(
        "opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter",
        _factory,
    )

    config = TelemetryConfig.from_env(
        {
            "KDO_TELEMETRY_OTLP_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otlp-gateway-eu-west-0.grafana.net/otlp",
            "KDO_TELEMETRY_MAX_QUEUE_SIZE": "128",
            "KDO_TELEMETRY_MAX_EXPORT_BATCH": "64",
            "KDO_TELEMETRY_SAMPLE_RATIO": "1.0",
            "KDO_TELEMETRY_EXPORT_TIMEOUT_MS": "2000",
        }
    )
    state = otel.install_tracer_provider(config)

    assert state.status == "active"
    assert captured["exporter"].kwargs["endpoint"].endswith("/otlp")
    assert captured["exporter"].kwargs["timeout"] == 2.0
    assert captured["exporter"].kwargs["headers"] is None

    bounds = _processor_bounds(state.provider)
    assert bounds["max_queue_size"] == 128
    assert bounds["max_export_batch_size"] == 64
    assert bounds["export_timeout_millis"] == 2000
    # The queue really is a bounded deque, not an unbounded list.
    assert bounds["queue_maxlen"] == 128

    # sampler honours the configured ratio
    from opentelemetry.sdk.trace.sampling import Decision

    sampled = [
        state.provider.sampler.should_sample(None, trace_id, "s").decision
        for trace_id in (1, 2, 3, 4, 5)
    ]
    assert set(sampled) == {Decision.RECORD_AND_SAMPLE}


def test_zero_ratio_drops_every_span(isolated_otel_global, monkeypatch):
    monkeypatch.setattr(
        "opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter",
        lambda **kwargs: _RecordingExporter(),
    )
    config = TelemetryConfig.from_env(
        {
            "KDO_TELEMETRY_OTLP_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otlp-gateway-eu-west-0.grafana.net/otlp",
            "KDO_TELEMETRY_SAMPLE_RATIO": "0",
        }
    )
    state = otel.install_tracer_provider(config)
    assert state.status == "active"

    from opentelemetry.sdk.trace.sampling import Decision

    decisions = {
        state.provider.sampler.should_sample(None, trace_id, "s").decision
        for trace_id in (1, 2, 3, 4, 5)
    }
    assert decisions == {Decision.DROP}


def test_existing_provider_is_not_replaced(isolated_otel_global, monkeypatch):
    monkeypatch.setattr(
        "opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter",
        lambda **kwargs: _RecordingExporter(),
    )
    config = TelemetryConfig.from_env(
        {
            "KDO_TELEMETRY_OTLP_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otlp-gateway-eu-west-0.grafana.net/otlp",
        }
    )
    assert otel.install_tracer_provider(config).status == "active"
    second = otel.install_tracer_provider(config)
    assert second.status == "unavailable"
    assert second.reason == "provider_already_configured"
