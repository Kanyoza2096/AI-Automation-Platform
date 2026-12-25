"""Optional outbound telemetry (OTLP spans, Sentry error grouping).

Both destinations are OFF unless an operator sets an explicit flag, and both
are best-effort: exporters run on their own bounded queues and a dead collector
results in dropped telemetry, never in a failed request or a blocked boot.

This package is additive. It does not replace structured logging
(``config/logging_config.py``), the in-process metrics collector
(``utils/metrics.py``), the Director evidence trail
(``services/director/observability.py``), or native Render logs. It adds the
one thing those deliberately do not do: ship a bounded subset of request-level
traces and unhandled errors to an external backend.

See ``docs/OBSERVABILITY_EXTERNAL_EXPORT.md``.
"""

from __future__ import annotations

__all__ = [
    "TelemetryConfig",
    "TelemetryInstallResult",
    "TelemetrySpanMiddleware",
    "boundary_span",
    "capture_exception",
    "current_trace_id",
    "inject_trace_headers",
    "install_telemetry",
    "shutdown_telemetry",
    "telemetry_status",
]

from services.telemetry.config import TelemetryConfig
from services.telemetry.middleware import TelemetrySpanMiddleware
from services.telemetry.propagation import current_trace_id, inject_trace_headers
from services.telemetry.runtime import (
    TelemetryInstallResult,
    capture_exception,
    install_telemetry,
    shutdown_telemetry,
    telemetry_status,
)
from services.telemetry.tracing import boundary_span
