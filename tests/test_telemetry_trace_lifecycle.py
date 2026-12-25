"""One trace across the real execution spine, with strict privacy.

These tests assert *relationships* (trace ids and span ids) rather than span
names alone, and they use in-memory exporters so nothing leaves the process and
no provider is called. They also pin the two behaviours this change exists to
guarantee:

* W3C trace context (only) crosses the scheduler -> Director HTTP boundary, the
  Director -> KCPG HTTP boundary and the persisted event-bus carrier;
* a proprietary/broken tracer cannot change a wave result or hide a business
  exception.
"""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace

import pytest

pytest.importorskip("opentelemetry.sdk")

from opentelemetry import baggage, context as otel_context  # noqa: E402
from opentelemetry import trace as otel_trace  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.sampling import (  # noqa: E402
    ParentBased,
    TraceIdRatioBased,
)
from opentelemetry.trace import (  # noqa: E402
    NonRecordingSpan,
    SpanContext,
    TraceFlags,
    set_span_in_context,
)
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)
from starlette.routing import Route  # noqa: E402

from core import event_bus as event_bus_module  # noqa: E402
from core.event_bus import EventBus  # noqa: E402
from core.events import DomainEvent, EventMetadata, EventType  # noqa: E402
from services.director.orchestration import worker_loop  # noqa: E402
from services.director.orchestration.contracts import (  # noqa: E402
    AdapterRegistry,
    EngineContribution,
    MissionTaskContext,
)
from services.director.orchestration.worker_loop import run_spawned_wave  # noqa: E402
from services.director_workload_identity_client import DirectorWorkloadClient  # noqa: E402
from services.telemetry import otel  # noqa: E402
from services.telemetry import tracing  # noqa: E402
from services.telemetry.middleware import TelemetrySpanMiddleware  # noqa: E402
from services.telemetry.propagation import (  # noqa: E402
    context_from_span_ids,
    extract_context,
    inject_trace_headers,
)
from services.telemetry.tracing import boundary_span  # noqa: E402

TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


class _Harness:
    def __init__(self, sampler=None) -> None:
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider() if sampler is None else TracerProvider(sampler=sampler)
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.tracer = self.provider.get_tracer("kdo.test.boundary")

    def install(self, monkeypatch) -> "_Harness":
        monkeypatch.setattr(tracing, "get_tracer", lambda: self.tracer)
        monkeypatch.setattr(otel, "get_tracer", lambda: self.tracer)
        return self

    @property
    def spans(self):
        return self.exporter.get_finished_spans()

    def by_name(self, name: str):
        matches = [span for span in self.spans if span.name == name]
        assert matches, f"no span named {name!r}: {[s.name for s in self.spans]}"
        return matches


def _hex(value: int, width: int) -> str:
    return format(value, f"0{width}x")


def _real_route(path: str) -> Route:
    async def _endpoint(request):  # pragma: no cover - never called
        return None

    return Route(path, endpoint=_endpoint)


async def _call_asgi(app, *, path="/director/missions/task-1/orchestration/worker-wave",
                     method="POST", headers=None):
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

    await app(scope, receive, send)
    return sent


# ── fake runtime: real AdapterRegistry, one real adapter, fake store ──────────


class _FakeStore:
    def __init__(self, replay: bool = False) -> None:
        self.replay = replay
        self.finishes: list[dict] = []
        self.finalized = None

    async def admit_worker_wave(self, **kwargs):
        return {
            "wave_id": "wave-1",
            "status": "completed" if self.replay else "admitted",
            "replayed": self.replay,
        }

    async def find_worker_wave_by_idempotency_key(self, **kwargs):
        return {"wave_id": "wave-1"} if self.replay else None

    async def get_worker_wave(self, **kwargs):
        return None

    async def claim_worker_wave_agent(self, **kwargs):
        return {"claimed": True, "status": "dispatching"}

    async def finish_worker_wave_agent(self, *, agent_id, status, result_summary=None,
                                       stop_reason=None, **kwargs):
        self.finishes.append({"agent_id": agent_id, "status": status,
                              "result_summary": dict(result_summary or {})})
        return {"updated": True, "status": status}

    async def finalize_worker_wave(self, *, result_summary=None, **kwargs):
        self.finalized = dict(result_summary or {})
        statuses = [item["status"] for item in self.finishes]
        if "outcome_unknown" in statuses:
            return {"status": "needs_reconciliation"}
        if statuses and all(item == "completed" for item in statuses):
            return {"status": "completed"}
        return {"status": "partial"}


