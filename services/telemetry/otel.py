"""OTLP span export built on the already-declared OpenTelemetry SDK.

The repository has shipped ``opentelemetry-api``/``opentelemetry-sdk`` in
``requirements.txt`` for some time and five modules already create tracers, but
no provider was ever installed, so every span was silently discarded. This
module installs the provider and nothing else: it does not add instrumentation
libraries, does not emit custom metrics, and does not touch the process logging
pipeline.

Failure policy: export is best effort. ``SafeSpanExporter`` wraps the real
exporter so that an unreachable or misbehaving collector can only result in
dropped spans — never an exception in application code, an unbounded retry
loop, or a growing memory buffer. After a small number of consecutive failures
the circuit opens and spans are dropped for the rest of the process lifetime;
that is deliberate, because a free-tier destination that has started rejecting
requests will not recover by being hammered.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

from services.telemetry.config import TelemetryConfig
from services.telemetry.sanitize import sanitize_attributes

logger = logging.getLogger("kanyoza.telemetry.otlp")

TRACER_NAME = "kdo.service"

# Consecutive exporter failures tolerated before the circuit opens.
FAILURE_THRESHOLD = 3


@dataclass
class ExportState:
    status: str
    reason: str = ""
    provider: Any = None
    exporter: Any = None


def _span_export_result():
    from opentelemetry.sdk.trace.export import SpanExportResult

    return SpanExportResult


class SafeSpanExporter:
    """Wrap a span exporter so it can never raise into the SDK batch thread.

    Implements the ``opentelemetry.sdk.trace.export.SpanExporter`` protocol by
    duck typing; subclassing at import time would make this module depend on the
    SDK being importable, which it must not.
    """

    def __init__(self, exporter: Any, *, failure_threshold: int = FAILURE_THRESHOLD) -> None:
        self._exporter = exporter
        self._failure_threshold = max(1, int(failure_threshold))
        self._consecutive_failures = 0
        self._circuit_open = False
        self._exported = 0
        self._dropped = 0
        self._failed = 0

    @property
    def circuit_open(self) -> bool:
        return self._circuit_open

    @property
    def stats(self) -> dict[str, int | bool]:
        return {
            "exported": self._exported,
            "dropped": self._dropped,
            "failed": self._failed,
            "consecutive_failures": self._consecutive_failures,
            "circuit_open": self._circuit_open,
        }

    def reset_circuit(self) -> None:
        self._circuit_open = False
        self._consecutive_failures = 0

    def export(self, spans):
        result_cls = _span_export_result()
        if self._circuit_open:
            count = len(spans) if hasattr(spans, "__len__") else 0
            self._dropped += count
            return result_cls.FAILURE
        try:
            result = self._exporter.export(spans)
        except Exception as exc:  # noqa: BLE001 - exporter failure must not propagate
            self._record_failure(type(exc).__name__)
            return result_cls.FAILURE
        if result == result_cls.SUCCESS:
            self._exported += len(spans) if hasattr(spans, "__len__") else 0
            self._consecutive_failures = 0
            return result
        self._record_failure("export_result_failure")
        return result_cls.FAILURE

    def _record_failure(self, reason: str) -> None:
        self._failed += 1
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._failure_threshold and not self._circuit_open:
            self._circuit_open = True
            logger.warning(
                "telemetry.otlp.circuit_open",
                extra={"event": "telemetry.otlp.circuit_open", "reason": reason[:64]},
            )

    def shutdown(self) -> None:
        try:
            self._exporter.shutdown()
        except Exception:  # noqa: BLE001 - shutdown must never raise
            logger.debug("telemetry.otlp.exporter_shutdown_failed", exc_info=True)

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        try:
            return bool(self._exporter.force_flush(timeout_millis=timeout_millis))
        except Exception:  # noqa: BLE001
            return False


def build_span_exporter(config: TelemetryConfig) -> ExportState:
    """Construct the OTLP exporter. Returns a reason code instead of raising."""
    if not config.endpoint_usable:
        return ExportState(status="unavailable", reason=config.endpoint_reason)
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    except ImportError:
        return ExportState(status="unavailable", reason="exporter_package_missing")
    try:
        exporter = OTLPSpanExporter(
            endpoint=config.endpoint,
            headers=dict(config.headers) or None,
            timeout=config.export_timeout_ms / 1000.0,
        )
    except Exception as exc:  # noqa: BLE001
        return ExportState(status="unavailable", reason=f"exporter_init_failed:{type(exc).__name__}")
    return ExportState(status="ready", exporter=exporter)


def install_tracer_provider(config: TelemetryConfig) -> ExportState:
    """Install a batch-exporting tracer provider. Never raises."""
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
    except ImportError:
        return ExportState(status="unavailable", reason="sdk_missing")

    try:
        existing = trace.get_tracer_provider()
        if isinstance(existing, TracerProvider):
            return ExportState(status="unavailable", reason="provider_already_configured", provider=existing)
    except Exception:  # noqa: BLE001 - a weird global provider is not fatal
        pass

    export_state = build_span_exporter(config)
    if export_state.status != "ready":
        return export_state

    safe_exporter = SafeSpanExporter(export_state.exporter)
    try:
        # Resource(...) rather than Resource.create(...) on purpose: create()
        # merges OTEL_RESOURCE_ATTRIBUTES, which would bypass ATTRIBUTE_ALLOWLIST.
        resource = Resource(
            sanitize_attributes(
                {
                    "service.name": config.service_name,
                    "service.version": config.service_version or None,
                    "deployment.environment.name": config.environment or None,
                }
            )
        )
        provider = TracerProvider(
            resource=resource,
            sampler=ParentBased(TraceIdRatioBased(config.sample_ratio)),
        )
        provider.add_span_processor(
            BatchSpanProcessor(
                safe_exporter,
                max_queue_size=config.max_queue_size,
                schedule_delay_millis=config.schedule_delay_ms,
                max_export_batch_size=min(config.max_export_batch, config.max_queue_size),
                export_timeout_millis=config.export_timeout_ms,
            )
        )
        trace.set_tracer_provider(provider)
    except Exception as exc:  # noqa: BLE001
        return ExportState(status="unavailable", reason=f"provider_init_failed:{type(exc).__name__}")

    return ExportState(status="active", provider=provider, exporter=safe_exporter)


def get_tracer():
    """Return the service tracer, or ``None`` when the SDK is unusable."""
    try:
        from opentelemetry import trace

        return trace.get_tracer(TRACER_NAME)
    except Exception:  # noqa: BLE001
        return None


def active_provider() -> Optional[Any]:
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider

        provider = trace.get_tracer_provider()
        return provider if isinstance(provider, TracerProvider) else None
    except Exception:  # noqa: BLE001
        return None
