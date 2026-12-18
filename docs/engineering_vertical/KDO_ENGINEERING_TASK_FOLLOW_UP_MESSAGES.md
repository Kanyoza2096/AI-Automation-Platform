# KDO Engineering Console — Task Follow-up Messages

**Status:** Implementation on a feature branch. Not merged, deployed, or activated.

## Why this exists

The conversation-first engineering workspace records ordinary follow-up notes. Until now the backend exposed task creation, detail, events, plan, decision, repository binding, and build-admission routes only, so a follow-up had no durable backend home and could only live in browser state. This contract gives follow-ups a real, authenticated, workspace-scoped backend record without inventing an agent response.

## API contract

`POST /api/v1/engineering/console/tasks/{task_id}/messages`

Authentication: an authenticated **workspace operator** (`require_workspace_operator`). Workspace and actor identity come from the authenticated request and, when present, the KCPG-signed context envelope. The body cannot supply tenant, workspace, actor, task status, revision, approval, or delivery state.

Request body:

| Field | Required | Rules |
|---|---|---|
| `message` | yes | string, trimmed length 1–4000, no NUL bytes |
| `idempotency_key` | no | string, trimmed length ≤200. Omitted/blank keys are server-generated, which disables replay detection for that call. |

Success (`202 Accepted`):

```json
{
  "task_id": "...",
  "workspace_id": "...",
  "status": "accepted",
  "message_id": "...",
  "correlation_id": "...",
  "idempotency_key": "...",
  "sequence_no": 12,
  "replayed": false,
  "task_status": "proposed",
  "task_revision": 3,
  "repository_ref": "https://github.com/owner/repo.git",
  "base_revision": "<40-64 hex commit>",
  "delivery": {
    "status": "recorded_pending_consumer",
    "consumer": null,
    "dispatched": false,
    "retryable": false,
    "detail": "No engineering follow-up consumer is wired..."
  },
  "agent_dispatched": false,
  "consumer_integration": "not_wired",
  "approval_triggered": false,
  "execution_started": false,
  "recorded_at": "..."
}
```

`status` is `queued` only when a real consumer accepted the message into its queue; otherwise it is `accepted` (durably recorded). `approval_triggered` and `execution_started` are invariantly `false`.

Errors:

| Status | Detail | Meaning |
|---|---|---|
| 401 | `unauthorized` | Missing/invalid credentials |
| 403 | `workspace_operator_required` | Authenticated but insufficient role |
| 403 | `authenticated_operator_identity_required` | No trusted operator identity on the request |
| 404 | `engineering_task_not_found` | Task does not exist **in this workspace** (cross-tenant ids are not distinguished) |
| 409 | `{"error":"engineering_follow_up_rejected","reason":"engineering_task_terminal_state","retryable":false}` | Task is completed/failed/cancelled |
| 409 | `engineering_task_revision_or_workflow_conflict` | Idempotency key reused with a different message/actor, or a persistence CAS conflict |
| 422 | `message_required_max_4000_characters` | Missing/blank/oversized/non-string/NUL message |
| 422 | `idempotency_key_exceeds_max_length` | Key longer than 200 characters |
| 422 | `invalid_engineering_task_id` | Malformed task id |
| 429 | `engineering_follow_up_limit_reached` | Per-task follow-up budget (200) exhausted |
| 429 | `rate_limited` | Canonical limiter: 30 requests/minute |
| 503 | `engineering_event_persistence_failed` | Message persisted but its audit event failed; retry with the same idempotency key |
| 503 | `engineering_persistence_or_provider_unavailable` | Provider/DB unavailable |
| 502 | `invalid_engineering_follow_up_response` | Provider returned an untruthful/incomplete projection |

## Delivery semantics

A follow-up is **never** silently approved or executed. Delivery is delegated to an explicitly injected consumer:

| `delivery.status` | `agent_dispatched` | Meaning |
|---|---|---|
| `recorded_pending_consumer` | `false` | Durable and audited; no consumer is wired, so it has not reached an agent |
| `queued` / `dispatched` | `true` | A real consumer accepted the message |
| `dispatch_failed` | `false` | Durable, but the consumer failed; `retryable: true`. Retry with the same idempotency key to attempt delivery again without duplicating the message |