class _FakeRuntime:
    def __init__(self, *, adapter_registry=None, replay: bool = False) -> None:
        self.store = _FakeStore(replay=replay)
        self.adapters = adapter_registry
        self.invocations: list[dict] = []
        self.statuses = {"agent-a": "spawned"}

    @staticmethod
    def _bounded_input_mapping(values):
        return dict(values or {})

    async def ensure_task_dependencies_ready(self, *, mission_id, workspace_id, task_id):
        return None

    async def load_snapshot(self, *, mission_id, workspace_id):
        return SimpleNamespace(
            state_snapshot={"agents": {
                "agent-a": {
                    "status": "spawned",
                    "task_id": "task-a",
                    "engine_id": "content_drafting",
                    "capability": "content.draft_text",
                    "estimated_tokens": 1000,
                }
            }},
            task_ids=["task-a"],
            version=1,
        )

    async def update_agent_status(self, **kwargs):
        return await self.load_snapshot(mission_id=kwargs["mission_id"],
                                        workspace_id=kwargs["workspace_id"])

    async def execute_agent(self, **kwargs):
        self.invocations.append(kwargs)
        self.statuses["agent-a"] = "running"
        if self.adapters is None:  # pragma: no cover - defensive
            raise AssertionError("adapter registry missing")
        task_context = MissionTaskContext(
            task_id=kwargs["idempotency_prefix"],
            mission_id=kwargs["mission_id"],
            workspace_id=kwargs["workspace_id"],
            capability="content.draft_text",
            objective=kwargs["objective"],
            correlation_id=kwargs["correlation_id"],
            timeout_seconds=kwargs["timeout_seconds"],
        )
        return await self.adapters.invoke("content_drafting", task_context)


class _FakeAdapter:
    engine_id = "content_drafting"
    capabilities = frozenset({"content.draft_text"})
    max_concurrency = 1
    timeout_seconds = 5.0

    async def invoke(self, task_context: MissionTaskContext) -> EngineContribution:
        return EngineContribution(
            engine_id=self.engine_id,
            capability=task_context.capability,
            task_id=task_context.task_id,
            mission_id=task_context.mission_id,
            workspace_id=task_context.workspace_id,
            status="completed",
            summary="draft ready",
            confidence=0.8,
        )


def _registry_with_one_adapter() -> AdapterRegistry:
    registry = AdapterRegistry()
    registry.register(_FakeAdapter())
    return registry


async def _run_wave(runtime, *, timeout_seconds=30.0):
    return await run_spawned_wave(
        runtime,
        mission_id="mission-trace",
        workspace_id="workspace-trace",
        agent_ids=["agent-a"],
        objectives={"agent-a": "draft a post"},
        idempotency_prefix="worker-mission-trace",
        correlation_id="correlation-trace",
        timeout_seconds=timeout_seconds,
    )


# ── propagation privacy ──────────────────────────────────────────────────────


def test_sensitive_baggage_is_never_injected(monkeypatch):
    harness = _Harness().install(monkeypatch)
    token = otel_context.attach(
        baggage.set_baggage("secret_user_email", "a@b.com")
    )
    try:
        with boundary_span("test.parent", boundary="test"):
            headers = inject_trace_headers({"X-Test": "1"})
    finally:
        otel_context.detach(token)

    assert headers["X-Test"] == "1"
    assert "traceparent" in headers
    assert "baggage" not in headers
    assert "secret_user_email" not in str(headers)


def test_inbound_baggage_is_ignored_and_trace_context_still_extracted():
    extracted = extract_context({"traceparent": TRACEPARENT,
                                 "baggage": "secret_user_email=a%40b.com"})
    assert extracted is not None
    assert not (baggage.get_all(context=extracted) or {})
    from opentelemetry import trace

    span = trace.get_current_span(extracted)
    assert _hex(span.get_span_context().trace_id, 32) == "0af7651916cd43dd8448eb211c80319c"


def test_missing_or_invalid_traceparent_never_raises(monkeypatch):
    assert extract_context({}) is None
    assert extract_context({"traceparent": "not-a-traceparent"}) is not None
    assert inject_trace_headers({}) == {}


