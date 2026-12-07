# KDO WP2 Defect Register

Status: open items are non-blocking for WP3. The WP2 branch at `56451b5` is
preserved and was not modified by WP3.

## Closed by WP3

### Blank/whitespace decision ids could reach execution

WP2 identified that `ActionKernel` used truthiness for `decision_id`. A value
such as `"   "` could count as present even though it authorizes nothing.

WP3 closes the execution bypass:

- `services/decision_context.py` normalizes decision ids.
- `ActionKernel._build_intent()` and inline `execute()` normalize the value.
- Inline execution, durable enqueue, worker drain, and memory approval treat a
  blank value as absent.
- `Director.execute_capability()` refuses an `action_kernel` capability without
  a non-blank decision id.
- `MissionExecutionAuthority` refuses a governed mission task without a
  non-blank decision id.

Residual: the DB `approve()` path still uses a NULL-only filter. A legacy row
whose stored `decision_id` is whitespace can be marked approved by that path.
It still cannot execute: `process_outbox_row()` rebuilds the intent through
`_build_intent()`, normalizes the value to `None`, and holds the row. This is a
semantic inconsistency, not an execution authorization bypass.

## Open, non-blocking

### Unfenced governance/approval hold writes in the durable drain

`ActionKernel.process_outbox_row()` writes `governance_required` and
`approval_required` hold states through `_update_intent()` without an
owner/lease predicate. A stale worker that lost its lease could overwrite a
newer owner's terminal state with a hold status. The execution path is still
protected by the claim/lease and the `governance_required` re-check, but the
write is not fenced.

Suggested hardening: make hold transitions lease-fenced in the same way as the
claim/finalization path, or route them through a DB RPC that checks
`lease_token` and `status = 'processing'`.

### DB approval blank-string guard

The DB `approve()` path filters only `decision_id IS NOT NULL`. It does not
pre-select and reject `''` or whitespace. The memory path now rejects those
values. Suggested hardening: pre-select the row under the workspace/intent
predicate and normalize/reject a blank decision before the update, or add a DB
constraint/function that enforces the same rule.

### Drainer deployment evidence is incomplete

`workers/runtime.py` starts the Action Outbox drainer only when `mode` is
`workers` or `full`. The root `Procfile` worker is
`python -m services.kdo_engineering_worker_process`, which is the disabled
Engineering Worker, not `workers/runtime.py`. There is no `render.yaml` in the
repository, and the Dockerfile runs Honcho with the root Procfile. Repository
evidence therefore does not prove that the Action Outbox drainer is deployed in
production.

This is an acceptance gap, not a WP3 code defect. Resolving it requires an
authorized deployment/topology decision: add a dedicated drainer process or
explicitly wire the existing worker entrypoint. Do not infer a Render service
that is not represented in the repository.

### Staging/DB acceptance evidence

WP2/WP3 unit and fake-store tests are green. The following remain unverified in
this workspace and are not claimed as passed:

- applying the outbox/mission migrations to a staging database;
- running the drainer against a real Supabase/Postgres instance with two
  concurrent workers;
- production Render worker topology and shutdown behavior;
- end-to-end provider receipt reconciliation after a real drain.

These require an authorized environment and are intentionally outside the
no-migration/no-deploy boundary of this work.
