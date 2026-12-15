# Failed automation-job sweep policy

The autonomous Job Lifecycle Health Recovery loop continuously evaluates unhealthy
job states in `public.automation_jobs`. It marks expired active workers stale,
archives only provably unstarted expired scheduled work, and delegates terminal
`FAILED` rows to the checkpoint-safe sweep. Ambiguous publishing outcomes remain
held for reconciliation.

## Why this exists

`JobStatsService.health_check` derives the Job service verdict from
`status_counts` returned by `get_job_stats`:

| Signal | Healthy | Degraded | Unhealthy |
| --- | --- | --- | --- |
| `status_counts["FAILED"]` | `< 10` | `>= 10` | `>= 50` |
| `status_counts["STALE"]` | `< 5` | `>= 5` | `>= 20` |
| `status_counts["RETRY_PENDING"]` | `< 5` | `>= 5` | `>= 20` |
| `oldest_active_minutes` | `< 360` | `>= 360` | `>= 1440` |

`oldest_active_minutes` measures actual active states (`CREATED`, `QUEUED`,
`RUNNING`, `GENERATING`, `VALIDATING`, `RENDERING`, `READY`, `PUBLISHING`).
It excludes `STALE` and `RETRY_PENDING`, which have separate count thresholds.
The `active_jobs` and `today.active` fields also count live worker/queue states
only. A `FAILED` row affects the verdict through its status count. At `>= 9` failed
rows the service also emits an advisory
`director.automation_job_recovery.requested` event
(`HEALTH_RECOVERY_DISPATCH_FAILED`).

Removing failed rows alone is not sufficient. The lifecycle loop also detects
expired workers and cleans up expired, never-started scheduled rows. It does not
blindly clear `STALE` or `RETRY_PENDING` records; these remain subject to their
own recovery and reconciliation rules.

## Rules enforced by the RPC

`public.sweep_failed_automation_jobs(p_batch_size, p_after_updated_at, p_after_id)`
runs as `service_role` and is the only authority for eligibility.

1. A `FAILED` row is **never** restarted from step 1.
2. A `FAILED` row is **never** re-published.
3. A row returns to `QUEUED` only when a checkpoint proves an exact-step
   resume **and** an existing claim path executes it (see below).
4. A row whose external outcome may be ambiguous is preserved for
   reconciliation. It is never retried and never deleted.
5. Every other `FAILED` row is snapshotted into
   `public.automation_job_recovery_archive` and deleted in the same
   transaction.

The FAILED-only RPC leaves all non-FAILED statuses untouched. The broader
lifecycle loop handles only the additional cases described below.


## Full lifecycle health recovery

The scheduler runs these bounded operations on every recovery cycle:

1. `mark_expired_active_automation_jobs_stale(15, 25)` marks only old
   `RUNNING`, `GENERATING`, `VALIDATING`, `RENDERING`, and `PUBLISHING` workers as
   `STALE`. It never retries or deletes them. The status change means the
   worker heartbeat expired; it does not claim that an external publish did
   not happen.
2. `sweep_failed_automation_jobs(...)` applies the checkpoint-safe FAILED
   policy below.
3. `sweep_expired_unstarted_scheduled_jobs(25, 360)` archives old
   `CREATED`/`QUEUED` scheduled content jobs only when they have zero
   attempts, no start/completion/decision/result/provider ID, no workflow
   checkpoint, and no publish outbox, action outbox, or external ledger entry.
   It retains the complete job snapshot and the original idempotency key.
4. `STALE` and `RETRY_PENDING` jobs are not removed merely to make health
   green. They remain visible for their specific recovery/reconciliation
   workflows. A stale publishing checkpoint is never blindly replayed.

The unstarted-job archival RPC fails closed if any required evidence surface is
missing. A query failure aborts the transaction; absence is never inferred from
an unavailable evidence table. Both lifecycle RPCs are service-role-only,
bounded, and use `FOR UPDATE SKIP LOCKED` where rows are mutated.

