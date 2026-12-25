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

from contextvars import ContextVar
from typing import Any, Mapping, Optional

from services.telemetry.sanitize import is_safe_route_template, is_valid_trace_id

TRACEPARENT_HEADER = "traceparent"
TRACESTATE_HEADER = "tracestate"
CORRELATION_HEADER = "x-correlation-id"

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
