# External observability export (OTLP + Sentry)

Status: implemented, **disabled by default**, not activated in any environment.

This document covers the optional outbound telemetry path in
`services/telemetry/`. It exists so an operator can add external visibility on
free tiers without changing how the platform behaves, and can turn it off again
without a deploy.

## 1. What this adds, and what it deliberately does not

Adds, behind two independent flags:

| Flag | Effect when enabled |
| --- | --- |
| `KDO_TELEMETRY_OTLP_ENABLED=true` | Exports one span per HTTP request to an OTLP/HTTP endpoint (Grafana Cloud, or any OTLP gateway). |
| `KDO_TELEMETRY_SENTRY_ENABLED=true` | Reports unhandled server exceptions to Sentry for grouping. |

Does **not** add, and must not be extended to add, without a separate decision:

- no metrics exporter and no custom metric instruments — the platform's request
  metrics stay in `utils/metrics.py`, and Render's own request metrics remain the
  baseline;
- no log shipping — native Render stdout logs (`config/logging_config.py`) stay
  the log record; a second copy over OTLP would double cost and diverge;
- no database, migration, queue, scheduler or worker;
- no health, topology, success or latency *claims* — spans record what happened
  on one request and nothing else;
- no change to publishing, Director dispatch, verification authority or KCPG
  authentication.

Existing internal observability is untouched and remains authoritative for its
own domain: `config/logging_config.py` (structured logs), `utils/metrics.py`
(in-process metrics), `services/director/observability.py` (Director evidence
trail), `api/observability_routes.py` (workspace read model),
`docs/PHASE9_02_CORRELATED_METRICS_TRACE_CONTEXT.md` (correlation contract).

### Reused, not reimplemented

| Concern | Existing component | How telemetry uses it |
| --- | --- | --- |
| Text redaction | `core/redaction.py::sanitize_error_message` (143 call sites) | `sanitize.scrub_text` calls it first, then applies only the patterns it lacks (bare `key=value` secrets, long opaque blobs). A test pins that delegation. |
| Sensitive key families | `services/director/observability.py::SENSITIVE_KEY_PARTS` | Mirrored, not imported (importing it drags in the whole Director package onto the request path). A test asserts every Director family is recognised. |
| Correlation identity | `X-Correlation-ID` / `core/request_context.py` | The span carries the *existing* correlation id as `kdo.correlation_id`; no second id scheme was invented. |
| Cross-service trace context | `api/v1.py::RequestTracingMiddleware` (header echo only) | W3C `traceparent`/`tracestate` are now actually consumed to parent the span. |

### What was already there

`requirements.txt` has shipped `opentelemetry-api` and `opentelemetry-sdk` for a
long time, and five modules already create tracers:

- `services/director/core.py`
- `services/director/api.py`
- `services/director/utils.py`
- `services/director/models.py`
- `core/event_bus.py`

No `TracerProvider`, no exporter and no `OTEL_*` variable was ever configured, so
every span those modules create was silently dropped by the no-op provider. This
change installs the provider those call sites were written for, instead of adding
a parallel tracing framework.

## 2. Environment variables

All optional. Nothing needs to be set for the default (off) behaviour.

### Switches

| Variable | Default | Meaning |
| --- | --- | --- |
| `KDO_TELEMETRY_OTLP_ENABLED` | unset (off) | `true`/`1`/`yes`/`on` enables OTLP span export. |
| `KDO_TELEMETRY_SENTRY_ENABLED` | unset (off) | `true`/`1`/`yes`/`on` enables Sentry error reporting. |

### Standard OpenTelemetry variables (used as-is)

| Variable | Default | Meaning |
| --- | --- | --- |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | none | OTLP/HTTP endpoint, e.g. `https://otlp-gateway-<zone>.grafana.net/otlp`. HTTPS required; plain HTTP is accepted only for loopback. |
| `OTEL_EXPORTER_OTLP_HEADERS` | none | Exporter auth headers, `key=value,key=value`. |
| `OTEL_SERVICE_NAME` | `kdo-<SERVICE_MODE>` | Resource `service.name`. |
| `OTEL_SERVICE_VERSION` | platform version | Resource `service.version`. |
| `OTEL_DEPLOYMENT_ENVIRONMENT` | `settings.environment` | Resource `deployment.environment.name`. |
| `OTEL_TRACES_SAMPLER_ARG` | `0.1` | Head sampling ratio, 0.0–1.0. |

