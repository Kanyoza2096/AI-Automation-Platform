# Distributed tracing across the KDO execution spine

Status: **Phase 1 implemented**. Phases 2-5 are proposals with acceptance
criteria, not claims.

This document is grounded in the code in this repository. Every "before" claim
below names the file and line it was read from. Nothing here asserts that a
trace has been observed in a live backend; see [§9](#9-what-this-change-does-not-prove).

Related: [`docs/OBSERVABILITY_EXTERNAL_EXPORT.md`](OBSERVABILITY_EXTERNAL_EXPORT.md)
(the export pipeline) and [`docs/VERIFIER_IN_PROCESS_TOPOLOGY.md`](VERIFIER_IN_PROCESS_TOPOLOGY.md)
(process layout).

---

## 1. The real execution spine

Derived from code, not from service names. The web process is the only Render
service; `services/kdo_process_launcher.py` starts `gunicorn main:app` for
`web` and a separate engineering worker process that is **not** on this path.

```
inbox request row
  └─ services/director/scheduled_mission_processor.py
       ScheduledMissionProposalProcessor._dispatch_admitted_mission (l.624)
         policy re-check -> durable proposal -> admission (planned task rows)
         manager.ensure_session()                       (signed, in-process)
         manager.client.dispatch_mission(**kwargs)      l.842
           └─ services/director_workload_identity_client.py::_post (l.414)
                urllib POST {transport_origin}/missions/{id}/orchestration/worker-wave
                headers: Bearer session token + DPoP proof (+ W3C trace ctx, Phase 1)
  └─ services/director/api.py  POST /missions/{id}/orchestration/worker-wave (l.4710)
       TelemetrySpanMiddleware  (outermost, main.py l.386-388)  -> 1 HTTP SERVER span
       run_coordinated_wave (orchestration/colony.py l.746)
         colony allocation -> durable claims -> blackboard context
         run_spawned_wave (orchestration/worker_loop.py l.78)
           per-mission asyncio.Lock -> _run_wave_locked (l.397)
             asyncio.gather(execute(agent_id))  (or skill dependency groups)
               runtime.execute_agent (orchestration/runtime.py l.1374)
                 AdapterRegistry.invoke (orchestration/contracts.py l.436)
                   native adapter -> provider client (ai/*, requests/httpx)
               store.finish_worker_wave_agent            (durable outcome)
             store.finalize_worker_wave                  (wave receipt)
         colony.publish (blackboard rows, migration 234)
```

Fan-out and side channels:

- `core/unified_bus.py` — in-process asyncio queues, workspace-scoped.
- `core/event_bus.py` — legacy bus, bridged; also in-process asyncio queues.
- `services/kcpg_event_bridge.py` — real outbound HTTP to the KCPG gateway
  (`httpx.AsyncClient.post`, l.183) for every bridged event with a workspace.

Everything above is a **single process** except the scheduler→Director call and
the Director→KCPG call. There is no message broker in this repository, so
"queue boundary" means an `asyncio.Queue` plus, for dispatch, a durable database
row that a later process re-reads.

---

## 2. Boundary matrix

| # | Boundary | Carrier | Before | Phase 1 |
| --- | --- | --- | --- | --- |
| B1 | Inbound HTTP (any route) | `traceparent`/`tracestate` headers | extracted, 1 server span; **default propagator also read/wrote `baggage`** | trace-context-only extract; baggage ignored |
| B2 | Scheduler → Director dispatch | outbound HTTP headers | **not injected** — Director always started a new trace | `scheduler.mission_dispatch` span + `traceparent` injected |
| B3 | Director orchestration wave | in-process | no span | `director.wave` child span |
| B4 | Agent execution | in-process | no span | `director.agent.execute` child span |
| B5 | Native adapter call | in-process | no span | `director.adapter.invoke` child span (engine id + capability only) |
| B6 | Durable outcome write | Postgres | no span | `director.outcome.persist` child span |
| B7 | Event bus dispatch | `EventMetadata.trace_id/span_id/trace_flags` | `eventbus.dispatch` span **started unparented**, and ids were only stored for a *recording* span | parent rehydrated from the stored ids **with the original flags**; valid non-recording contexts are carried |
| B8 | Director → KCPG event ingress | outbound HTTP headers | **not injected**, no span | `kcpg.event.publish` span + `traceparent` injected |
| B9 | Provider/model HTTP (`ai/*`, `services/ai_provider`) | outbound HTTP headers | not propagated | **gap G4** |
| B10 | Unified bus | in-process | no trace carrier at all | **gap G2** |
| B11 | Colony blackboard / durable claims | Postgres rows | no trace column | **gap G3** |
| B12 | `outcome_unknown` reconciliation | Postgres + operator route | no span | **gap G6** |
| B13 | Background schedulers started in `main.lifespan` | asyncio tasks | no span | **gap G7** |

---

## 3. What was real, what was merely imported

Tracers exist in five modules. Only one of them ever started a span:

| Module | Tracer | Span created? |
| --- | --- | --- |
| `core/event_bus.py` | `kanyoza.eventbus` | yes — `eventbus.dispatch` |
| `services/director/core.py` | `kanyoza.director` | **no** (`tracer` exported, never used) |
| `services/director/api.py` | `kanyoza.director` | **no** |
| `services/director/utils.py` | `kanyoza.director` | **no** |
| `services/director/models.py` | `kanyoza.director` | **no** |

Before PR #941 there was also no provider, so every span was non-recording. PR
#941 installed the provider, so the single `eventbus.dispatch` span became real
— but unparented, and the Director mission path still produced exactly one
server span per HTTP request and nothing else.

Conclusion: the Director had **trace imports without trace coverage**. This is
why the change adds spans at boundaries rather than touching those imports.

### 3.1 The one real span was broken

`core/event_bus.py::_dispatch_event` opened its span with
`async with tracer.start_as_current_span(...)`. In the installed OpenTelemetry
release the returned context manager is **sync only** (`_AgnosticContextManager`
exposes `__enter__`/`__exit__`, no `__aenter__`). So whenever `HAS_TRACING` was
true — i.e. whenever `opentelemetry-api` is importable, which it is in every
deployment — `_dispatch_event` raised
`TypeError: '_AgnosticContextManager' object does not support the asynchronous
context manager protocol`.

`_dispatch_loop` catches that with a generic `except Exception` and logs
`Dispatch loop error`, then calls `task_done()`. Net effect: on the legacy bus,
with tracing importable, **every event dispatch was dropped and reported as a
generic loop error**. The unified bus is authoritative in production, so the
blast radius is legacy/unit contexts, but the bug is real and was reproduced by
`tests/test_telemetry_trace_lifecycle.py` while this change was written.

Phase 1 fixes it by using the sync context manager (required anyway to pass the
rehydrated parent), and pins delivery with a subscriber assertion.

---

## 4. Privacy finding: default baggage propagation

The original `extract_context`/`inject_trace_headers` used
`opentelemetry.propagate` defaults, which are `tracecontext,baggage`. A probe in
this environment showed injection producing
`{"baggage": "secret_user_email=a%40b.com"}` for a baggage value set by any
caller in the process, and extraction returning the inbound `baggage` dict.

Consequences if left alone:

- any code (or SDK) that calls `baggage.set_baggage(...)` would ship that value
  to the OTLP backend and to the next HTTP hop, bypassing
  `services/telemetry/sanitize.py` entirely;
- an inbound `baggage` header from a caller we do not control would be echoed
  onward.

Nothing in this repository currently sets baggage, so this was a latent leak,
not an active one. Phase 1 removes it: propagation is now
`TraceContextTextMapPropagator` only, in both directions. Pinned by
`tests/test_telemetry_trace_lifecycle.py`.

---

## 5. Gap map

| ID | Gap | Why it matters | Severity |
| --- | --- | --- | --- |
| G1 | Provider/model HTTP calls do not carry `traceparent` | A trace stops at the adapter; you cannot see which provider attempt was slow | high |
| G2 | Unified bus has no trace carrier | Event-driven work cannot be linked to the mission that caused it | high |
| G13 | Durable `EventStoreEntry` rows carry no `trace_flags` | A restart-replayed event joins the trace as unsampled, so its spans are not exported | low |
| G3 | Colony blackboard / claim rows have no trace column | A resumed/replayed wave cannot be attached to the original trace | medium |
| G4 | Provider client fan-out is per-client (`requests`, `httpx`, raw) | No single choke point; needs a shared header hook | medium |
| G5 | `services/director/{core,api,utils,models}.py` tracers are unused | Misleading: grepping `tracer` suggests coverage that does not exist | low (documented here) |
| G6 | `outcome_unknown` reconciliation has no span | The highest-risk state change is invisible in traces | high |
| G7 | `main.lifespan` background schedulers create no spans | Periodic work is invisible; only HTTP is covered | medium |
| G8 | No span links for replays | A replay/receipt path reuses a wave id; a link (not a child) is the correct shape | medium |
| G9 | `websocket`/`lifespan` scopes untraced | Pre-existing; bounded value | low |
| G10 | Sampling is head-based at 0.1 | 90% of mission traces are invisible; unchanged on purpose | accepted |
| G11 | No trace id in Director evidence/log lines on the mission path | Log↔trace correlation needs a log field, not a span attribute | medium |
| G12 | Verifier runs in-process but has no spans | Review latency is invisible | medium |

Gaps G3 and G8 need a schema/durable-carrier decision, so they are deliberately
not attempted here.

---

## 6. Phase 1 — implemented

Scope: **one trace across the highest-value real path**, scheduler dispatch →
Director HTTP → wave → agent → adapter → outcome persistence, plus the two real
outbound HTTP call sites and the event-bus carrier that already existed.

Added:

- `services/telemetry/tracing.py` — `boundary_span()` / `SpanHandle`. Total
  functions: no SDK, no provider or a broken tracer degrades to a no-op. The SDK
  is told **not** to record exceptions (`record_exception=False`,
  `set_status_on_exception=False`); the span instead gets `kdo.outcome` and a
  class-name-only `kdo.reason_code`, so an exception message can never be
  exported.
- `services/telemetry/propagation.py` — trace-context-only extract/inject and
  `context_from_span_ids()` to rehydrate a persisted parent.
- `services/telemetry/sanitize.py` — `kdo.engine_id`, `kdo.capability` added to
  the allowlist, gated by `is_safe_machine_code()` (a bounded code shape with no
  spaces/colons/hyphens), so a composed string such as
  `adapter_timeout:<engine>:<task_id>` is dropped instead of exported.

Instrumented:

- `services/director/scheduled_mission_processor.py` — `scheduler.mission_dispatch`.
- `services/director_workload_identity_client.py::_post` — injects `traceparent`.
- `services/director/orchestration/worker_loop.py` — `director.wave`,
  `director.agent.execute`, `director.outcome.persist`.
- `services/director/orchestration/contracts.py::AdapterRegistry.invoke` —
  `director.adapter.invoke`.
- `services/kcpg_event_bridge.py::_on_event` — `kcpg.event.publish` + injection.
- `core/event_bus.py` — `publish` stores the publisher's `trace_id`, `span_id`
  **and `trace_flags`** for any *valid* `SpanContext` (recording or not), and
  `_dispatch_event` rehydrates that parent so `eventbus.dispatch` joins the
  publisher's trace **with its original sampling decision**.

Shape of one trace (attributes in brackets):

```
scheduler.mission_dispatch            [kdo.boundary=scheduler.dispatch, kdo.correlation_id]
└─ POST /missions/{mission_id}/orchestration/worker-wave        (HTTP SERVER span)
   └─ director.wave                   [kdo.boundary=orchestration.wave]
      ├─ director.agent.execute       [kdo.boundary=orchestration.agent]
      │  └─ director.adapter.invoke   [kdo.engine_id, kdo.capability]
      └─ director.outcome.persist     [kdo.boundary=persistence.outcome]
```

`director.outcome.persist` is a **wave** child, not an agent child: the durable
write happens after `execute()` returns and the agent span has already closed.
Nesting it under the agent would require extending the agent span across the
rest of `execute()`, which is a larger refactor; the honest shape is recorded
here and asserted by the test.

Sampling is unchanged: `ParentBased(TraceIdRatioBased(0.1))` in
`services/telemetry/otel.py` l.182. `ParentBased` is what makes the cross-process
link work — a sampled scheduler span yields a sampled Director span. No ratio,
env var, exporter, endpoint or deploy setting is changed.

Not touched: publishing authority, Action Kernel, DecisionGate, approval policy,
mission admission, scheduling semantics, retry semantics, migrations, database
rows, credentials, Render configuration.

### 6.1 Attribute contract

Only these keys can be produced by the new spans, and each is bounded:

| Key | Source | Cardinality |
| --- | --- | --- |
| `kdo.boundary` | fixed literal per call site (`orchestration.wave`, `adapter.invoke`, …) | ~6 values |
| `kdo.component` | fixed literal (`director`, `scheduler`, `engine`, `bridge`) | 4 values |
| `kdo.outcome` | mapped status vocabulary (`completed`, `partial`, `failed`, `timeout`, `cancelled`, `outcome_unknown`, `ok`, `unknown`) | ~9 values |
| `kdo.reason_code` | exception **class name** only | small |
| `kdo.engine_id` | registered engine id | small |
| `kdo.capability` | declared capability name | small |
| `kdo.correlation_id` | existing platform correlation id | high — see below |
| `kdo.duration_ms` | measured locally | numeric |

`kdo.correlation_id` is deliberately kept: the existing HTTP server span already
exports it, and the audit requirement is to reuse the existing correlation
identity rather than invent a second one. It is a request/attempt correlation
value, not a tenant, user, mission or task identifier.

Everything else is dropped by `sanitize_attributes`, including any composed code
of the form `adapter_timeout:<engine>:<task_id>` — `kdo.reason_code` and the
other machine-code keys must match `^[A-Za-z][A-Za-z0-9_.]{0,63}$`.

### 6.2 Tests

`tests/test_telemetry_trace_lifecycle.py` (20 tests, in-memory exporter and an
`httpx.MockTransport`, no network):

| Behaviour | Test |
| --- | --- |
| one trace across scheduler → server → wave → agent → adapter | `test_one_trace_links_scheduler_director_wave_agent_adapter_persist` |
| parent/child asserted by span id | same test |
| outbound `traceparent` on the Director dispatch POST | `test_scheduler_dispatch_span_emits_traceparent_on_the_outbound_post` |
| no inbound/outbound `baggage` | `test_sensitive_baggage_is_never_injected`, `test_inbound_baggage_is_ignored_and_trace_context_still_extracted` |
| missing/invalid context starts a new trace | `test_missing_or_invalid_traceparent_never_raises`, `test_missing_traceparent_starts_a_new_trace` |
| timeout → `outcome_unknown`, no message exported | `test_timeout_is_outcome_unknown_with_no_exception_message` |
| replay/receipt path | `test_replay_yields_one_wave_span_and_no_agent_execution` |
| broken tracer cannot change a result or hide an exception | `test_broken_tracer_cannot_change_the_wave_result`, `test_broken_tracer_does_not_mask_a_business_exception` |
| persisted carrier rehydration | `test_event_bus_dispatch_joins_the_publisher_trace`, `test_event_bus_without_carrier_starts_a_new_trace`, `test_context_from_span_ids_rejects_invalid_values` |
| valid **non-recording** context is still carried | `test_event_bus_persists_flags_from_a_non_recording_parent` |
| sampled parent stays sampled across the queue | `test_sampled_queue_parent_is_sampled_at_dispatch` |
| unsampled parent is never promoted (nothing exported, trace still joined) | `test_unsampled_queue_parent_is_never_promoted_at_dispatch` |
| carrier without flags (pre-change / durable replay) is unsampled | `test_legacy_carrier_without_flags_is_treated_as_unsampled` |
| flag parsing defaults to unsampled for absent/malformed input | `test_context_from_span_ids_defaults_to_unsampled` |
| event delivery regression (the `async with` bug) | `test_event_bus_still_delivers_when_tracing_is_importable` |
| Director → KCPG outbound propagation (auth headers preserved) | `test_kcpg_bridge_injects_trace_context_on_the_outbound_event` |

---

## 7. Acceptance criteria

### Phase 1 (met)

1. A single trace id links scheduler dispatch → Director server span → wave →
   agent → adapter → outcome write, proven with an in-memory exporter.
2. Parent/child relationships are asserted by span id, not by name presence.
3. Inbound/outbound propagation is trace-context only; a sensitive `baggage`
   value is neither accepted nor forwarded.
4. Missing/invalid `traceparent` degrades to a new trace; no exception escapes.
5. Telemetry failure (no provider, broken tracer) cannot change a wave result or
   mask a business exception.
6. Retries/replays: a durable replay path is exercised and produces no
   duplicate/incorrected span nesting.
7. Failure paths (`outcome_unknown`, adapter timeout, persistence failure) keep
   their existing result and get a bounded error outcome; the exception message
   is absent from exported attributes.
8. No high-cardinality or tenant/user/mission/task/workspace identifier appears
   in any exported attribute.
9. Sampling is preserved across every carrier: a sampled parent stays sampled, an
   unsampled parent is never promoted, and a carrier without flags is treated as
   unsampled. `ParentBased` semantics are unchanged by telemetry.

### Phase 2 — provider HTTP propagation (G1, G4)

Acceptance: one shared header hook injects `traceparent` into every provider
client call; a provider attempt appears as a child of `director.adapter.invoke`;
no API key, prompt or completion appears in any attribute; a provider timeout
records `kdo.outcome=timeout` without an exception message.

### Phase 3 — unified bus + durable carriers (G2, G3, G8)

Acceptance: the unified bus persists the current trace/span ids alongside the
event and rehydrates them on dispatch; a colony replay emits a span **link** to
the original wave span rather than a false child; the migration that adds the
carrier columns is additive and reversible.

### Phase 4 — lifecycle and reconciliation coverage (G6, G7, G12)

Acceptance: `outcome_unknown` transitions and reconciliation routes produce
spans; periodic schedulers under `main.lifespan` produce spans with a stable
name per lane; the in-process verifier review produces a span. None of these may
change the transition outcome.

### Phase 5 — log↔trace correlation (G11)

Acceptance: mission-path log records carry the active trace id through the
existing logging configuration; the value is the same one exported, not a second
identity scheme.

---

## 8. Invariants this change preserves

- **Telemetry is not authority.** No span marks a task verified, an outcome
  successful or a publish permitted. The wave still reports
  `authority: advisory_only`, `external_actions_permitted: False`.
- **No second identity scheme.** The existing `correlation_id` and the existing
  W3C trace id are reused. `services/director/observability.py::TraceContext` and
  `services/phase9_correlation.py` are untouched.
- **Allowlist first.** Every attribute passes `sanitize_attributes`; only
  existing/added allowlisted keys survive; new identifier keys must match
  `is_safe_machine_code`.
- **Best effort.** Export stays on the existing batch processor with a bounded
  queue; a broken exporter cannot fail a wave (see `SafeSpanExporter` in
  `services/telemetry/otel.py`).

---

## 9. What this change does not prove

- **No live trace has been verified in Grafana.** This change is validated by
  deterministic in-memory exporters. Confirming that a trace reached the
  configured OTLP endpoint requires reading the backend, which is out of scope
  here and is not claimed.
- **Sampling.** At 0.1 a specific mission probably will not be sampled. An
  operator looking for one missing mission should not read "no trace" as "no
  execution".
- **Process coverage.** Spans only exist where a provider is installed. If the
  scheduler runs in a process without `install_telemetry`, B2 injection produces
  nothing and the Director starts its own trace. That is a documented boundary,
  not an error.
- **Event bus scope.** Only the legacy bus had a persisted carrier. The unified
  bus remains uncovered (G2).
- **Durable event store has no flags column.** The in-process dispatch queue
  carries `trace_flags`; the `EventStoreEntry` row written by `_store_event`
  does not, so an event replayed from the durable store after a restart has ids
  but no flags and is treated as **unsampled** (gap G13). That is the safe
  direction — the trace is joined but not exported — and closing it needs a
  schema column, which is out of scope here.
- **Carrier flags are never trusted upward.** `context_from_span_ids` accepts
  flags only as an `int` 0-255 or a 1-2 hex-digit string; anything else
  (including `None`, from carriers written before this change) is unsampled. A
  malformed carrier can therefore drop a trace but can never promote one into
  the exporter.