# ── scheduler -> Director HTTP boundary ──────────────────────────────────────


def _workload_client() -> DirectorWorkloadClient:
    # A throwaway Ed25519 key is only used to satisfy the client's config check;
    # `_post` never signs (DPoP signing lives in `dispatch_mission`).
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, NoEncryption

    key = Ed25519PrivateKey.generate()
    encoded = base64.b64encode(
        key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    ).decode()
    return DirectorWorkloadClient(
        origin="https://kdo.example.test",
        workspace_id="workspace-trace",
        agent_id="director",
        private_key_b64=encoded,
    )


def test_scheduler_dispatch_span_emits_traceparent_on_the_outbound_post(monkeypatch):
    harness = _Harness().install(monkeypatch)
    import services.director_workload_identity_client as client_module

    captured: dict[str, str] = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, _n=-1):
            return b"{}"

    def fake_urlopen(request, timeout=None):
        captured.update({k.lower(): v for k, v in request.header_items()})
        return _Response()

    monkeypatch.setattr(client_module, "urlopen", fake_urlopen)
    client = _workload_client()

    with boundary_span("scheduler.mission_dispatch",
                       boundary="scheduler.dispatch") as dispatch_span:
        client._post("/missions/mission-trace/orchestration/worker-wave", {"a": 1})

    assert "traceparent" in captured
    assert "baggage" not in captured
    trace_id, parent_span_id = captured["traceparent"].split("-")[1:3]
    assert trace_id == dispatch_span.trace_id
    assert parent_span_id == dispatch_span.span_id
    assert harness.by_name("scheduler.mission_dispatch")


@pytest.mark.asyncio
async def test_one_trace_links_scheduler_director_wave_agent_adapter_persist(monkeypatch):
    harness = _Harness().install(monkeypatch)
    registry = _registry_with_one_adapter()
    runtime = _FakeRuntime(adapter_registry=registry)

    # Scheduler side (a separate process in production).
    with boundary_span("scheduler.mission_dispatch",
                       boundary="scheduler.dispatch") as dispatch_span:
        outbound = inject_trace_headers({"Content-Type": "application/json"})
    scheduler_trace = dispatch_span.trace_id
    scheduler_span = dispatch_span.span_id
    assert scheduler_trace and scheduler_span

    # Director side: the real middleware extracts the inbound context, then the
    # real wave executor runs inside the request.
    async def app(scope, receive, send):
        scope["route"] = _real_route("/missions/{mission_id}/orchestration/worker-wave")
        result = await _run_wave(runtime)
        assert result["status"] == "completed"
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    await _call_asgi(TelemetrySpanMiddleware(app), headers=outbound)

    spans = {span.name: span for span in harness.spans}
    server = spans["POST /missions/{mission_id}/orchestration/worker-wave"]
    wave = spans["director.wave"]
    agent = spans["director.agent.execute"]
    adapter = spans["director.adapter.invoke"]
    persist = spans["director.outcome.persist"]

    # Same trace, all the way down.
    for span in (server, wave, agent, adapter, persist):
        assert _hex(span.context.trace_id, 32) == scheduler_trace

    # Parent/child by span id, not by name.
    assert _hex(server.parent.span_id, 16) == scheduler_span
    assert _hex(wave.parent.span_id, 16) == _hex(server.context.span_id, 16)
    assert _hex(agent.parent.span_id, 16) == _hex(wave.context.span_id, 16)
    assert _hex(adapter.parent.span_id, 16) == _hex(agent.context.span_id, 16)
    # The durable write happens after the agent span closes, so it is a wave
    # child, not an agent child. Asserted explicitly rather than faked.
    assert _hex(persist.parent.span_id, 16) == _hex(wave.context.span_id, 16)

    # Bounded, non-identifying attributes only.
    assert adapter.attributes["kdo.engine_id"] == "content_drafting"
    assert adapter.attributes["kdo.capability"] == "content.draft_text"
    assert adapter.attributes["kdo.outcome"] == "completed"
    forbidden = ("mission", "workspace", "task_id", "objective", "prompt", "content")
    for span in harness.spans:
        for key in span.attributes or {}:
            assert not any(part in key.lower() for part in forbidden), key
    assert len(runtime.invocations) == 1


