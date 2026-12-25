"""W3C trace-context propagation and correlation-id linkage.

The repository already carries an inbound correlation id (``X-Correlation-ID``
-> ``utils.ids.correlation_id_ctx``) and ``RequestTracingMiddleware`` already
echoes an inbound ``traceparent``. What was missing is the actual W3C context:
extracting an inbound ``traceparent`` so a server span joins the caller's trace,
and injecting ``traceparent`` on outbound calls.

Nothing here creates identity. When tracing is disabled every helper degrades
to "no trace id", which is the honest answer.
"""

from __future__ import annotations

from typing import Mapping, Optional

from services.telemetry.sanitize import is_valid_trace_id

TRACEPARENT_HEADER = "traceparent"
TRACESTATE_HEADER = "tracestate"
CORRELATION_HEADER = "x-correlation-id"


def extract_context(headers: Mapping[str, str]):
    """Return an OTel context built from inbound headers, or ``None``.

    ``None`` means "cannot propagate", which callers must treat as "start a new
    trace" rather than as an error.
    """
    try:
        from opentelemetry.propagate import extract
    except Exception:  # noqa: BLE001
        return None
    try:
        lowered = {str(k).lower(): v for k, v in headers.items()}
        if TRACEPARENT_HEADER not in lowered:
            return None
        return extract(lowered)
    except Exception:  # noqa: BLE001
        return None


def inject_trace_headers(headers: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Copy ``headers`` and add the current W3C trace context, if any."""
    out = {str(k): str(v) for k, v in (headers or {}).items()}
    try:
        from opentelemetry.propagate import inject
    except Exception:  # noqa: BLE001
        return out
    try:
        inject(out)
    except Exception:  # noqa: BLE001
        return {str(k): str(v) for k, v in (headers or {}).items()}
    return out


def current_trace_id() -> Optional[str]:
    """Hex trace id of the active span, or ``None`` when not sampling/active."""
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        context = span.get_span_context()
        if not getattr(context, "is_valid", False):
            return None
        value = format(context.trace_id, "032x")
        return value if is_valid_trace_id(value) else None
    except Exception:  # noqa: BLE001
        return None


def current_span_id() -> Optional[str]:
    try:
        from opentelemetry import trace

        context = trace.get_current_span().get_span_context()
        if not getattr(context, "is_valid", False):
            return None
        return format(context.span_id, "016x")
    except Exception:  # noqa: BLE001
        return None


def correlation_id_from_headers(headers: Mapping[str, str]) -> str:
    """Inbound correlation id, or an empty string. Never invents one."""
    for key, value in headers.items():
        if str(key).lower() == CORRELATION_HEADER:
            return str(value or "")[:128]
    return ""
