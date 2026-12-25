"""Server-span middleware behaviour, correlation propagation and privacy.

Driven with a raw ASGI app so the test does not need FastAPI/Starlette: the
middleware contract is what is under test, not the framework.
"""

from __future__ import annotations

import pytest
from starlette.routing import Route

pytest.importorskip("opentelemetry.sdk")

from types import SimpleNamespace  # noqa: E402

from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)

from services.telemetry import otel  # noqa: E402
from services.telemetry.middleware import TelemetrySpanMiddleware  # noqa: E402
from services.telemetry.propagation import (  # noqa: E402
    current_trace_id,
    extract_context,
    inject_trace_headers,
)
from services.telemetry.sanitize import ATTRIBUTE_ALLOWLIST  # noqa: E402


class _Harness:
    def __init__(self):
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider()
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.tracer = self.provider.get_tracer("test.middleware")

    def install(self, monkeypatch):
        monkeypatch.setattr(otel, "get_tracer", lambda: self.tracer)

    @property
    def spans(self):
        return self.exporter.get_finished_spans()


def _real_route(path):
    """The router object Starlette attaches, which is the only template source."""

    async def _endpoint(request):  # pragma: no cover - never called
        return None

    return Route(path, endpoint=_endpoint)


def _make_app(*, status=200, route="/api/v1/missions/{mission_id}", raises=None, raw_route=False):
    async def app(scope, receive, send):
        if route:
            # ``raw_route`` models a future bug: a plain object carrying the raw
            # request path, with no router provenance.
            scope["route"] = (
                SimpleNamespace(path=route) if raw_route else _real_route(route)
            )
        if raises is not None:
            raise raises
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return app


async def _call(middleware, path="/api/v1/missions/abc", method="POST", headers=None):
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "scheme": "https",
        "headers": [(k.encode(), v.encode()) for k, v in (headers or {}).items()],
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await middleware(scope, receive, send)
    return sent


@pytest.mark.asyncio
async def test_span_records_route_template_and_status_only(monkeypatch):
    harness = _Harness()
    harness.install(monkeypatch)
    middleware = TelemetrySpanMiddleware(_make_app(status=503))

    sent = await _call(
        middleware,
        path="/api/v1/missions/tenant-secret-id?token=leaked#frag",
        headers={"x-correlation-id": "corr-123"},
    )

    assert sent[0]["status"] == 503
    spans = harness.spans
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "POST /api/v1/missions/{mission_id}"
    attributes = dict(span.attributes)
    # Allowlist is absolute: no key outside it can appear.
    assert set(attributes) <= ATTRIBUTE_ALLOWLIST
    assert attributes["http.route"] == "/api/v1/missions/{mission_id}"
    assert attributes["http.response.status_code"] == 503
    assert attributes["kdo.correlation_id"] == "corr-123"
    # No raw path, no query string, no tenant identifier anywhere.
    rendered = str(attributes)
    assert "tenant-secret-id" not in rendered
    assert "token" not in rendered
    assert "leaked" not in rendered