@pytest.mark.asyncio
async def test_missing_traceparent_starts_a_new_trace(monkeypatch):
    harness = _Harness().install(monkeypatch)
    runtime = _FakeRuntime(adapter_registry=_registry_with_one_adapter())

    async def app(scope, receive, send):
        scope["route"] = _real_route("/missions/{mission_id}/orchestration/worker-wave")
        await _run_wave(runtime)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    await _call_asgi(TelemetrySpanMiddleware(app))
    server = harness.by_name("POST /missions/{mission_id}/orchestration/worker-wave")[0]
    assert server.parent is None
    wave = harness.by_name("director.wave")[0]
    assert _hex(wave.parent.span_id, 16) == _hex(server.context.span_id, 16)


# ── failure and replay paths ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_timeout_is_outcome_unknown_with_no_exception_message(monkeypatch):
    harness = _Harness().install(monkeypatch)
    monkeypatch.setattr(worker_loop, "EXECUTION_GUARD_GRACE_SECONDS", 0.05)
    runtime = _FakeRuntime(adapter_registry=None)
    never = asyncio.Event()

    async def hanging_execute(**kwargs):
        await never.wait()

    runtime.execute_agent = hanging_execute

    result = await asyncio.wait_for(_run_wave(runtime, timeout_seconds=0.05), timeout=5)

    assert result["status"] == "needs_reconciliation"
    wave = harness.by_name("director.wave")[0]
    agent = harness.by_name("director.agent.execute")[0]
    assert wave.attributes["kdo.outcome"] == "outcome_unknown"
    assert agent.attributes["kdo.outcome"] == "timeout"
    assert agent.status.status_code.name == "ERROR"
    exported = str([dict(span.attributes or {}) for span in harness.spans])
    # The class name is a bounded code; the message is never exported, and no
    # exception event is recorded (record_exception=False).
    assert agent.attributes["kdo.reason_code"] == "TimeoutError"
    assert "adapter_timeout:" not in exported
    assert all(not span.events for span in harness.spans)
    assert "exception.message" not in exported


@pytest.mark.asyncio
async def test_replay_yields_one_wave_span_and_no_agent_execution(monkeypatch):
    harness = _Harness().install(monkeypatch)
    runtime = _FakeRuntime(adapter_registry=_registry_with_one_adapter(), replay=True)

    result = await _run_wave(runtime)

    assert result["replayed"] is True
    assert runtime.invocations == []
    assert len(harness.by_name("director.wave")) == 1
    assert not [s for s in harness.spans if s.name == "director.agent.execute"]


@pytest.mark.asyncio
async def test_broken_tracer_cannot_change_the_wave_result(monkeypatch):
    class _BrokenTracer:
        def start_as_current_span(self, *args, **kwargs):
            raise RuntimeError("tracer exploded")

    monkeypatch.setattr(tracing, "get_tracer", lambda: _BrokenTracer())
    runtime = _FakeRuntime(adapter_registry=_registry_with_one_adapter())

    result = await _run_wave(runtime)

    assert result["status"] == "completed"
    assert len(runtime.invocations) == 1


def test_broken_tracer_does_not_mask_a_business_exception(monkeypatch):
    class _BrokenTracer:
        def start_as_current_span(self, *args, **kwargs):
            raise RuntimeError("tracer exploded")

    monkeypatch.setattr(tracing, "get_tracer", lambda: _BrokenTracer())

    with pytest.raises(ValueError, match="business failure"):
        with boundary_span("test.broken", boundary="test"):
            raise ValueError("business failure")


@pytest.mark.asyncio
async def test_kcpg_bridge_injects_trace_context_on_the_outbound_event(monkeypatch):
    import httpx

    from services.kcpg_event_bridge import KCPGEventBridge

    harness = _Harness().install(monkeypatch)
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(202, json={"ok": True})

    bridge = KCPGEventBridge(event_bus=SimpleNamespace())
    bridge.url = "https://kcpg.example.test/internal/events"
    bridge.token = "test-token"
    bridge.signing_secret = "test-secret"
    bridge._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    event_data = {
        "event_id": "evt-1",
        "event_name": "mission.completed",
        "payload": {"workspace_id": "workspace-trace", "correlation_id": "correlation-trace"},
    }
    try:
        with boundary_span("test.publisher", boundary="test") as publisher:
            await bridge._on_event(event_data)
    finally:
        await bridge._client.aclose()

    assert captured["traceparent"].split("-")[1] == publisher.trace_id
    assert "baggage" not in captured
    publish = harness.by_name("kcpg.event.publish")[0]
    assert _hex(publish.parent.span_id, 16) == publisher.span_id
    assert publish.attributes["kdo.outcome"] == "ok"
    # The signature header is still present: propagation does not replace auth.
    assert "x-kcpg-event-signature" in captured


