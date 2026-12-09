# Action Outbox Drainer Runbook (WP2)

Status: implemented in source; **not enabled in any deployed environment**.
Enabling the drainer executes governed actions and is an owner-approved
deployment step.

## What it does

The drainer claims durable rows from `public.action_outbox` and executes each
governed `ActionIntent` through the Action Kernel. Publishing keeps its own
separate `publish_outbox` drainer; this runbook is only about `action_outbox`.

## Ownership model

Two independent fences prevent duplicate concurrent execution:

1. **Database row lease** (`claim_action_outbox`, migrations 045/047/058).
   Each claim writes `lease_owner`, a unique `lease_token`, and
   `lease_expires_at`. `renew_action_outbox_lease` and `finalize_action_outbox`
   both require `status = 'processing' AND lease_token = p_lease_token`, so a
   stale owner is fenced out even if its process is still alive.
2. **Process owner guard** (`services/action_outbox_worker.py`).
   `ActionOutboxWorker.run` acquires a module-level owner before looping and
   raises `RuntimeError` if another loop already owns the interpreter.

Stale-owner recovery is bounded by the lease: a row whose `lease_expires_at`
has passed becomes claimable again, and the previous token can no longer
finalize or renew it.

## Idempotency and receipts

The kernel executes through the Execution Ledger keyed by the intent's
`idempotency_key`, so a replayed intent returns the persisted outcome instead of
calling the provider twice. Finalization is token-fenced; a finalize that loses
the lease is reported as `uncertain` (reconciliation required), never as a false
success. Provider success without a concrete object ID is downgraded to
`uncertain`.

## Governance hold status

`action_outbox.status` has a CHECK constraint (migration 046) that does not
include `governance_required`. A governance hold (governed intent with no
`decision_id`) is persisted as the allowed, non-executable `approval_required`
status with a NULL `decision_id`. The kernel still returns
`governance_required` to callers and `approve()` rejects decision-less holds.
No invalid status is written and no schema change is required.

Every governed durable row is revalidated through
`DecisionGate.require_for_action()` after lease ownership is established and
immediately before the executor can invoke the handler. Approval metadata and
a non-blank `decision_id` are not authority. The decision must exist, be
approved, be active (not revoked/consumed/expired), and be bound to the
contract's `decision_action` (or action type) and workspace. A handler
parameter `decision_id`, when present, must match the intent's authoritative
decision. `approve()` runs the same validation before promoting a row to
`pending`, and execution revalidates so a decision revoked after approval still
fails closed. Decision holds are lease-fenced and clear the approval flag.

## Lifecycle

- **Polling**: `KDO_ACTION_OUTBOX_POLL_SECONDS` (default 2s), one bounded batch
  (`KDO_ACTION_OUTBOX_BATCH_SIZE`, default 20, max 100) per cycle.
- **Concurrency**: `KDO_ACTION_OUTBOX_MAX_CONCURRENCY` (default 1, max 16).
- **Retry/backoff**: a failed claim/cycle is logged and retried after
  `KDO_ACTION_OUTBOX_ERROR_BACKOFF_SECONDS` (default 5s, capped at 60s). The loop
  never exits on a transient database error.
- **Graceful shutdown**: on SIGTERM/SIGINT the loop stops claiming new rows and
  finishes the already-claimed batch. A hard kill is still safe: the lease
  expires and the row is reclaimed, with the execution ledger resolving whether
  the side effect happened.

## Running it

```bash
ENVIRONMENT=production python -m workers.action_outbox
```

Requires the service-role Supabase client. The process fails closed if no
durable database is configured. It writes `/tmp/kdo-runtime-heartbeat.json`
(override with `KDO_HEARTBEAT_FILE`) for non-HTTP health probes; the shared
`scripts/worker_health.py` probe understands that file.

Do not run it in the Gunicorn web process, and do not start it from
`lifecycle.py` or `main.py`. A structural test enforces both invariants.

## Deployment note (not applied)

The default `Procfile` (used by the Docker `honcho` supervisor) runs only `web`
and the inert engineering worker, so the drainer does not run today. To enable
it, an owner must add an explicit process after approval, for example:

```
action-outbox: python -m workers.action_outbox
```

No such line is present in this change. Alternatively, the existing
`SERVICE_MODE=workers` process (`python -m workers.scheduler_worker`) already
starts the same guarded drainer.

## WP6 follow-up (out of scope here)

- Worker readiness/health reporting beyond the heartbeat file: a `/health`
  surface or a supervised readiness signal for the dedicated process.
- Operator dashboards/alerts for lease expiry rate, `reconciliation_required`
  backlog, and drainer liveness.
- Deployment topology decision (dedicated Procfile process vs. the existing
  `SERVICE_MODE=workers` process) and its acceptance evidence.

## Verification

`tests/reliability/test_wp2_action_outbox_drainer.py` covers exactly-one-owner,
duplicate-claim prevention, lease expiry/recovery and stale-token fencing,
graceful shutdown, bounded concurrency, retry resilience, and the "no drainer in
the web process / default Procfile" invariants.
`tests/reliability/test_wp3_durable_outbox_decision_authorization.py` covers
forged, missing, malformed, expired, revoked, wrong-action, and cross-workspace
decisions; blank/whitespace ids; gate exception/unavailable; approval-path
rejection; post-approval revocation; lease-fenced holds; and the positive valid
decision path. These are unit-level guarantees; they do not by themselves
certify production draining.
