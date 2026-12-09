# Phase F / Sprint 5 — Multi-process deploy

## Modes

| SERVICE_MODE | Role |
|--------------|------|
| `full` | Everything in one process (dev) |
| `api` | HTTP edge, body/timeline/slo routes |
| `core` | Director, Meta, Condition, Autonomous loop, SLO alerter |
| `workers` | BrandSchedulers, TaskQueue, publish outbox drainer |
| `chaos` | Staging drills only — blocked in production |

## Run

```bash
# Single process (dev)
SERVICE_MODE=full uvicorn main:app --reload

# Split (prod)
SERVICE_MODE=api ENVIRONMENT=production uvicorn main:app --host 0.0.0.0 --port 8000
SERVICE_MODE=core ENVIRONMENT=production python -m workers.brain
SERVICE_MODE=workers ENVIRONMENT=production python -m workers.scheduler_worker
```

Or: `docker compose -f deploy/docker-compose.production.yml up -d`

## Shared state

- Same Supabase (jobs, outbox, organism_state, plans)
- Same secrets (`MASTER_API_TOKEN`, `ENCRYPTION_KEY`, social tokens)
- Optional Redis for cross-process event fan-out

## SLO alerts

```bash
export SLO_ALERT_WEBHOOK_URL=https://hooks.slack.com/services/...
export SLO_ALERT_COOLDOWN_SECONDS=300
export SLO_ALERT_ENABLED=true
```

## Weekly report

```bash
curl "$HOST/api/v1/reports/workspace/$WS?window_days=7" \
  -H "Authorization: Bearer $TOKEN"
```

On shutdown: `persist_all_organisms()` (species_scale).

## Action Outbox drainer (dedicated process)

Durable governed `ActionIntent` rows in `action_outbox` are drained by exactly
one dedicated process:

```bash
ENVIRONMENT=production python -m workers.action_outbox
```

- Never start the drainer inside the Gunicorn web process.
- The `claim_action_outbox` RPC leases each row with a fencing token, so a
  second process cannot own the same intent. `ActionOutboxWorker.run` also
  refuses a second loop in the same interpreter, so one process is one owner.
- The process is inert unless launched. It is intentionally **not** in the
  default `Procfile`; enabling it is an explicit, owner-approved deployment
  step (see `docs/ACTION_OUTBOX_DRAINER_RUNBOOK.md`).
- Tunables (all optional): `KDO_ACTION_OUTBOX_BATCH_SIZE` (default 20),
  `KDO_ACTION_OUTBOX_LEASE_SECONDS` (default 120, clamped 30-600),
  `KDO_ACTION_OUTBOX_MAX_CONCURRENCY` (default 1, clamped 1-16),
  `KDO_ACTION_OUTBOX_POLL_SECONDS` (default 2),
  `KDO_ACTION_OUTBOX_ERROR_BACKOFF_SECONDS` (default 5, capped at 60).

The existing `SERVICE_MODE=workers` process (`python -m workers.scheduler_worker`)
also starts the same guarded drainer alongside TaskQueue and business
automation. Do not run both unless you accept two lease-fenced drainers.

