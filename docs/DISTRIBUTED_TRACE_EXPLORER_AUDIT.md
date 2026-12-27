# Native Trace Explorer — audit and architecture decision

Status: **audit complete, implementation not started.** The audit found that KDO
does not currently have a queryable, workspace-scoped trace store, so a native
Trace Explorer cannot be built on existing data without either weakening the
telemetry privacy contract or adding a new durable store. This document records
the evidence, the options, and the smallest viable next step.

Scope of this audit: backend tracing pipeline end to end (SDK → exporter →
destination → retention → query → auth) on `staging` at commit `3d2d781`
(PR #945 merged), plus the Command Center's trace surface. Every claim below
names the file and line it was read from. Nothing here asserts that a trace was
observed in a live deployment; see [§9](#9-what-this-audit-does-not-prove).

Related: [`DISTRIBUTED_TRACING_GAP_MAP.md`](DISTRIBUTED_TRACING_GAP_MAP.md)
(the instrumentation contract), [`OBSERVABILITY_EXTERNAL_EXPORT.md`](OBSERVABILITY_EXTERNAL_EXPORT.md)
(the export pipeline).

---

## 1. Summary of findings

| Question | Answer |
| --- | --- |
| Is there OpenTelemetry instrumentation? | Yes — real spans on the Director execution spine (PR #945). |
| Is a tracer provider installed? | Yes, when `KDO_TELEMETRY_OTLP_ENABLED=true`. Default **off**. |
| Where do spans go? | Exported **out** of the process over OTLP/HTTP to `OTEL_EXPORTER_OTLP_ENDPOINT`. Nothing is retained in KDO. |
| Is there a durable span store in KDO? | **No.** Zero migrations define a `trace_id` or `span_id` column. |
| Is there a queryable trace API? | `GET /api/v1/traces/recent` exists but reads a different, broken, non-durable, non-scoped source. It is not fed by OTel spans. |
| Can spans be filtered by workspace/mission/task? | **No, by design.** The attribute allowlist deliberately drops every tenant, workspace, mission and task identifier. |
| Can a native workspace-scoped Trace Explorer be built today? | **No** without a new store + a protected mapping decision. See [§6](#6-why-a-workspace-scoped-explorer-cannot-be-built-on-current-data). |

The gap is not instrumentation. The gap is **retention and scoping**: KDO can
emit a correct trace and has no place to put it and no way to attribute it to a
tenant.

---

## 2. The pipeline as built

Producer → in-process context → SDK provider → exporter → external endpoint.

1. **Boundary spans.** `services/telemetry/tracing.py::boundary_span()` wraps a
   real unit of work. Instrumented sites: scheduler dispatch, Director wave,
   agent execute, adapter invoke, durable outcome write, event-bus dispatch,
   KCPG publish (see the gap map §6). Helpers are total: no SDK or no provider
   degrades to a no-op `with`.
2. **Provider.** `services/telemetry/otel.py::install_tracer_provider()`
   (l.145) installs a `TracerProvider` with
   `ParentBased(TraceIdRatioBased(config.sample_ratio))` (l.182) and a
   `BatchSpanProcessor` (l.185).
3. **Exporter.** `build_span_exporter()` (l.131) constructs
   `OTLPSpanExporter(endpoint=config.endpoint, ...)` (l.135) — an **outbound**
   HTTP exporter. `SafeSpanExporter` wraps it so a failing collector drops spans
   and opens a circuit; it never blocks the application.
4. **Destination.** `OTEL_EXPORTER_OTLP_ENDPOINT`. The only concrete endpoint
   value anywhere in the tree is a Grafana OTLP gateway used as a *test fixture*
   (`tests/test_telemetry_otel.py`); nothing in the application or deploy
   configuration fixes a destination. Whatever backend receives the spans is
   external to this repository and holds the only copy.
5. **Enablement.** `KDO_TELEMETRY_OTLP_ENABLED` (`config.py:208`) defaults
   **off**. `DEFAULT_SAMPLE_RATIO = 0.1` (`config.py:47`): even when enabled,
   90% of traces are never exported at all.

---

## 3. Retention and storage: none in KDO

A queryable store requires a durable record of spans. There is none:

- **No span table.** `grep` over `migrations/*.sql` finds **zero** columns named
  `trace_id` or `span_id`. No migration creates a spans table.
- **`director_decision_traces` is not spans.** `services/director/stores.py`
  persists cognition *decision cycles* (`save_decision_trace`, l.697) — one row
  per reasoning cycle with a `trace_id` label. It has no span ids, no
  parent/child edges and no per-boundary timing. It cannot render a waterfall.
- **`EvidenceTrail` is in-memory.** `services/director/observability.py:148`
  keeps a `deque(maxlen=5000)` of evidence events. It is per-process, lost on
  restart, and has no durable backing or workspace-scoped read route.
- **`Observation` payloads mention `trace_id`/`span_id` only as volatile
  fingerprint keys** to exclude from identity (`stores.py:1022`); they are not
  queryable span records.

Consequence: the only durable store of a span is the external OTLP backend, and
KDO holds no credential or client to query it.

---

## 4. The existing trace surface, examined

`GET /api/v1/traces/recent` (`api/routers/tracing.py:14`) is the only route with
"trace" in its path. It is **not** connected to the OpenTelemetry pipeline. It
reads `utils/tracing.py::get_recent_traces()`, fed by a request middleware
(`api/v1.py:296`, `_publish_trace` at l.300) that emits one flat record per HTTP
request: `{id, timestamp, correlation_id, step, duration_ms, status}`.

Defects, all verified by reading the code:

| # | Defect | Evidence |
| --- | --- | --- |
| T1 | Not a distributed trace. One record per request; no `trace_id`, `span_id` or `parent_span_id`. No parent/child hierarchy and no cross-service edges. | `api/v1.py:307` record shape |
| T2 | Redis read path is dead. The reader reads keys `trace:recent:{i}`; the writer writes `kanyoza:traces` and `trace:{id}`. Nothing writes the keys the reader reads. | `utils/tracing.py:20-40` vs `:94-110` |
| T3 | Flask context is unavailable. `from flask import current_app` succeeds (Flask is a dependency for legacy products) but `current_app.extensions` raises outside a Flask app context; the app is FastAPI (`main.py:1705`). Every call falls through to the in-memory buffer. | `utils/tracing.py:23,94` |
| T4 | Non-durable and per-process. Buffer is `maxlen 200` in a module global, lost on restart, and each Gunicorn worker has its own copy. | `utils/tracing.py:15-17` |
| T5 | **Not workspace scoped.** The route requires auth (`require_auth`) but performs no tenant filter; `get_recent_traces` returns the shared buffer across every tenant. | `api/routers/tracing.py:16` |
| T6 | **Path disclosure across tenants.** `step` is `f"{request.method} {request.url.path}"`; resource paths carry workspace/mission/run identifiers. Combined with T5, an authenticated caller can read other tenants' request paths. | `api/v1.py:307` |
| T7 | Raw exception text. The `@trace` decorator stores `str(e)[:200]`; an exception message can embed a DSN, URL or payload fragment. | `utils/tracing.py:66` |

**This surface is not a foundation to build on.** It should not be exposed as a
Trace Explorer, and T5/T6 are a cross-workspace exposure that should be
remediated independently of any explorer work (see [§8](#8-recommendation)).

---

## 5. Authorization and workspace scoping of spans

The task invariant is `tenant_id = workspace_id`: every read must be scoped to
the caller's workspace and must not leak cross-workspace data. The current span
contract makes this impossible to satisfy from span data:

`services/telemetry/sanitize.py:47` states the rule explicitly — the allowlist
is *"Deliberately absent: tenant/workspace/mission/task ids, user identity"* —
and `ATTRIBUTE_ALLOWLIST` (l.49) enforces it through `sanitize_attributes`
(l.226, drops any key not on the list). PR #945's acceptance criterion 8 makes
this a hard requirement: *"No high-cardinality or tenant/user/mission/task/
workspace identifier appears in any exported attribute."*

So a span in the external backend carries `kdo.boundary`, `kdo.component`,
`kdo.engine_id`, `kdo.capability`, `kdo.outcome`, `kdo.correlation_id`,
`kdo.duration_ms` — and **no** workspace. Any explorer built directly on those
spans would be either:

- **unscoped** (every tenant sees every trace — a leak), or
- **unscopable** (the API cannot decide which traces are the caller's).

The only way to scope spans to a tenant is a **protected server-side mapping**
(span/trace id → mission → workspace) written by trusted code and never
exported. That mapping requires a durable store and an explicit design decision;
it is neither present nor free.

---

## 6. Why a workspace-scoped explorer cannot be built on current data

Three independent blockers, each sufficient on its own:

1. **Nothing durable to query.** Spans leave the process; KDO keeps no copy.
   (§3)
2. **Nothing to scope by.** Spans carry no workspace, by contract. (§5)
3. **Almost nothing to show.** 10% head sampling and a default-off export mean
   even the external backend holds a sparse, delayed subset. (§2)

Building a UI now would either show an empty list forever or require fabricating
spans, which is explicitly out of bounds. **This audit therefore stops before
creating a new store, a paid dependency, a broad migration, or a Grafana-coupled
UI.**

---

## 7. Options and cost

| Option | What it is | Cost | Tenant-scoping | Verdict |
| --- | --- | --- | --- | --- |
| **A. Query the external OTLP backend** (e.g. Tempo/Jaeger/Grafana query API) | Backend proxy calls the observability vendor's query API and re-shapes results | Vendor plan + a new authenticated proxy service + credentials | **Cannot** — spans have no workspace; vendor data is cross-tenant | Reject: violates `tenant_id = workspace_id` and couples KDO to a vendor UI. |
| **B. KDO-native span store** | Persist spans in Postgres; new table + writer + workspace-scoped read API + retention job | New migration, storage growth, retention policy, write-path load on a free-tier DB | **Yes, if** a protected span→mission→workspace mapping is also written by trusted code | The real "native" answer, but a multi-phase program needing approval. |
| **C. Mission-execution timeline from existing durable data** | Reuse the Director's already-persisted, already-workspace-scoped mission/event/wave data; present an execution timeline, honestly labelled as such | Small read API over existing tables; no new store, no vendor | **Yes** — the data is already workspace-scoped | Smallest viable step toward a native view. Not an OTel waterfall, and must not be called a distributed trace. |

Option B is where a true native Trace Explorer eventually lands. Option C is the
only increment that is honest, cheap, and within the current privacy contract.

---

## 8. Recommendation

**Smallest viable next step (recommended):**

1. **Remediate the existing surface first (security).** `GET /api/v1/traces/recent`
   leaks cross-workspace request paths (T5, T6) and stores raw exception text
   (T7). Retire it, or gate it behind platform scope, drop the request path from
   the payload, and stop storing `str(error)`. This is a small, self-contained
   change and should not wait for explorer work.
2. **Do not ship a Trace Explorer UI on today's data.** Point the Command Center
   `Traces` page at an honest "no queryable trace store" state instead of
   implying live streaming. (Handled in the Command Center repository.)
3. **Decide Option B vs C for the next milestone.** If the goal is an OTel
   waterfall, approve Option B: a durable span store plus a trusted
   span→mission→workspace mapping. If the goal is operator visibility now,
   approve Option C: a workspace-scoped mission-execution timeline from existing
   durable data.

**If Option B is approved, its acceptance criteria:**

- Additive, reversible migration for a spans table with a **protected**
  server-side `trace_id → mission_id → workspace_id` mapping written by trusted
  server code (never exported as a span attribute, so the privacy contract of
  PR #945 is preserved).
- Authenticated, workspace-scoped read API whose every response is filtered by
  the caller's workspace; cross-workspace reads return `404`, not data.
- Bounded retention (a pruning job) sized to the free-tier DB; no unbounded
  growth.
- A sampling decision is revisited: 0.1 is too sparse for a debugging UI.
- No prompts, completions, content, headers, tokens or payloads in any span or
  stored row.

---

## 9. What this audit does not prove

- It does **not** prove traces are present in any external backend. No endpoint
  is configured in the repository, and no credential to query one exists here.
- It does **not** prove the deployed Render service has telemetry enabled; the
  flag defaults off and enabling it is an operational change outside this audit.
- It does **not** claim the instrumentation is wrong. PR #945's spans are correct
  and tested; the missing capability is retention and tenant scoping, not span
  production.

---

## 10. Method

Read-only static audit of `staging` at `3d2d781`, plus the Command Center at its
matching trace surface. No migration was run, no environment variable changed,
no service deployed, and no production data was read. The claims above are
reproducible with `grep`/`sed` against the named files and lines.
