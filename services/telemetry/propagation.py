"""W3C trace-context propagation and correlation-id linkage.

The repository already carries an inbound correlation id (``X-Correlation-ID``
-> ``utils.ids.correlation_id_ctx``) and ``RequestTracingMiddleware`` already
echoes an inbound ``traceparent``. What was missing is the actual W3C context:
extracting an inbound ``traceparent`` so a server span joins the caller's trace,
and injecting ``traceparent`` on outbound calls.

Propagation is deliberately **trace-context only**. The default OpenTelemetry
propagator is ``tracecontext,baggage``; using it would forward whatever happens
to be in the in-process ``baggage`` (which nothing here populates, but which an
SDK user or a future change could) to a third party. Baggage is a free-form
key/value channel with no allowlist, so this module never reads it from an
inbound header and never writes one outbound.

Nothing here creates identity. When tracing is disabled every helper degrades
to "no trace id", which is the honest answer.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Mapping, Optional

from services.telemetry.sanitize import is_safe_route_template, is_valid_trace_id

TRACEPARENT_HEADER = "traceparent"
TRACESTATE_HEADER = "tracestate"
CORRELATION_HEADER = "x-correlation-id"

# ``False`` is a cached "unavailable" marker so a missing SDK is not retried on
# every request.
_TRACE_PROPAGATOR: Any = None


def _trace_propagator():
    """Return a W3C trace-context propagator, or ``None`` when unavailable."""
    global _TRACE_PROPAGATOR
    if _TRACE_PROPAGATOR is False:
        return None
    if _TRACE_PROPAGATOR is None:
        try:
            from opentelemetry.trace.propagation.tracecontext import (
                TraceContextTextMapPropagator,
            )

            _TRACE_PROPAGATOR = TraceContextTextMapPropagator()
        except Exception:  # noqa: BLE001
            _TRACE_PROPAGATOR = False
            return None
    return _TRACE_PROPAGATOR

# Request-scoped route template. Populated by ``TelemetrySpanMiddleware`` from
# ``scope["route"].path`` — the router's *declared* path — never from the URL.
# This is the only trusted source for a path that may leave the process, because
# every other source (request URL, transaction name, breadcrumb, log line)
# carries resource identifiers.
#
# A per-request holder is created at the start of each request and mutated once
# routing completes. It is not reset: the context belongs to the request task,
# so there is no cross-request lifetime, and resetting would remove the value
# before an outer exception hook (Sentry) reads it.
_ROUTE_TEMPLATE: ContextVar[Optional[dict]] = ContextVar("kdo_route_template", default=None)


def bind_route_template() -> dict:
    """Start a fresh route-template holder for this request. Returns the holder."""
    holder: dict = {"template": ""}
    _ROUTE_TEMPLATE.set(holder)
    return holder


def set_route_template(holder: Optional[Mapping], route: Any) -> None:
    """Record the route template from a router object.

    Takes the *route object*, not a string, and reads ``.path`` from it. That is
    the provenance guarantee: a template can only come from the router's
    declaration. A caller that passes a raw path (``request.url.path``) is
    passing a ``str``, which has no ``matches`` callable, and is refused — no
    shape heuristic is involved, because a raw path and a declared static route
    are textually indistinguishable.

    ``is_safe_route_template`` is applied afterwards as a cheap net against a
    query string, fragment or absolute URL arriving some other way.
    """
    if not isinstance(holder, dict):
        return
    if not callable(getattr(route, "matches", None)):
        return
    template = getattr(route, "path", None)
    if is_safe_route_template(template):
        holder["template"] = template


def current_route_template() -> str:
    """Resolved route template for the current request, or ``""``.

    ``""`` means "unknown". Callers must treat it as "omit the path", never as
    "fall back to the request path".
    """
    holder = _ROUTE_TEMPLATE.get()
    if not holder:
        return ""
    template = str(holder.get("template") or "")
    return template if is_safe_route_template(template) else ""


def extract_context(headers: Mapping[str, str]):
    """Return an OTel context built from an inbound ``traceparent``, or ``None``.

    Trace context only: an inbound ``baggage`` header is ignored, so it can never
    re-enter an outbound request. ``None`` means "cannot propagate", which
    callers must treat as "start a new trace" rather than as an error.
    """
    propagator = _trace_propagator()
    if propagator is None:
        return None
    try:
        lowered = {str(k).lower(): v for k, v in headers.items()}
        if TRACEPARENT_HEADER not in lowered:
            return None
        return propagator.extract(lowered)
    except Exception:  # noqa: BLE001
        return None


def inject_trace_headers(headers: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Copy ``headers`` and add the current W3C trace context, if any.

    Only ``traceparent``/``tracestate`` are written. Baggage is never injected.
    """
    out = {str(k): str(v) for k, v in (headers or {}).items()}
    propagator = _trace_propagator()
    if propagator is None:
        return out
    try:
        propagator.inject(out)
    except Exception:  # noqa: BLE001
        return {str(k): str(v) for k, v in (headers or {}).items()}
    return out


def _coerce_span_id(value: Any, width: int) -> Optional[int]:
    """Parse a persisted id: an int, or a fixed-width hex string. Else ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if len(text) != width or any(c not in "0123456789abcdefABCDEF" for c in text):
            return None
        try:
            return int(text, 16)
        except ValueError:
            return None
    return None


def _coerce_trace_flags(value: Any) -> int:
    """Parse persisted W3C trace flags, defaulting to unsampled.

    An absent or malformed carrier flag is treated as *not sampled*. That is the
    safe direction: a trace may be dropped, it can never be promoted into the
    exporter by telemetry alone.
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if 0 <= value <= 0xFF else 0
    if isinstance(value, str):
        text = value.strip()
        if 1 <= len(text) <= 2 and all(c in "0123456789abcdefABCDEF" for c in text):
            try:
                return int(text, 16)
            except ValueError:
                return 0
    return 0


def context_from_span_ids(trace_id: Any, span_id: Any, trace_flags: Any = None):
    """Rebuild a parent context from persisted (non-W3C) span ids, or ``None``.

    A durable/queued carrier can only store the numeric ids and the trace flags.
    This reconstructs a remote parent so a later background span joins the
    originating trace *and keeps its sampling decision* — an unsampled parent
    stays unsampled, so ``ParentBased`` sampling is unchanged across the queue
    boundary. Ids that are not a non-zero 128-bit trace id / 64-bit span id are
    refused rather than guessed at.
    """
    try:
        from opentelemetry.trace import (
            NonRecordingSpan,
            SpanContext,
            TraceFlags,
            set_span_in_context,
        )
    except Exception:  # noqa: BLE001
        return None
    trace_int = _coerce_span_id(trace_id, 32)
    span_int = _coerce_span_id(span_id, 16)
    if trace_int is None or span_int is None:
        return None
    if not 0 < trace_int < (1 << 128) or not 0 < span_int < (1 << 64):
        return None
    try:
        parent = SpanContext(
            trace_id=trace_int,
            span_id=span_int,
            is_remote=True,
            trace_flags=TraceFlags(_coerce_trace_flags(trace_flags)),
        )
        if not parent.is_valid:
            return None
        return set_span_in_context(NonRecordingSpan(parent))
    except Exception:  # noqa: BLE001
        return None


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
