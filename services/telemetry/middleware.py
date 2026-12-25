"""ASGI middleware producing one server span per HTTP request.

This is the only new request-path hook. It is deliberately not a tracing
framework: there is no instrumentation of libraries, no request/response
inspection beyond the status code, and no attribute that this module does not
explicitly allowlist.

Privacy rules enforced here:

* route *template* only (``/api/v1/missions/{mission_id}``), never the raw path
  with its identifiers;
* no query string (OAuth ``code``/``state`` live there);
* no request or response headers;
* no request or response body, ever;
* no tenant/workspace/user attribute;
* exceptions are reduced to their class name.

Health and documentation endpoints are skipped: they are polled constantly and
would dominate any free-tier span quota while saying nothing about behaviour.

When the provider is not installed, ``start_as_current_span`` yields a
non-recording span and this middleware costs a dict lookup. That is why it can
be registered unconditionally instead of rebuilding the stack when a flag
changes.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

from services.telemetry.propagation import (
    CORRELATION_HEADER,
    bind_route_template,
    extract_context,
    set_route_template,
)
from services.telemetry.sanitize import sanitize_attributes

logger = logging.getLogger("kanyoza.telemetry.http")

# Never read, even in memory: these are the credential-carrying headers.
_NEVER_FORWARDED_HEADERS = frozenset(
    {"authorization", "cookie", "set-cookie", "proxy-authorization", "x-api-key"}
)

DEFAULT_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "/health",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/favicon.ico",
)


class TelemetrySpanMiddleware:
    """Pure-ASGI middleware (no BaseHTTPMiddleware task-group overhead)."""

    def __init__(
        self,
        app: Any,
        *,
        tracer_getter=None,
        excluded_prefixes: Iterable[str] | None = None,
    ) -> None:
        self.app = app
        self._tracer_getter = tracer_getter or _default_tracer_getter
        self.excluded_prefixes = tuple(excluded_prefixes or DEFAULT_EXCLUDED_PREFIXES)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "") or ""
        method = str(scope.get("method", "") or "")
        if method in ("OPTIONS", "HEAD") or path.startswith(self.excluded_prefixes):
            await self.app(scope, receive, send)
            return

        tracer = self._tracer_getter()
        # Bound before the app runs and before the tracer check: the resolved
        # route template is what Sentry may export as a path, and that must work
        # when OTLP is off and only Sentry is enabled.
        route_holder = bind_route_template()

        if tracer is None:
            try:
                await self.app(scope, receive, send)
            finally:
                set_route_template(route_holder, scope.get("route"))
            return

        headers = {}
        for raw_name, raw_value in scope.get("headers") or []:
            name = _as_text(raw_name).lower()
            if name in _NEVER_FORWARDED_HEADERS:
                continue
            headers[name] = _as_text(raw_value)
        parent_context = extract_context(headers)
        correlation_id = _header(headers, CORRELATION_HEADER)

        attributes = sanitize_attributes(
            {
                "http.request.method": method,
                "url.scheme": scope.get("scheme", ""),
                "kdo.correlation_id": correlation_id or None,
            }
        )

        status_holder: dict[str, int] = {}

        async def _send(message):
            if message.get("type") == "http.response.start":
                status_holder["status"] = int(message.get("status", 0) or 0)
            await send(message)

        try:
            span_cm = tracer.start_as_current_span(
                f"HTTP {method}",
                context=parent_context,
                kind=_server_kind(),
                attributes=attributes,
            )
        except Exception:  # noqa: BLE001 - a broken tracer must not fail the request
            try:
                await self.app(scope, receive, send)
            finally:
                set_route_template(route_holder, scope.get("route"))
            return

        with span_cm as span:
            try:
                await self.app(scope, receive, _send)
            except Exception as exc:  # noqa: BLE001 - re-raised unchanged
                _record_error(span, exc)
                raise
            finally:
                set_route_template(route_holder, scope.get("route"))
                _finish_span(span, route_holder.get("template", ""), status_holder.get("status"))


def _default_tracer_getter():
    from services.telemetry.otel import get_tracer

    return get_tracer()


def _as_text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("latin-1")
    return str(value)


def _header(headers: dict, name: str) -> str:
    value = headers.get(name, "")
    return str(value or "")[:128]


def _server_kind():
    try:
        from opentelemetry.trace import SpanKind

        return SpanKind.SERVER
    except Exception:  # noqa: BLE001
        return None


def _record_error(span: Any, exc: BaseException) -> None:
    try:
        from opentelemetry.trace import Status, StatusCode

        span.set_attribute("error.type", type(exc).__name__[:120])
        span.set_status(Status(StatusCode.ERROR))
    except Exception:  # noqa: BLE001
        pass


def _finish_span(span: Any, template: str, status: int | None) -> None:
    try:
        method = str(span.attributes.get("http.request.method", "") or "")
        if template:
            span.update_name(f"{method} {template}"[:120])
        attributes = sanitize_attributes(
            {
                "http.route": template or None,
                "http.response.status_code": status,
            }
        )
        if attributes:
            span.set_attributes(attributes)
        if status is not None and status >= 500:
            from opentelemetry.trace import Status, StatusCode

            span.set_status(Status(StatusCode.ERROR))
    except Exception:  # noqa: BLE001
        pass