The stats RPC counts `STALE` and `RETRY_PENDING` independently and excludes
them from `oldest_active_minutes`. This prevents a quarantined job from being
misreported as a live worker while preserving the explicit stale/retry backlog
thresholds.

## Exact-step resume proof

`public.failed_job_checkpoint_resume_block_reason(job, checkpoint)` returns
`NULL` only when all of the following hold:

- checkpoint belongs to the same `automation_job_id`, `workspace_id`,
  `brand_id`, `automation_job_pk`, and (when present) `idempotency_key`;
- `checkpoint_version = 1` and `version >= 1`;
- `status = 'in_progress'` (not `held`, not `completed`);
- `current_step_state = 'failed'` (not `running`: a worker may be executing);
- `step_order` is a non-empty ordered list and `completed_steps` is an exact
  prefix of it;
- `last_completed_index` / `next_step_index` are contiguous,
  `next_step_index = last_completed_index + 1`, and the cursor is not at the
  end of the workflow;
- `last_completed_step` and `next_step` match the recorded order;
- `step_outputs` covers only completed steps and every completed step is
  restorable (`_checkpoint_restorable != false`);
- no external action is `starting`, `handed_off`, or `uncertain`, and a
  `confirmed` action is only tolerated for a step that is already durably
  complete (it is never replayed);
- no `publish_outbox`, `action_outbox`, or `external_execution_ledger` row
  references the job or its idempotency key;
- `automation_jobs.attempt_count >= 1` so the claim path runs in resume mode;
- `attempt_count < max_attempts`, which bounds resume attempts.

Exactly one checkpoint may exist per job. Two checkpoints mean SQL cannot tell
which workflow the worker will run, so the row is held.

`workflows/checkpointing.py` remains the final gate at execution time. If a
resume proof is wrong, the coordinator holds the job
(`CHECKPOINT_HOLD`) instead of replaying it.

### Claim-path constraint

A proven resumable row is only queued when `source='manual'` and
`workflow_type='manual_publish'`, because that path claims `QUEUED` jobs and
always builds the checkpoint coordinator. Scheduled content jobs are drained by
`brand_scheduler`, which would park a `QUEUED` row forever, so a resumable
scheduled row is **held** (`protected_resume_without_claim_path`) for operator
reconciliation rather than queued.

## Reason codes

Stable, payload-free codes are returned in `reason_counts` and stored in
`automation_job_recovery_archive.archive_reason_code`.

Archived (`archived:<code>`): `checkpoint_absent`, `automation_job_pk_mismatch`,
`invalid_version`, `checkpoint_step_state_not_failed`,
`checkpoint_step_identity_invalid`, `checkpoint_cursor_invalid`,
`last_completed_index_out_of_range`, `cursor_not_contiguous`,
`checkpoint_cursor_at_end`, `completed_steps_not_prefix`,
`last_completed_step_mismatch`, `next_step_mismatch`,
`step_outputs_for_incomplete_step`, `external_action_state_for_unknown_step`,
`job_attempt_budget_exhausted`.

Protected (`protected:<code>`): `checkpoint_held`,
`checkpoint_ambiguous_in_flight`, `checkpoint_ambiguous_multiple`,
`checkpoint_not_in_progress`, `checkpoint_state_invalid`,
`external_action_ambiguous`, `external_action_evidence_present`,
`checkpoint_not_restorable`, `idempotency_key_mismatch`,
`job_attempt_count_missing`, `unsupported_checkpoint_version`,
`job_snapshot_invalid`, `external_action_reconciliation`,
`resume_without_claim_path`, `archive_conflict`.

Queued (`queued:<code>`): `checkpoint_resume`.

## Bounded, paginated drain

Each RPC call locks at most `p_batch_size` rows (1..100) with
`FOR UPDATE SKIP LOCKED` and scans forward from
`(p_after_updated_at, p_after_id)`. `has_more` and `next_cursor` let the caller
page. The Python drain runs repeated calls so no single transaction grows with
the backlog, and stops when:

- `has_more` is false;
- a batch scans zero rows (lock contention or nothing left past the cursor);
- the per-drain caps are reached (`MAX_BATCHES_PER_DRAIN`,
  `MAX_ROWS_PER_DRAIN`).

Protected rows advance the cursor, so a prefix of protected rows cannot starve
older archivable rows.

## Startup behaviour

`services/failed_job_sweep_scheduler.py` starts a single loop from the
application lifespan. The **first drain runs immediately** (no boot delay).
Later drains repeat every `KDO_FAILED_JOB_SWEEP_INTERVAL_SECONDS`
(default 300, clamped to 60..3600).

Environment:

| Variable | Default | Meaning |
| --- | --- | --- |
| `KDO_FAILED_JOB_SWEEP_ENABLED` | `true` | Set to `false` to disable the loop |
| `KDO_FAILED_JOB_SWEEP_INTERVAL_SECONDS` | `300` | Delay between drains |

Logs are stable and payload-free:

- `automation_job_sweep_batch_completed requeued= archived= protected= scanned= has_more=`
- `automation_job_sweep_drain_completed batches= scanned= requeued= archived= protected= drained= reasons={...}`
- `autonomous_failed_job_sweep_failed error_class=...`

## Rollout (staging)

1. Apply the checkpoint-safe sweep migration and
   `migrations/20261215170000_autonomous_job_lifecycle_health_recovery.sql`.
   The latter adds the unstarted-job archive and expired-worker RPCs and
   corrects the active-age metric.
2. Deploy the service. The first lifecycle recovery cycle runs immediately.
3. Verify:
   - `select count(*) from public.automation_jobs where status='FAILED';`
     drops below 10 (degraded threshold) and, if the historical backlog was
     large, below 50 (unhealthy threshold);
   - `select archive_reason_code, count(*) from public.automation_job_recovery_archive group by 1;`
   - `select count(*) from public.automation_jobs where status='FAILED' and last_error_code='STALE_JOB';`
     must not drop: those rows are protected;
   - `GET /health/detailed` reports `healthy` for the job component when no
     `STALE`/`RETRY_PENDING`/aged-active backlog remains;
   - logs show one `drain_completed` line at boot with
     `reasons={archived:checkpoint_absent: N, ...}`.
4. No row is requeued unless it is a manual job with a proven checkpoint.

## Limitations

- A resumable `FAILED` row for a scheduled workflow is held, not resumed,
  because no claim path executes it. This is reported as
  `protected:resume_without_claim_path` and needs an operator or a follow-up
  claim-path change.
- Resume is capped by `attempt_count < max_attempts`, so a job whose failed
  step keeps failing is archived after the attempt budget rather than looping.
- The checkpoint lookup is tenant-scoped and cannot verify the checkpoint's
  `workflow_name` against the job's platform. A mismatched name is caught by
  the coordinator at execution time (hold, never replay).
- The archive keeps the full job snapshot plus the checkpoint snapshot, so
  deleting a row never destroys resume or provider evidence.

## Tests

- `tests/test_failed_job_sweep.py` - bounded RPC, cursor, drain pagination,
  no-progress stop, caps.
- `tests/test_failed_job_sweep_scheduler.py` - service-role client, immediate
  first drain, cursor carry-over, interval bounds, idempotent start/stop.
- `tests/test_failed_job_sweep_migration.py` - static policy contract of the
  checkpoint-safe FAILED sweep.
- `tests/test_job_lifecycle_health_recovery_migration.py` - fail-closed
  lifecycle cleanup, stale marking, and active-age metrics.
- `tests/test_failed_job_sweep_checkpoint_postgres.py` - disposable
  PostgreSQL behaviour: archive/remove, exact-step resume, protected
  ambiguity, identity/corruption, archive conflict, concurrency, pagination,
  privileges, health recovery. Requires
  `KDO_FAILED_JOB_SWEEP_TEST_POSTGRES_DSN` pointing at a disposable database
  whose name contains `test` (the fixture resets `public`).
- `tests/test_job_service_health_failed_backlog.py` - the health predicate.