@pytest.mark.asyncio
async def test_authorization_and_cookie_headers_are_never_read(monkeypatch):
    harness = _Harness()
    harness.install(monkeypatch)
    middleware = TelemetrySpanMiddleware(_make_app())

    await _call(
        middleware,
        headers={
            "authorization": "Bearer supersecret-token-value",
            "cookie": "session=abcdef123456",
            "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        },
    )

    span = harness.spans[0]
    # The inbound traceparent IS used (that is the point of propagation)...
    assert format(span.context.trace_id, "032x") == "4bf92f3577b34da6a3ce929d0e0e4736"
    # ...but no credential material appears in the span.
    rendered = str(dict(span.attributes))
    assert "supersecret" not in rendered
    assert "abcdef123456" not in rendered


@pytest.mark.asyncio
async def test_inbound_traceparent_links_the_server_span_to_the_caller(monkeypatch):
    harness = _Harness()
    harness.install(monkeypatch)
    middleware = TelemetrySpanMiddleware(_make_app())

    await _call(
        middleware,
        headers={
            "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
            "tracestate": "vendor=value",
        },
    )

    span = harness.spans[0]
    assert format(span.context.trace_id, "032x") == "0af7651916cd43dd8448eb211c80319c"
    assert format(span.parent.span_id, "016x") == "b7ad6b7169203331"
    assert span.kind.name == "SERVER"


@pytest.mark.asyncio
async def test_outbound_headers_carry_the_active_trace(monkeypatch):
    harness = _Harness()
    harness.install(monkeypatch)
    middleware = TelemetrySpanMiddleware(_make_app())

    captured = {}

    async def app(scope, receive, send):
        captured["trace_id"] = current_trace_id()
        captured["headers"] = inject_trace_headers({"X-Correlation-ID": "corr-9"})
        await send({"type": "http.response.start", "status": 200, "headers": []})

    await _call(TelemetrySpanMiddleware(app))

    traceparent = captured["headers"]["traceparent"]
    parts = traceparent.split("-")
    assert parts[0] == "00"
    assert len(parts[1]) == 32
    assert parts[1] == captured["trace_id"]
    # Existing headers survive injection.
    assert captured["headers"]["X-Correlation-ID"] == "corr-9"


@pytest.mark.asyncio
async def test_health_and_docs_paths_are_not_spanned(monkeypatch):
    harness = _Harness()
    harness.install(monkeypatch)
    middleware = TelemetrySpanMiddleware(_make_app())

    for path in ("/health/live", "/health/ready", "/health", "/openapi.json"):
        await _call(middleware, path=path, method="GET")
    await _call(middleware, path="/api/v1/missions", method="HEAD")

    assert list(harness.spans) == []


@pytest.mark.asyncio
async def test_application_exception_is_recorded_then_re_raised(monkeypatch):
    harness = _Harness()
    harness.install(monkeypatch)
    middleware = TelemetrySpanMiddleware(_make_app(raises=RuntimeError("boom with person@example.com")))

    with pytest.raises(RuntimeError):
        await _call(middleware)

    span = harness.spans[0]
    assert span.status.status_code.name == "ERROR"
    assert dict(span.attributes)["error.type"] == "RuntimeError"
    # The exception *message* is deliberately not attached to the span.
    assert "person@example.com" not in str(dict(span.attributes))


@pytest.mark.asyncio
async def test_request_proceeds_when_no_provider_is_installed(monkeypatch):
    monkeypatch.setattr(otel, "get_tracer", lambda: None)
    middleware = TelemetrySpanMiddleware(_make_app(status=200))
    sent = await _call(middleware)
    assert sent[0]["status"] == 200


@pytest.mark.asyncio
async def test_failing_exporter_does_not_break_the_request(monkeypatch):
    class _Exploding:
        def export(self, spans):
            raise RuntimeError("collector unreachable")

        def shutdown(self):
            raise RuntimeError("collector unreachable")

        def force_flush(self, timeout_millis=30000):
            raise RuntimeError("collector unreachable")

    harness = _Harness()
    harness.provider._active_span_processor._span_processors[0].span_exporter = otel.SafeSpanExporter(
        _Exploding()
    )
    harness.install(monkeypatch)

    sent = await _call(TelemetrySpanMiddleware(_make_app(status=200)))
    assert sent[0]["status"] == 200


@pytest.mark.asyncio
async def test_non_http_scopes_pass_through_untouched(monkeypatch):
    harness = _Harness()
    harness.install(monkeypatch)
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["type"])

    middleware = TelemetrySpanMiddleware(app)
    await middleware({"type": "lifespan"}, None, None)
    await middleware({"type": "websocket", "path": "/ws"}, None, None)
    assert seen == ["lifespan", "websocket"]
    assert list(harness.spans) == []


def test_extract_context_returns_none_for_absent_headers():
    assert extract_context({}) is None
    assert extract_context({"x-correlation-id": "abc"}) is None


def test_inject_trace_headers_is_a_noop_without_active_span():
    out = inject_trace_headers({"X-Test": "1"})
    assert out == {"X-Test": "1"}



@pytest.mark.asyncio
async def test_route_template_is_published_for_sentry_even_without_a_tracer(monkeypatch):
    """Sentry-only deployments must still get a template, and only a template.

    The value is read after the middleware returns, because that is when an
    outer exception hook (Sentry's ``before_send``) reads it.
    """
    from services.telemetry.propagation import current_route_template

    monkeypatch.setattr(otel, "get_tracer", lambda: None)
    await _call(
        TelemetrySpanMiddleware(_make_app()),
        path="/api/v1/missions/msn_01HZX9K4T7Q2V8N5R3B6C1D0EF",
    )
    assert current_route_template() == "/api/v1/missions/{mission_id}"


@pytest.mark.asyncio
async def test_no_route_means_no_template(monkeypatch):
    """A 404 or a failure before routing leaves the template empty."""
    from services.telemetry.propagation import current_route_template

    monkeypatch.setattr(otel, "get_tracer", lambda: None)
    await _call(
        TelemetrySpanMiddleware(_make_app(route=None, status=404)),
        path="/api/v1/missions/msn_01HZX9K4T7Q2V8N5R3B6C1D0EF",
    )
    assert current_route_template() == ""


@pytest.mark.asyncio
async def test_raw_path_on_the_scope_cannot_become_a_template(monkeypatch):
    """Provenance guard: a non-router scope["route"] publishes nothing."""
    from services.telemetry.propagation import current_route_template

    monkeypatch.setattr(otel, "get_tracer", lambda: None)
    raw = "/api/v1/missions/msn_01HZX9K4T7Q2V8N5R3B6C1D0EF"
    await _call(
        TelemetrySpanMiddleware(_make_app(route=raw, raw_route=True)),
        path=raw,
    )
    assert current_route_template() == ""
