# Persistent Workflow Checkpoints

## Purpose

A persistent workflow checkpoint is a durable resume cursor for one
`automation_jobs` row. It lets a job that failed at step N continue at step N
without re-running completed steps, but only when durable evidence proves that
replaying is safe.

The checkpoint is not a second orchestration engine. `workflows.base.Workflow`
still owns step ordering and execution. The checkpoint coordinator only answers
two questions:

1. Where may this attempt start?
2. May this attempt continue, or must the job be held?

## Safety invariants

- Completed steps are never invoked again.
- A missing checkpoint for a job that already started is a hold, never a
  restart from step 1.
- A corrupt, stale, or mismatched checkpoint is a hold.
- A worker that loses a compare-and-set race must hold. It must not retry with
  its stale view.
- An external-action step is repeated only when the checkpoint and the existing
  execution ledger/outbox prove it was not handed off.
- An ambiguous external outcome is a hold. It is never converted into a retry
  or a success.
- A held job is parked in `STALE` with `last_error_code='CHECKPOINT_HOLD'`.
  The failed-job sweeper only selects `FAILED`, so a checkpoint hold cannot be
  automatically requeued.
- The failed-job sweeper is the only automatic path that may move a `FAILED`
  row back to `QUEUED`, and only when the checkpoint proves an exact-step
  resume. See `docs/FAILED_JOB_SWEEP_POLICY.md`.

## Data model

Table: `workflow_checkpoints` (migration `231_workflow_checkpoints.sql`).

Key fields:

| Field | Meaning |
| --- | --- |
| `automation_job_id` | Workflow context `job_id` (`pub_*`), also used by `publish_outbox` and the execution ledger |
| `automation_job_pk` | `automation_jobs.id` primary key, for direct joins |
| `workspace_id`, `brand_id` | Tenant and brand scope |
| `workflow_name`, `workflow_fingerprint` | Workflow identity; the fingerprint is a SHA-256 of the ordered step names |
| `execution_id` | Correlation/execution identity for this run |
| `step_order` | Ordered step names at checkpoint creation |
| `completed_steps` | Prefix of completed/skipped step names |
| `last_completed_step`, `last_completed_index` | Last durable cursor position |
| `next_step`, `next_step_index` | Exact next step |
| `current_step_state` | `pending`, `running`, `completed`, `failed`, `skipped` |
| `step_outputs` | Bounded, secret-minimized continuation context and step outputs |
| `external_action_state` | Per-step `none` / `starting` / `handed_off` / `confirmed` / `uncertain` / `failed_not_executed` |
| `version` | Compare-and-set version; every successful update increments it |
| `status` | `in_progress`, `completed`, `held` |
| `hold_reason`, `hold_code` | Bounded operational hold evidence |

`step_outputs` never contains secret-named keys or raw media bytes. Strings,
lists, dicts, and total payload size are bounded. A step whose context cannot be
restored faithfully is marked non-restorable and the job is held instead of
resumed with partial state.

## Write protocol

For every step:

1. `before_step` performs one compare-and-set:
   - `current_step_state='running'`
   - cursor points at this step
   - attempt count increments
   - for an external-action step, `external_action_state[step]='starting'`
   If this write fails, the step is not executed.
2. The existing step implementation runs.
3. On success, `after_step_success` performs one compare-and-set:
   - append the step to `completed_steps`
   - advance the cursor
   - persist bounded context/output
   - mark the external action `confirmed`
   If this write fails after execution, the job is held. It is not replayed.
4. On failure, `after_step_failure` persists the failure state. External-action
   failures are classified:
   - provably pre-provider -> `failed_not_executed` (safe to retry the step)
   - anything else -> `uncertain` and `status='held'`
5. A crash while `current_step_state='running'` is detected on the next
   attempt and held as ambiguous.

A single-row `UPDATE ... WHERE version = expected` is atomic in PostgreSQL, so
two workers cannot both advance the same checkpoint.

## Exact-step continuation

`Workflow.execute_async(..., checkpoint=coordinator)` calls
`coordinator.prepare(context)` before the step loop. `prepare` validates the
checkpoint and returns the exact `next_step_index`. Steps before that index are
not invoked. Their outputs are reconstructed from `step_outputs` and prepended
to the `WorkflowResult` as evidence, so downstream consumers still see the
selected topic and publish receipt without re-executing anything.

## External actions

`PublishStep` and `PublishArticleStep` declare `external_action=True`.

Before executing them, the coordinator:

1. refuses if the checkpoint state is `starting`, `handed_off`, `uncertain`, or
   `confirmed`;