# ── persisted carrier (event bus) ────────────────────────────────────────────


def test_context_from_span_ids_rejects_invalid_values():
    assert context_from_span_ids(0, 0) is None
    assert context_from_span_ids("nope", "nope") is None
    assert context_from_span_ids(None, None) is None
    assert context_from_span_ids(1, 1) is not None


def _parent_context(trace_byte: int, span_byte: int, flags: int):
    """A remote parent with an explicit sampling decision and no recording."""
    span_context = SpanContext(
        trace_id=trace_byte,
        span_id=span_byte,
        is_remote=True,
        trace_flags=TraceFlags(flags),
    )
    return set_span_in_context(NonRecordingSpan(span_context))


TRACE_BYTE = 0x0AF7651916CD43DD8448EB211C80319C
SPAN_BYTE = 0x00B7AD6B71692033


def test_context_from_span_ids_defaults_to_unsampled():
    sampled_parent = otel_trace.get_current_span(
        context_from_span_ids(TRACE_BYTE, SPAN_BYTE, 1)
    ).get_span_context()
    assert sampled_parent.trace_id == TRACE_BYTE
    assert sampled_parent.trace_flags.sampled

    for flags in (None, "", "zz", 999, True, object()):
        parent = otel_trace.get_current_span(
            context_from_span_ids(TRACE_BYTE, SPAN_BYTE, flags)
        ).get_span_context()
        assert parent.trace_id == TRACE_BYTE, flags
        assert not parent.trace_flags.sampled, flags

    # Hex ids are accepted too: the carrier may hold the W3C string form.
    from_hex = otel_trace.get_current_span(
        context_from_span_ids(format(TRACE_BYTE, "032x"), format(SPAN_BYTE, "016x"), "01")
    ).get_span_context()
    assert from_hex.trace_id == TRACE_BYTE
    assert from_hex.trace_flags.sampled


@pytest.mark.asyncio
async def test_event_bus_persists_flags_from_a_non_recording_parent(monkeypatch):
    """A valid but non-recording span must still be carried across the queue."""
    bus = EventBus(enable_tracing=True)

    token = otel_context.attach(_parent_context(TRACE_BYTE, SPAN_BYTE, flags=0))
    try:
        current = otel_trace.get_current_span()
        # The reviewer's premise: the span is valid but not recording.
        assert current.get_span_context().is_valid
        assert not current.is_recording()
        event = await bus.publish(
            event=EventType.WORKER_ERROR, payload={"note": "x"}, source="test"
        )
    finally:
        otel_context.detach(token)

    assert event.metadata.trace_id == TRACE_BYTE
    assert event.metadata.span_id == SPAN_BYTE
    assert event.metadata.trace_flags == 0
    assert event.to_dict()["metadata"]["trace_flags"] == 0


@pytest.mark.asyncio
async def test_sampled_queue_parent_is_sampled_at_dispatch(monkeypatch):
    # Root spans are never sampled, so only an inherited sampled decision can
    # produce an exported span.
    strict = _Harness(sampler=ParentBased(TraceIdRatioBased(0.0)))
    monkeypatch.setattr(event_bus_module, "tracer", strict.tracer)

    bus = EventBus(enable_tracing=True)
    token = otel_context.attach(_parent_context(TRACE_BYTE, SPAN_BYTE, flags=TraceFlags.SAMPLED))
    try:
        event = await bus.publish(
            event=EventType.WORKER_ERROR, payload={"note": "x"}, source="test"
        )
    finally:
        otel_context.detach(token)

    await bus._dispatch_event(event)

    dispatch = strict.by_name("eventbus.dispatch")[0]
    assert dispatch.context.trace_id == TRACE_BYTE
    assert dispatch.parent.span_id == SPAN_BYTE
    assert dispatch.context.trace_flags.sampled