### Sentry

| Variable | Default | Meaning |
| --- | --- | --- |
| `SENTRY_DSN` | none | Sentry DSN. Must be `https://`. |

### Bounded knobs (clamped, not trusted)

| Variable | Default | Clamp |
| --- | --- | --- |
| `KDO_TELEMETRY_SAMPLE_RATIO` | `OTEL_TRACES_SAMPLER_ARG` or `0.1` | 0.0–1.0 |
| `KDO_TELEMETRY_MAX_QUEUE_SIZE` | 1024 | 64–8192 |
| `KDO_TELEMETRY_MAX_EXPORT_BATCH` | 256 | 16–2048 |
| `KDO_TELEMETRY_EXPORT_TIMEOUT_MS` | 10000 | 1000–30000 |
| `KDO_TELEMETRY_SCHEDULE_DELAY_MS` | 5000 | 500–60000 |
| `KDO_TELEMETRY_SHUTDOWN_TIMEOUT_MS` | 5000 | 500–15000 |
| `KDO_TELEMETRY_SENTRY_MAX_BREADCRUMBS` | 10 | 0–50 |

Secret handling: `OTEL_EXPORTER_OTLP_HEADERS` and `SENTRY_DSN` are read only to be
handed to the exporter SDK. They are never logged, never returned by
`telemetry_status()`, never in `/health/detailed`, and never written to a file.

## 3. Grafana Cloud Free — setup

1. In Grafana Cloud, open **Connections → OpenTelemetry** and copy the OTLP
   endpoint for your stack (`https://otlp-gateway-<zone>.grafana.net/otlp`) and
   the generated auth token.
2. Configure the trace exporter to send Basic auth in the standard header form:

   ```
   OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic <base64(instance_id:token)>
   ```

   Grafana's UI gives you this exact string; paste it as one value. Do not add
   quotes or extra spaces.
3. Set the endpoint:

   ```
   OTEL_EXPORTER_OTLP_ENDPOINT=https://otlp-gateway-<zone>.grafana.net/otlp
   ```

4. Turn on the switch:

   ```
   KDO_TELEMETRY_OTLP_ENABLED=true
   OTEL_SERVICE_NAME=kdo-web
   OTEL_DEPLOYMENT_ENVIRONMENT=staging
   KDO_TELEMETRY_SAMPLE_RATIO=0.05
   ```

5. Verify (section 6), then observe for a day before raising the sample ratio.

Free-tier volume control, in order of preference:

- lower `KDO_TELEMETRY_SAMPLE_RATIO` (0.05 sends roughly one request span in
  twenty);
- keep the default queue/batch limits — do not raise `MAX_EXPORT_BATCH`;
- health endpoints are already excluded from spans, which removes the largest
  source of no-value traffic. Optional checks from uptime monitors are the
  remaining high-volume source; drop their cadence or exclude them at the
  collector;
- set a Grafana Cloud usage limit / alert so the free allowance cannot be
  exhausted silently.

Free-tier limits change; treat the numbers on Grafana's pricing page as
authoritative and check them at enablement time. This repository does not encode
any quota assumptions.

## 4. Sentry Developer Free — setup

1. Create a Sentry project of type **Python / FastAPI**.
2. Copy the DSN and set:

   ```
   KDO_TELEMETRY_SENTRY_ENABLED=true
   SENTRY_DSN=https://<key>@<org>.ingest.sentry.io/<project>
   ```

3. Leave `traces_sample_rate` alone. It is hard-coded to `0.0`: transactions are
   OTLP's job, and duplicating them would consume two free tiers at once.

Developer Free has a low monthly event allowance and short retention, and it
rates-limits rather than bills. Treat it as "top issues", not as a complete
error log: native Render logs remain the complete record.

### What a Sentry event contains here

- exception **type**, scrubbed **message**, and a **code-only stacktrace**:
  `filename` (last two path components), `module`, `function`, `lineno`,
  `colno`, `in_app`. Frame `vars` (locals), `context_line`, `pre_context`,
  `post_context` and `source` are dropped unconditionally;
- request **method**, plus a **route template** — `/api/v1/missions/{mission_id}`
  — when one was resolved. Never the request URL, never a path with an
  identifier in it;
- allowlisted contexts (`runtime`, `os`, `device`, `trace`) and scrubbed `extra`/`tags`;
- at most 10 breadcrumbs, and only from the `exception` and `sentry.event`
  categories, with integer/boolean data only.