2. queries the existing durable evidence:
   - `publish_outbox` by `automation_job_id` and idempotency key
   - `action_outbox` by `parameters->>'automation_job_id'`
   - `external_execution_ledger` by idempotency key when available
3. holds on `succeeded`, `handed_off`, `uncertain`, or `unknown` evidence;
4. executes only on `none`.

The Action Kernel and Execution Ledger remain the idempotency boundary for the
actual provider call. The checkpoint does not create a second ledger.

## Hold reasons

Typical hold codes:

- `checkpoint_missing_for_prior_execution`
- `checkpoint_integrity_failed`
- `checkpoint_already_completed`
- `checkpoint_ambiguous_in_flight`
- `checkpoint_concurrent_advance`
- `checkpoint_write_failed_after_step`
- `checkpoint_not_restorable`
- `external_action_already_succeeded`
- `external_action_already_handed_off`
- `external_action_evidence_unavailable`
- `external_action_ambiguous`
- `checkpoint_store_unavailable`

## Legacy jobs and compatibility

- A brand-new job with no checkpoint starts at step 1 normally.
- A job with `attempt_count > 0` (or an explicit resume request) and no
  checkpoint is held. It is never restarted from step 1.
- Jobs that were created before this capability keep their existing behavior
  until checkpointing is enabled. Once enabled, only jobs that have a checkpoint
  can resume exactly; older in-flight jobs are held for reconciliation.
- The synchronous `Workflow.run()` path used by the legacy post scheduler is
  unchanged and is not checkpointed. It has no durable automation-job identity.

## Rollout

1. Apply migration `231_workflow_checkpoints.sql` in staging first.
2. Enable `KDO_WORKFLOW_CHECKPOINTS_ENABLED=true` for the worker service only.
3. Observe `GET /api/v1/jobs/{job_id}/checkpoint` and checkpoint hold codes.
4. Keep the flag off for any deployment that has not applied the migration.

The flag is off by default and does not change any existing feature flag or
retry threshold.

The failed-job sweeper reads `workflow_checkpoints` (read-only) to decide
whether a `FAILED` row may be resumed. It never writes a checkpoint, never
clears a hold, and never restarts a job from step 1. See
`docs/FAILED_JOB_SWEEP_POLICY.md`.

## Operational visibility

`GET /api/v1/jobs/{job_id}/checkpoint` requires a concrete authenticated
workspace binding. If the binding is missing it fails closed with `403`; a job
whose workspace does not match the binding is masked as `404`.

It returns bounded checkpoint summaries:

- cursor, status, version, attempt count
- completed step count and step count
- external-action state names
- stable `hold_code` / `last_error_code` and `has_error_diagnostics`
- `legacy_job_without_checkpoint` when a started job has no checkpoint

It never returns `step_outputs`, context values, captions, evidence text,
provider credentials, raw exception text, `hold_reason`, or `last_error`.

## Diagnostics

Stored `last_error` / `hold_reason` values are generic, sanitized diagnostics,
never raw exception payloads. Step failures persist only a stable error code and
a message of the form `step '<name>' failed (code=<code>)`. Hold persistence uses
`Workflow checkpoint held (<code>)`. Diagnostic codes are bounded to a safe
character set before storage. Raw exception text is not persisted because it can
contain credentials, signed URLs, captions, or provider response payloads.

## Dependency on PR #761

This work is independent and lives on its own branch/PR. It assumes PR #761's
safe queued-drain removal lands separately. This capability does not modify the
retry thresholds or any queued-drain behavior, and it never makes a scheduler
auto-replay an old `QUEUED` or `CREATED` job. A checkpoint hold uses `STALE` +
`CHECKPOINT_HOLD`, which no automatic requeue path selects.

The separate failed-job sweep correction consumes these checkpoints as
read-only resume evidence; it is documented in
`docs/FAILED_JOB_SWEEP_POLICY.md` and does not change any checkpoint write
path.

## Limitations

- Raw media bytes are never persisted. A byte-backed media artifact without a
  URL is not resumable; the job is held.
- A URL-backed media artifact is stored as its URL so a publish can resume
  without bytes. If that URL is signed or short-lived, treat the checkpoint row
  as sensitive: access is restricted to `service_role`, and the API summary
  never returns the URL.
- Content and evidence snapshots are bounded. Oversized or truncated state is
  marked non-restorable and held.
- The checkpoint proves workflow-step completion, not provider success. Provider
  success still comes from the existing execution ledger/outbox.
- A checkpoint cannot make an ambiguous external outcome safe. It can only
  prevent replay and surface the hold.
