# KDO engineering vertical - OpenHands Cloud provider adapter

Status: **adapter implemented, not activated.** The feature flag is off by
default and the provider has never been enabled in any environment. The
persistence gap, dispatch call site and readiness surface that section 7/11
listed are now delivered by the follow-up milestone
`docs/engineering_vertical/KDO_OPENHANDS_CLOUD_DISPATCH.md`; this document
remains the adapter's contract reference.

Module: `services/kdo_engineering_openhands_cloud.py`
Tests: `tests/engineering_vertical/test_openhands_cloud_provider.py` (70 tests)

## 1. What this milestone adds

| Concern | Implementation |
| --- | --- |
| Settings and secret resolution | `OpenHandsCloudSettings.from_environment()` reads only `OPENHANDS_CLOUD_API_KEY` and never exposes it |
| HTTP client | `OpenHandsCloudClient` - async `httpx`, bounded connect/read timeouts, no redirect following, bounded response size |
| Provider adapter | `OpenHandsCloudTaskProvider` - `plan_dispatch`, `create_task_conversation`, `get_task_conversation`, `readiness`, `aclose` |
| Trusted scope | `trusted_scope_from_task()` - derives repository, branch, and base revision from the persisted task contract |
| Persistence seam | `OpenHandsConversationLinkStore` protocol + `NullConversationLinkStore` (fail closed) |
| Host composition | `build_openhands_cloud_provider_from_environment()` returns `None` unless the flag is on |
| Feature flag | `KDO_OPENHANDS_CLOUD_ENABLED`, default **off** |

Not added: routes, `main.py` wiring, migrations, deployment changes, automatic
dispatch, and any change to Director authority, the Action Kernel, DecisionGate,
publishing, or mission admission.

## 2. Verified API contract

Sources fetched 2026-12-25:

- Cloud API guide: <https://docs.openhands.dev/openhands/usage/cloud/cloud-api>
- OpenAPI schemas served with the API reference:
  [start conversation](https://docs.openhands.dev/openhands/usage/cloud/api-reference/conversations/start-app-conversation),
  [batch get conversations](https://docs.openhands.dev/openhands/usage/cloud/api-reference/conversations/batch-get-app-conversations),
  [search conversations](https://docs.openhands.dev/openhands/usage/cloud/api-reference/conversations/search-app-conversations),
  [batch get start tasks](https://docs.openhands.dev/openhands/usage/cloud/api-reference/conversations/batch-get-app-conversation-start-tasks)

| Used | Method and path | Documented request fields used | Documented response |
| --- | --- | --- | --- |
| Create | `POST /api/v1/app-conversations` | `initial_message` (`role`, `content[{type:"text",text}]`, `run`), `selected_repository`, `selected_branch`, `title`, `observability_tags`, `observability_metadata` | `AppConversationStartTask` |
| Start-task status | `GET /api/v1/app-conversations/start-tasks?ids=...` | `ids` | `AppConversationStartTask[]` (may contain `null`) |
| Conversation status | `GET /api/v1/app-conversations?ids=...` | `ids` | `AppConversation[]` (may contain `null`) |
| Readiness / list | `GET /api/v1/app-conversations/search?limit=1` | `limit` (also `page_id`, `title__contains`) | `AppConversationPage` (`items`, `next_page_id`) |

Authentication: `Authorization: Bearer $OPENHANDS_CLOUD_API_KEY`, as shown in
every Cloud API guide example.

Enums validated against the published schema:

- start task status: `WORKING`, `WAITING_FOR_SANDBOX`, `PREPARING_REPOSITORY`,
  `RUNNING_SETUP_SCRIPT`, `SETTING_UP_GIT_HOOKS`, `SETTING_UP_SKILLS`,
  `STARTING_CONVERSATION`, `READY`, `ERROR`
- execution status: `idle`, `running`, `paused`, `waiting_for_confirmation`,
  `finished`, `error`, `stuck`, `deleting`
- sandbox status: `STARTING`, `RUNNING`, `PAUSED`, `ERROR`, `MISSING`

`agent_server_url` is read only from the start task (the only place the schema
publishes it). `session_api_key` is read only as a boolean presence flag.

## 3. Contract assumptions and discrepancies

These are stated rather than hidden:

1. **Auth header.** The Cloud API guide uses `Authorization: Bearer <key>` in
   every example. The OpenAPI document served by the provider host
   (`https://app.all-hands.dev/openapi.json`, OpenAPI 3.1.0, version 1.116.2)
   declares exactly one security scheme: `APIKeyHeader`, an API key in header
   `X-Access-Token`, required by every `/api/v1/app-conversations*` operation.
   Unauthenticated probes with a plausible bogus value in either header both
   return `401 {"error":"NoCredentialsError"}`, so the runtime cannot settle the
   question without a real key. Exactly one header is sent, selected by
   `KDO_OPENHANDS_CLOUD_AUTH_SCHEME` (`bearer` default, or `x-access-token`);
   sending both would duplicate the key into an unexpected header. Activation
   resolves it with the non-mutating readiness probe: `status: ready` proves the
   scheme, `unauthorized` disproves it. Until then it stays a pre-activation
   blocker - see `KDO_OPENHANDS_CLOUD_DISPATCH.md` section 4.
2. **`initial_message.run`.** The schema documents `run` with default `false`
   ("whether the agent loop should automatically run if not running"). KDO's
   configuration default is `false` (`KDO_OPENHANDS_CLOUD_INITIAL_MESSAGE_AUTORUN`)
   so no configuration default can start an agent loop; the authorized dispatch
   call site passes `autorun` explicitly (`plan_dispatch(...,
   autorun=...)` / `create_task_conversation(..., autorun=...)`). Dispatch sets
   it `true` by default because it only runs after every authorization check.
3. **No provider idempotency key.** The published API documents no idempotency
   header, parameter, or endpoint. This adapter therefore never retries a
   `POST` and enforces idempotency on the KDO side (section 6).
4. **Batch endpoints return arrays with possible `null` entries.** A `null`
   means "missing". A non-null object whose `id` does not match the requested id
   is treated as an invalid response instead of being reported as this task's
   state.
5. **`observability_metadata` accepts scalars.** Only `kdo_correlation_id` is
   sent. No tenant, task, or repository identifiers are added to observability
   metadata; those already travel in `title`, `selected_repository`, and the
   prompt.

Nothing outside this list is inferred. No undocumented endpoint, field, or
status value is used.

## 4. Security boundaries

- **Credential handling.** The key is read only from `OPENHANDS_CLOUD_API_KEY`.
  It is excluded from `repr`, absent from `redacted()`, never logged (the module
  imports no logging and prints nothing), never persisted, and never returned.
  Provider error text is redacted against the key and any `Bearer <token>`
  pattern, then truncated to 200 characters.
- **No session credentials.** KDO uses the control plane only. It never calls a
  conversation's agent server, so it never handles `X-Session-API-Key` values.
  `OpenHandsConversation` records `session_api_key_present` (bool) and discards
  the value.
- **Scope from trusted state.** `trusted_scope_from_task()` requires an exact
  tenant/workspace match, an approved plan whose step digest and reviewer survive
  re-verification, a verified GitHub `repository_binding`, and an immutable
  `base_revision` equal to the bound commit SHA. Repository and branch always
  come from that binding. Callers cannot pass a URL, repository, or branch.
  Dispatch additionally requires a plan-approved lifecycle status
  (`planned`/`queued`); status reads accept later states because a dispatched
  task legitimately moves to running/review while its approved plan evidence is
  unchanged.
- **No arbitrary egress.** The only host contacted is the configured
  `base_url`, which must be HTTPS (plain HTTP is accepted only for loopback).
  Redirects are not followed, so the bearer token cannot be forwarded to another
  host. Base URLs with embedded credentials, query strings, or fragments are
  rejected.
- **Bounded work.** Separate connect and read timeouts, a maximum response size,
  and strict type validation on every parsed field.
- **Non-authority.** `OpenHandsDispatchPlan`, `OpenHandsConversationLink`, and
  `OpenHandsConversationStatus` pin `dispatch_authorized`,
  `execution_authority_granted`, and `publish_authorized` to `False` and report
  `verification_status="not_verified"`. Provider output is proposal/evidence;
  it cannot mark a task PASS, approve a plan, or authorize a publish.
- **Untrusted output.** Provider status is never mapped to success. An unknown
  status is reported as `unknown`; a `READY` start task without an
  `app_conversation_id` is rejected as an invalid response.

## 5. Failure mapping

| Condition | Reason code | Ambiguous |
| --- | --- | --- |
| Timeout | `openhands_cloud_timeout` | only for `POST` |
| Other transport failure | `openhands_cloud_transport_error` | only for `POST` |
| 400 / 422 | `openhands_cloud_request_invalid` | no |
| 401 / 403 | `openhands_cloud_authentication_failed` | no |
| 404 | `openhands_cloud_not_found` | no |
| 409 | `openhands_cloud_conflict` | no |
| 429 | `openhands_cloud_rate_limited` | no |
| 5xx | `openhands_cloud_provider_unavailable` | yes for `POST` |
| other 4xx | `openhands_cloud_unexpected_status` | no |
| non-JSON body | `openhands_cloud_response_not_json` | no |
| wrong types / missing ids | `openhands_cloud_response_invalid` | no |
| oversized body | `openhands_cloud_response_too_large` | no |

`str(exc)` is always the reason code. Provider text, when present, is bounded
and redacted in `exc.provider_detail`.

## 6. Idempotency model

The provider documents no idempotency key, so KDO enforces it:

1. `plan_dispatch` re-validates scope and builds the request body (no I/O).
2. `create_task_conversation` reads the durable link for
   `(tenant_id, workspace_id, task_id)` **before** any request.
   - Unreadable store -> `openhands_conversation_link_persistence_unavailable`,
     no request.
   - Existing link with the same plan digest and base revision -> returned
     unchanged, no second `POST`.
   - Existing link with a different digest or revision ->
     `openhands_conversation_link_stale`, no request; an operator reconciles.
3. After a successful `POST`, the link is written. If the write fails, the
   adapter raises `openhands_conversation_link_persistence_failed` with
   `ambiguous=True` and the created link on `exc.pending_link`, so the
   conversation is reconciled rather than duplicated.
4. A start task that returns `ERROR` is still recorded, so a retry cannot create
   a second conversation behind an operator's back.

## 7. Persistence gap (closed by the dispatch milestone)

This section records why the adapter originally shipped without persistence.
The gap is now closed: `services/kdo_engineering_openhands_links.py` implements
`OpenHandsConversationLinkStore` over
`public.kdo_engineering_openhands_conversations` (migration 243), with a
`service_role`-only, RLS-enabled table keyed by `(tenant_id, workspace_id,
task_id)`, an idempotent `put`, immutable plan-digest/base-revision checks, and
one append-only audit event per write on the existing hash-chained engineering
event table. See `KDO_OPENHANDS_CLOUD_DISPATCH.md`.

Historical constraint set:

- `EngineeringTaskContract.metadata` is only written by
  `bind_repository`, which is specific to GitHub repository binding. There is no
  general metadata update method.
- `EngineeringTaskContract.evidence` is written by `update_evidence` and
  `review_plan_atomically`, but it carries authority-relevant facts
  (`tests_passed`, `test_run_id`, `review_status`, `plan_review`). Mixing
  provider bookkeeping into it would couple an integration detail to completion
  gating.
- Neither `SQLiteEngineeringTaskRepository` nor
  `PostgresEngineeringTaskRepository` has a conversation/association table, and
  adding one requires a migration. Migrations are explicitly out of scope for
  this milestone.

So this module defines a typed seam and fails closed instead of shipping an
in-memory store that would pretend durability:

```python
class OpenHandsConversationLinkStore(Protocol):
    def get(self, *, tenant_id: str, workspace_id: str, task_id: str) -> OpenHandsConversationLink | None: ...
    def put(self, link: OpenHandsConversationLink) -> OpenHandsConversationLink: ...
```

`NullConversationLinkStore` remains the fail-closed default when no durable
store is supplied. The delivered migration provides exactly what this section
originally asked for:
a table keyed by `(tenant_id, workspace_id, task_id)` with a unique constraint,
the link columns (`plan_digest`, `base_revision`, `start_task_id`,
`app_conversation_id`, `sandbox_id`, `agent_server_url`, `start_task_status`,
`correlation_id`, timestamps), workspace-scoped RLS, a `put` that is idempotent
on the unique key, and an append-only audit event per write.

## 8. Readiness behaviour

`OpenHandsCloudTaskProvider.readiness()` is non-mutating and never creates a
conversation:

| State | When | Network |
| --- | --- | --- |
| `disabled` | flag off | none |
| `not_configured` | flag on, no `OPENHANDS_CLOUD_API_KEY` | none |
| `ready` | `GET /api/v1/app-conversations/search?limit=1` returned 2xx | one read |
| `unauthorized` | that request returned 401/403 | one read |
| `unavailable` | timeout, transport failure, 5xx, or any other mapped error | one read |

Every report carries `mutating=False`. Readiness never raises on provider
failure; it returns the reason code so an operator can act.

**Not wired into `/health/ready` on purpose.** The main application must not
gain a new external network dependency, and adding a probe for a disabled
integration would change production health semantics. Wiring it in is part of
activation (section 11).

## 9. Configuration

| Variable | Required | Default | Notes |
| --- | --- | --- | --- |
| `OPENHANDS_CLOUD_API_KEY` | yes, to dispatch | none | Read only by this module. Never logged, echoed, persisted, or returned. |
| `KDO_OPENHANDS_CLOUD_ENABLED` | no | `false` | Master flag. `1`/`true`/`yes`/`on` enable it. |
| `KDO_OPENHANDS_CLOUD_BASE_URL` | no | `https://app.all-hands.dev` | HTTPS required; plain HTTP only for loopback. No credentials, query, or fragment. |
| `KDO_OPENHANDS_CLOUD_CONNECT_TIMEOUT_SECONDS` | no | `5` | 0.5 - 30. |
| `KDO_OPENHANDS_CLOUD_READ_TIMEOUT_SECONDS` | no | `30` | 1 - 180. |
| `KDO_OPENHANDS_CLOUD_INITIAL_MESSAGE_AUTORUN` | no | `false` | Sets the documented `initial_message.run` default; the authorized dispatch call site overrides it per dispatch. |
| `KDO_OPENHANDS_CLOUD_AUTH_SCHEME` | no | `bearer` | `bearer` (`Authorization: Bearer`) or `x-access-token` (`X-Access-Token`). Exactly one header is sent; see section 3. |

No secret value and no placeholder default is committed. An invalid timeout or
base URL fails closed with a configuration reason code.

## 10. Safe setup

1. Create an OpenHands Cloud API key in the provider UI
   (`Settings > API Keys`). It is shown once.
2. Store it in the deployment secret store under the exact name
   `OPENHANDS_CLOUD_API_KEY` for the process that will host the adapter. Do not
   put it in the repository, in tests, or in any committed file.
3. Leave `KDO_OPENHANDS_CLOUD_ENABLED` unset. Nothing runs.
4. When activation is approved, enable the flag in one environment only, then
   call `provider.readiness()` and confirm `status: ready` before any dispatch
   path is wired.
5. Never give this adapter production database, Render, Supabase, social, or
   deployment credentials. It needs exactly one credential: the Cloud API key.

## 11. Activation checklist (remaining gaps)

Delivered by `KDO_OPENHANDS_CLOUD_DISPATCH.md`:

1. **Durable link store** - migration 243 plus PostgreSQL and SQLite stores.
2. **Dispatch call site** - the operator route on the existing console
   authority boundary, reading the persisted task only.
3. **Readiness wiring** - authenticated, operator-only route; deliberately not
   in `/health/ready`.

Still open, in dependency order:

4. **Live contract confirmation** - confirm the auth header question in
   section 3 against a real key, and record the observed start-task and
   execution-status behaviour. This is a pre-activation blocker.
5. **Result ingestion** - provider output must enter KDO as untrusted evidence
   through the existing governed workflow. No such ingestion is implemented;
   `get_task_conversation` only reports provider state.
6. **Cancellation/stop** - not implemented. The published API documents
   conversation update/delete endpoints, but KDO deliberately has no stop path
   until result ingestion and its review exist.
7. **Apply migration 243** and enable `KDO_OPENHANDS_CLOUD_ENABLED` in one
   environment only, after item 4.

## 12. Test coverage

`tests/engineering_vertical/test_openhands_cloud_provider.py` - 70 tests, all
with mocked HTTP (`httpx.MockTransport`), no network, no real credential:

- Bearer auth header, documented request path and body fields, correlation ids
- Missing key and disabled flag fail closed with no request
- Settings parsing, HTTPS enforcement, embedded-credential rejection, repr and
  redaction never expose the key
- Trusted scope: tenant/workspace mismatch, unapproved plan, tampered steps,
  digest mismatch, missing reviewer, missing/mismatched repository binding,
  non-GitHub repository, invalid base revision, invalid branch, and the
  dispatch-vs-read status gate (a running task can be read but not re-dispatched)
- Create: link persistence, idempotent second call, stale-link refusal,
  persistence failure marked ambiguous with the pending link, `ERROR` start task
  recorded as not success
- Parsing: `READY` without conversation id rejected, unknown statuses reported
  as unknown, session key never retained, batch id mismatch rejected, missing
  conversation returns `None`, pagination
- Failure mapping: timeouts (ambiguous only for `POST`), transport errors, 400 /
  401 / 403 / 404 / 409 / 422 / 429 / 5xx / unexpected status, non-JSON,
  malformed types, oversized body, redirect not followed
- Readiness: disabled, not configured, ready via a read-only request,
  unauthorized, unavailable
- Non-authority invariants on plan, link, and status records