### Route templates are the only path that leaves the process

`_safe_path()` used to strip the URL to a path and export it. A path is not a
route: `/api/v1/missions/msn_01HZX9K4T7Q2V8N5R3B6C1D0EF/tasks` carries
mission, task, workspace, email and user identifiers, and a shape check cannot
tell it apart from a declared static route. The fix is **provenance, not
pattern matching**:

1. `propagation.set_route_template(holder, route)` takes the *router object* and
   reads `.path` from it. It refuses anything without a `matches` callable, so a
   raw path string (`request.url.path`) can never become a template;
2. only **FastAPI** attaches `scope["route"]` (`fastapi/routing.py:424`,
   `:591`). The middleware reads that object in its `finally`;
3. a shape check (`is_safe_route_template`) then rejects a query string,
   fragment, absolute URL or over-long value as a second net;
4. when no template was resolved — a 404, a failure before routing, a
   Starlette-only sub-app, a background task — **the path is omitted entirely**.
   `request` then carries the method alone.

`transaction` follows the same rule: the SDK sometimes sets it to the raw
request path, so it is replaced by the trusted template or dropped.

Everything else is switched off at the SDK level
(`default_integrations=False`, `send_default_pii=False`,
`max_request_body_size="never"`, `include_local_variables=False`) and then
filtered again in `before_send` / `before_breadcrumb`
(`services/telemetry/sentry.py`).

## 5. Privacy: what is not captured

Never sent, at any flag setting:

- `Authorization`, `Cookie`, `Set-Cookie`, `X-API-Key`, `Proxy-Authorization`
  header values — the middleware does not even read them into memory;
- request or response bodies, prompts, model completions, knowledge-base
  content, social post bodies, email content;
- query strings (OAuth `code` / `state` live there);
- user identifiers, email addresses, IP addresses, cookies;
- tenant / workspace / mission / task identifiers as span attributes;
- credentials, tokens, DSNs, connection strings, JWTs (scrubbed by pattern if
  they reach an exception message).

Exposure is constrained structurally: span attributes must match
`ATTRIBUTE_ALLOWLIST` in `services/telemetry/sanitize.py`. A caller cannot ship a
new attribute by naming it.

## 6. Verification after enabling

1. `GET /health/detailed` (authenticated; `X-API-Key` with the master token in
   production) returns a `telemetry` block:

   ```json
   {
     "status": "active",
     "otlp": "active",
     "sentry": "disabled",
     "reasons": [],
     "config": {"otlp_ready": true, "service_name": "kdo-web", "sample_ratio": 0.05, "...": "..."}
   }
   ```

   `status` values: `disabled` (flags off — the expected default), `active`,
   `degraded` (one destination works, the other did not), `unavailable` (enabled
   but nothing could be installed), `error`. `reasons` carries reason codes such
   as `otlp:endpoint_missing`, `otlp:endpoint_not_https`,
   `otlp:exporter_package_missing`, `otlp:provider_already_configured`,
   `sentry:dsn_missing`. The endpoint URL, headers and DSN are **never** in this
   payload.

2. Startup logs contain exactly one `telemetry.install` event with the same
   sanitized fields. With the flags off you get `telemetry.disabled` with
   `reason=flag_off`.
3. Generate traffic against a real endpoint (`GET /api/v1/status` is enough once
   authenticated) and confirm a span appears in Grafana Cloud → Explore → Traces
   within one batch interval (~5s plus export time).
4. Confirm a span's `http.route` is a template (`/api/v1/missions/{mission_id}`),
   not a raw path, and that no attribute outside the allowlist is present.
5. For Sentry, trigger one test route that raises (a 500) and confirm the event
   has `request.method`, `request.url` = the **route template**, and frames with
   only `filename`/`function`/`lineno`. Then request a 404 and confirm no `url`
   field is present at all.

## 7. Rollback / disable

Set `KDO_TELEMETRY_OTLP_ENABLED=false` and/or
`KDO_TELEMETRY_SENTRY_ENABLED=false` and restart the service. No code change, no
migration, no data cleanup. Nothing in the request path is conditional on the
flag, so disabling cannot change application behaviour.

Removing the dependency lines from `requirements.txt` is not required for
disablement; doing so is a normal build change.

## 8. Failure behaviour

Export is best effort at every layer:

- spans go to a bounded in-memory queue (`MAX_QUEUE_SIZE`); the exporter runs on
  its own thread, so a slow collector never blocks a request;
