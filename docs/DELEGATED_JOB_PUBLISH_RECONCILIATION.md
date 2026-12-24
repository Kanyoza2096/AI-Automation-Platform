# DELEGATED job publish reconciliation

A scheduled `content_publish` slot is handed to Director as a `DELEGATED`
automation job. `DELEGATED` means *the scheduler handed the slot off*; it is not
publication. Only a confirmed external publication may close the slot as
`PUBLISHED`.

This document records the identity chain that binds a publish receipt to one
exact job/mission/handoff, and what is deliberately left to an operator.

## Identity split (this is intentional)

Two durable identities name the same job, and they are used on different
surfaces:

| Surface | Field | Value |
| --- | --- | --- |
| `automation_jobs` | `id` | primary key (`job_...`) |
| `automation_jobs` | `job_id` | public id (`pub_YYYYMMDD_xxxxxxxx`) |
| `automation_jobs` | `idempotency_key` | slot key (`<brand>-<date>-<hour>-content`) |
| job `result.director_delegation` | `idempotency_key` | `scheduled-content:<slot key>` |
| `publish_outbox` (Director handoff) | `automation_job_id` | **`automation_jobs.id` (PK)** |
| `publish_outbox` (Director handoff) | `idempotency_key` | **`director-mission-publish:<mission>`** |

The outbox publish key is the mission identity, not the job slot key. A
reconciler must **not** compare `publish_outbox.idempotency_key` to
`automation_jobs.idempotency_key`; they are different by design.

## Receipt binding chain

A `publish_outbox` row may close a `DELEGATED` job only when every link below
holds. The receipt dict is an identifier, never authority: the durable row is
re-read and re-checked.

1. **Receipt shape** - exactly `outbox_id`, `status`, `platform_post_id`,
   `workspace_id`, `brand_id`, `idempotency_key`, `automation_job_id`.
2. **Receipt vs job** - status `published`, provider post id present and equal
   to the transition, workspace and brand equal to the job, and
   `automation_job_id` one of `{job.id, job.job_id}`.
3. **Job delegation is self-consistent** - `result.director_delegation` exists,
   its `idempotency_key` is exactly `scheduled-content:<job.idempotency_key>`,
   and its `request_id`/`correlation_id` are present. A job without a recorded
   delegation cannot be closed.
4. **Durable row vs job** - re-read by `id` inside the workspace; workspace,
   brand, status, post id and `idempotency_key` agree with the receipt;
   `automation_job_id` is one of the job's identities.
5. **Durable row is this mission's handoff** -
   `payload.director_handoff` is present; its `action_parameters` carry the
   same workspace/brand; `handoff.mission_id == action_parameters.mission_id`;
   `publish_outbox.idempotency_key == "director-mission-publish:" + mission_id`;
   `action_parameters.idempotency_key` equals that same key; and
   `action_parameters.correlation_id` equals the job's recorded delegation
   `correlation_id`.

Link 5 is what stops a valid-looking published row for **another job or another
mission in the same workspace+brand** from closing this slot. The correlation id
is derived deterministically from the scheduled request that created both the
job delegation and the mission, so it uniquely names this handoff.

## Crash-window recovery

If the provider published and the outbox row is durably `published` but the job
write never happened, the job stays `DELEGATED`. `JobService
.reconcile_delegated_from_durable_outbox(job)` recovers one such job safely:

- it is **per job** and never bulk-updates;
- it never claims, publishes, or replays - it only re-reads the outbox and
  performs the normal `DELEGATED -> PUBLISHED` compare-and-set;
- it uses the same exact-join + idempotency binding as the live reconciler;
- it holds (returns a reason, no write) when there is no published row, more
  than one published row, any `pending`/`processing`/`uncertain` row, or a row
  that fails the binding.

The existing in-process path (`PublishOutbox._reconcile_published_job`) already
re-reads the durable row; the recovery method is the operator/one-shot entry
point for rows stranded by a crash between durable finalization and the job
write.

## Deferred, operator-held conditions

These are intentionally **not** auto-resolved and must be reviewed by an
operator:

- A `DELEGATED` job whose only published outbox row fails the mission/handoff
  binding (for example, an older row with no `director_handoff`, or a handoff
  whose `action_parameters.correlation_id` was not propagated). The reconciler
  holds it rather than guessing.
- A `DELEGATED` job with more than one published outbox row, or with a
  concurrent `uncertain`/`processing` row.
- A published outbox row whose job cannot be resolved unambiguously by either
  identity inside the tenant.

No bulk SQL update, no re-publish, and no relabeling of `outcome_unknown` is
permitted to shortcut these.

## SQL lifecycle recovery predicates

The historical sweep/recovery functions checked side-effect evidence with

```sql
p.automation_job_id = j.job_id OR p.idempotency_key = j.idempotency_key
```

which matches the public `job_id` and the slot key but **not** a Director
hand-off row (`automation_job_id = j.id`, key
`director-mission-publish:<mission>`). The same PK/public-id split applies to
`action_outbox.parameters->>'automation_job_id'`.

Today every affected sweep's state filter excludes `DELEGATED`, and a PK-bound
outbox row only exists for a `DELEGATED` job, so this cannot currently archive a
delegated slot. It is a latent defence-in-depth gap if a future change makes a
PK-bound job reachable by a sweep.

`migrations/20261222120000_pk_aware_lifecycle_recovery_evidence.sql` proposes an
additive fix: it only re-creates the affected functions with
`IN (job_id, id)`. It changes no table, status filter, data, or authority. It
was **not applied** by the authoring agent; review and apply it separately.

## Preserved invariants

- Director admission/dispatch is not publish authorization.
- A model/provider completion is not task verification.
- Nothing here publishes; reconciliation only records an external fact.
- `outcome_unknown` is never relabeled success.