@pytest.mark.asyncio
async def test_unsampled_queue_parent_is_never_promoted_at_dispatch(monkeypatch):
    strict = _Harness(sampler=ParentBased(TraceIdRatioBased(0.0)))
    monkeypatch.setattr(event_bus_module, "tracer", strict.tracer)

    delivered: list[EventType] = []

    async def handler(event):
        delivered.append(event.event_type)

    bus = EventBus(enable_tracing=True)
    bus.subscribe(EventType.WORKER_ERROR, handler)

    token = otel_context.attach(_parent_context(TRACE_BYTE, SPAN_BYTE, flags=0))
    try:
        event = await bus.publish(
            event=EventType.WORKER_ERROR, payload={"note": "x"}, source="test"
        )
    finally:
        otel_context.detach(token)

    await bus._dispatch_event(event)

    # The trace is still joined (same trace id, correct parent) but nothing is
    # exported: the parent's unsampled decision wins.
    assert not strict.spans
    assert delivered == [EventType.WORKER_ERROR]
    rehydrated = otel_trace.get_current_span(
        context_from_span_ids(
            event.metadata.trace_id, event.metadata.span_id, event.metadata.trace_flags
        )
    ).get_span_context()
    assert rehydrated.trace_id == TRACE_BYTE
    assert not rehydrated.trace_flags.sampled


@pytest.mark.asyncio
async def test_legacy_carrier_without_flags_is_treated_as_unsampled(monkeypatch):
    """Events persisted before flags existed must not be promoted."""
    strict = _Harness(sampler=ParentBased(TraceIdRatioBased(0.0)))
    monkeypatch.setattr(event_bus_module, "tracer", strict.tracer)

    bus = EventBus(enable_tracing=True)
    event = DomainEvent(event_type=EventType.WORKER_ERROR, payload={"note": "x"})
    event.metadata = EventMetadata(
        source_engine="test", trace_id=TRACE_BYTE, span_id=SPAN_BYTE
    )

    await bus._dispatch_event(event)

    assert event.metadata.trace_flags is None
    assert not strict.spans


@pytest.mark.asyncio
async def test_event_bus_dispatch_joins_the_publisher_trace(monkeypatch):
    harness = _Harness()
    monkeypatch.setattr(event_bus_module, "tracer", harness.tracer)

    publisher = harness.tracer.start_span("publisher")
    publisher_ctx = publisher.get_span_context()
    publisher.end()

    bus = EventBus()
    event = DomainEvent(event_type=EventType.WORKER_ERROR, payload={"note": "x"})
    event.metadata = EventMetadata(
        source_engine="test",
        trace_id=publisher_ctx.trace_id,
        span_id=publisher_ctx.span_id,
        trace_flags=int(publisher_ctx.trace_flags),
    )

    await bus._dispatch_event(event)

    dispatch = harness.by_name("eventbus.dispatch")[0]
    assert _hex(dispatch.context.trace_id, 32) == _hex(publisher_ctx.trace_id, 32)
    assert _hex(dispatch.parent.span_id, 16) == _hex(publisher_ctx.span_id, 16)


@pytest.mark.asyncio
async def test_event_bus_without_carrier_starts_a_new_trace(monkeypatch):
    harness = _Harness()
    monkeypatch.setattr(event_bus_module, "tracer", harness.tracer)

    bus = EventBus()
    event = DomainEvent(event_type=EventType.WORKER_ERROR, payload={"note": "x"})
    event.metadata = EventMetadata(source_engine="test")

    await bus._dispatch_event(event)

    dispatch = harness.by_name("eventbus.dispatch")[0]
    assert dispatch.parent is None


@pytest.mark.asyncio
async def test_event_bus_still_delivers_when_tracing_is_importable(monkeypatch):
    """Regression: the dispatch span used an async-only context manager.

    `start_as_current_span` is sync-only, so the old `async with` raised
    TypeError, `_dispatch_loop` swallowed it as a generic error, and the event
    was never delivered.
    """
    harness = _Harness()
    monkeypatch.setattr(event_bus_module, "tracer", harness.tracer)

    delivered: list[EventType] = []

    async def handler(event):
        delivered.append(event.event_type)

    bus = EventBus()
    bus.subscribe(EventType.WORKER_ERROR, handler)
    event = DomainEvent(event_type=EventType.WORKER_ERROR, payload={"note": "x"})

    await bus._dispatch_event(event)

    assert delivered == [EventType.WORKER_ERROR]
    assert harness.by_name("eventbus.dispatch")