- `SafeSpanExporter` converts any exporter exception into a dropped batch;
- after 3 consecutive failures the circuit opens and spans are dropped for the
  remaining process lifetime — a free-tier destination that starts rejecting
  traffic cannot cause a retry storm;
- Sentry capture is wrapped and never raises;
- shutdown flush is bounded (`KDO_TELEMETRY_SHUTDOWN_TIMEOUT_MS`, hard-capped at
  15s, and further capped at 10s by the lifespan);
- boot never fails because of telemetry: installation returns a status instead of
  raising, and a missing package or invalid endpoint degrades to
  `unavailable`.

Known consequence: if the collector is down at start-up, spans are lost, not
buffered. That is intentional — buffering to disk would need a second store.

## 9. Limits and open gaps

- **Traces only.** The recurring live signals — provider gateway timeouts, MCP
  `initialize` timeouts, Director specialist reconciliation holds — are emitted
  as *log lines*, not spans, so they do not appear in Grafana Cloud from this
  change. They remain visible in Render logs and in the Director evidence trail.
  Capturing them externally means either adding span events at those boundaries
  (a code change in `ai/gateway.py` / Director code, deliberately out of scope
  here) or a Render log drain into the collector (an infrastructure change).
- **One server span per request; a bounded set of child spans.** The HTTP
  server span is still the only span this pipeline creates per request, but the
  real execution spine now adds child spans at the scheduler dispatch, Director
  wave, agent execution, native adapter call and durable outcome write
  boundaries. See [`docs/DISTRIBUTED_TRACING_GAP_MAP.md`](DISTRIBUTED_TRACING_GAP_MAP.md)
  for the exact list, the boundaries still uncovered, and the evidence. Adding
  framework instrumentation libraries would break the "no parallel telemetry
  framework" constraint and is not done.
- **Sampling is head-based.** A 0.05 ratio means 95% of requests are invisible
  end to end, including their errors in traces. Errors are still grouped by
  Sentry, which is cheaper per event.
- **Inbound `traceparent` echo.** `api/v1.py::RequestTracingMiddleware` returns
  the *caller's* `traceparent` on the response. That predates this change and was
  left alone; the new middleware correctly parents its span to the inbound
  context instead of rewriting the old behaviour.
- **`websocket` and `lifespan` scopes** are not traced.
- **No per-tenant view.** Tenant identifiers are deliberately not exported, so
  traces cannot be filtered by workspace in the external backend; use
  `/health/detailed`, `api/observability_routes.py` or the Director evidence
  trail for tenant-scoped investigation.
- **Sentry SDK major version.** `requirements.txt` allows `sentry-sdk>=2.0,<4`.
  The option names used (`include_local_variables`,
  `max_request_body_size="never"`, `default_integrations`) are the 2.x/3.x set;
  a future 4.x major needs a re-check of `build_sentry_options`.
- **OTel exporter version skew.** `opentelemetry-sdk` and
  `opentelemetry-exporter-otlp-proto-http` are both pinned `>=1.20` and resolve
  together, but a build could in principle mix minors. The batch-processor
  assertions in `tests/test_telemetry_otel.py` read whichever internal layout is
  installed for exactly this reason.

## 10. Files

Added:

- `services/telemetry/__init__.py` — public surface
- `services/telemetry/config.py` — flags, standard `OTEL_*` parsing, clamps
- `services/telemetry/sanitize.py` — attribute allowlist + text/mapping scrubbing
- `services/telemetry/propagation.py` — W3C trace-context inject/extract
- `services/telemetry/otel.py` — provider, batch processor, `SafeSpanExporter`
- `services/telemetry/sentry.py` — SDK lockdown + event/breadcrumb scrubbing
- `services/telemetry/runtime.py` — install/shutdown/status
- `services/telemetry/middleware.py` — one server span per request
- `tests/test_telemetry_{sanitize,config,otel,runtime,sentry,middleware,startup_wiring}.py`
- `.github/workflows/observability-export-tests.yml`
- `docs/OBSERVABILITY_EXTERNAL_EXPORT.md` (this file)

Modified:

- `main.py` — install in `lifespan`, bounded flush at shutdown, middleware
  registration in `_configure_middleware`, `telemetry` block in
  `/health/detailed`
- `requirements.txt` — `opentelemetry-exporter-otlp-proto-http`, `sentry-sdk`