## Security boundaries

- Authentication and workspace-operator role are enforced before the provider is called.
- Every read and write is scoped by `(tenant_id, workspace_id, task_id)`; a cross-workspace task id returns 404, not an existence oracle.
- A trusted actor identity is required; the literal fallback `authenticated_user` is rejected.
- Idempotency: `UNIQUE (tenant_id, workspace_id, task_id, idempotency_key)`. Same key + same body + same actor is a replay (no duplicate row/event). Same key + different body/actor is a conflict.
- Size limits: message ≤4000 characters, idempotency key ≤200, 200 messages per task. Rate limit: 30/minute via the canonical `RateLimiter`.
- The endpoint never creates a task, never mutates the task status/revision, never changes the pinned repository revision, never writes to `kdo_engineering_build_jobs`, and never calls plan generation, plan review, or build admission.
- Approval remains a separate, explicit, revision-bound decision (`POST .../decision`), and build admission remains a separate governed action (`POST .../build/admit`).

## Persistence and audit

- Migration `229_kdo_engineering_task_messages.sql` adds `public.kdo_engineering_task_messages` (RLS enabled; `service_role` only; FK to `kdo_engineering_tasks`).
- Each durable message emits exactly one `follow_up_message_recorded` event into the existing hash-chained `kdo_engineering_console_events` ledger, carrying `message_id`, `correlation_id`, the message text, its digest, `base_revision`, and `approval_triggered: false` / `execution_started: false`.
- Delivery attempts emit `follow_up_message_dispatched` or `follow_up_message_dispatch_failed` events. Consumer exception text is never persisted or returned; only a bounded error code is recorded.
- The message row stores `event_sequence_no` so a retry after an event-persistence failure re-attempts the audit append instead of duplicating the message or claiming success.

## Consumer integration remaining

No existing engineering continuation handler can safely consume an operator follow-up:

- The dynamic planner (`services/kdo_engineering_phase16_11_planner.py`) only decomposes a `PROPOSED` task into a plan; it takes no conversation message and would silently re-plan the task if reused here.
- The build queue (`kdo_engineering_build_jobs`) is reserved for Council/Action-Kernel-admitted builds; enqueuing a note there could start execution.
- There is no agent conversation/inbox consumer in the backend.

So the narrow contract is implemented, and delivery is wired through an optional dispatcher injected into `PostgresEngineeringConsoleProvider(follow_up_dispatcher=...)`. The dispatcher must expose:

```python
class FollowUpDispatcher:
    def dispatch(self, *, task: dict, message: dict, workspace_id: str, actor_id: str) -> dict:
        # task: task_id, workspace_id, status, revision, objective, repository_ref, base_revision
        # message: message_id, body, correlation_id, actor_id
        # return {"status": "queued" | "delivered", "consumer": "<name>"}
        ...
```

Until a real consumer is composed, `capabilities` reports `follow_up_dispatch: false` and a limitation stating follow-ups are recorded but not delivered to an agent. No production configuration, feature flag, worker setting, or secret is changed by this contract.

## Rollout

1. Apply migration 229 through the normal controlled migration process.
2. Deploy the backend; the endpoint is available whenever the engineering console provider is configured.
3. Optionally compose a real follow-up consumer and pass it as `follow_up_dispatcher`.

## Test coverage

`tests/engineering_vertical/test_phase16_14_follow_up_messages.py` covers authenticated success; unauthenticated/insufficient-role denial before the provider; signed-gateway workspace/actor binding; invalid and oversized input; missing trusted identity; unknown task (404); terminal-task typed conflict (409); per-task budget (429); persistence failure truthfulness (503); untruthful provider projection (502); durable persistence and event audit; task identity/revision/pin preservation with no duplicate task; proof that plan/decision/admission paths are never called; idempotent replay and key-reuse conflict; event-persistence retry recovery; dispatch success, failure, retry-without-duplicate, and invalid consumer result; capabilities truthfulness; message-repository scope isolation, event sequence, dispatch outcome, budget, and normalization bounds; and a real hash-chained event write through the PostgreSQL event boundary.
