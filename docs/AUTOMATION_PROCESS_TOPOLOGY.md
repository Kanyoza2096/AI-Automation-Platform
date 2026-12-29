# Automation process topology (governed Action Outbox + due business automations)

Status: implemented and tested in code, **not hosted by the honcho manifest**.

The manifest is intentionally web-only. `tests/test_verification_in_process_integration.py::test_procfile_launches_only_the_main_web_process`
asserts `len(process_lines) == 1` with the comment "Honcho must launch only the main
KDO backend; optional engineering work is delegated externally rather than consuming
this service's RAM" (512 MiB budget). Adding an `automation:` line was tried and
reverted: it breaks that guard, and overriding an owner RAM policy is not this
mission's call. The process is therefore an **external host** and
`services/scheduler_registry.EXTERNAL_HOSTS` records it as such, so the loop is
never assumed to be running when it is not.

## The defect this closes

`services/action_outbox_worker.py` states its own ownership contract:

> "The web process must never import this module. A dedicated worker process
> (`python -m workers.action_outbox`) is the only supported launcher."

The manifest declared only `web` and the engineering `worker`, and
`services/kdo_process_launcher` starts no automation drainer. `services/action_kernel.py`
therefore wrote governed `ActionIntent` rows into `action_outbox` with nothing to
drain them. `services/business_automation_worker.run` had the same problem: its
only caller is the compose-only `workers` topology, which is not deployed.

## What runs

`workers/automation_worker.py`, started by whatever host the operator provides
(`python -m workers.automation_worker`):

| Loop | Purpose | Stop behaviour |
| --- | --- | --- |
| `action-outbox-drainer` | drains governed `action_outbox` rows via `ActionOutboxWorker` | finishes the current batch, then exits |
| `business-automation` | `business_automation_worker.run` → `run_due` on an interval | exits on the stop event |
| `automation-heartbeat` | writes `/tmp/kdo-runtime-heartbeat-automation.json` | cancelled on shutdown |

The drainer is the *same* `ActionOutboxWorker` the supported single-loop launcher
runs. `workers.action_outbox` remains available for operators who want the drainer
alone; `resolve_db` and `worker_from_env` were made public so both processes share
one construction path instead of duplicating it.

## What it deliberately does not start

It does not import `lifecycle` or `workers.runtime`, so it never calls
`boot_infrastructure`. That matters because `boot_infrastructure` starts the
publish outbox drainer, the SLO monitor, the sector reconcilers, the plugin
registry and the event consumers. A second process booting them would not add
capacity, it would duplicate ownership. `tests/test_automation_process_contract.py`
enforces this twice: an AST check on the import graph, and a fresh-interpreter
check that importing the module pulls in no web stack.

The engineering worker is untouched. It stays inert behind its own flag and this
process does not start it.

## Startup contract

Required:

- `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` — the process resolves the
  service-role client through `workers.action_outbox.resolve_db()`.
  Without them it exits non-zero (`RuntimeError: durable action outbox database
  is required`) instead of executing side effects it cannot record.

Optional:

| Variable | Default | Effect |
| --- | --- | --- |
| `KDO_ACTION_OUTBOX_BATCH_SIZE` | 25 | rows claimed per cycle |
| `KDO_ACTION_OUTBOX_LEASE_SECONDS` | 120 | row lease, renewed by heartbeat |
| `KDO_ACTION_OUTBOX_MAX_CONCURRENCY` | 1 | serial execution by default |
| `KDO_ACTION_OUTBOX_POLL_SECONDS` | 2.0 | idle poll interval |
| `KDO_ACTION_OUTBOX_ERROR_BACKOFF_SECONDS` | 1.0 | backoff after a failed cycle |
| `KDO_BUSINESS_AUTOMATION_INTERVAL_SECONDS` | 5.0 | due-rule poll interval |
| `KDO_AUTOMATION_BUSINESS_LOOP_ENABLED` | 1 | `0` runs the drainer alone |
| `KDO_AUTOMATION_DRAIN_TIMEOUT_SECONDS` | 20.0 | graceful shutdown budget |
| `KDO_AUTOMATION_HEARTBEAT_FILE` | `/tmp/kdo-runtime-heartbeat-automation.json` | liveness file |

No privileged environment beyond the service-role key the web process already
holds. It needs no signing keys, no verifier material, no social credentials.

## Safety properties

- **Single consumer.** `claim_action_outbox` leases each row with a fencing token,
  so two processes can never own one intent. `ActionOutboxWorker.run` additionally
  refuses a second drainer inside one interpreter.
- **No competing business consumers.** `BusinessAutomationEngine.run_due` reserves
  each scheduled run through the durable reservation RPC; the process-local
  idempotency set is only a test seam.
- **Fail closed.** No database, no execution.
- **Die together.** If any loop exits on its own, the process logs the reason and
  shuts down. A dead drainer must not leave business automations running with no
  governed-action consumer; the supervisor restarts the process.
- **Bounded shutdown.** The stop event drains loops for
  `KDO_AUTOMATION_DRAIN_TIMEOUT_SECONDS`, then cancels what remains.

## Resource evidence (sandbox, Python 3.13, no live database)

Measured peak RSS of a fresh interpreter that composes the real loops:

- import + compose with stub loops: 26.8 MB
- compose with the real `ActionOutboxWorker` and the real business runner: ~31 MB
  (third process, idle)

The service limit is 512 MiB shared by all processes. Two processes are already
declared (`web` under Gunicorn, engineering `worker`). A third idle process at
~31 MB is affordable, but this measurement does **not** include the resident
growth of a live Supabase client plus real dispatch work. Before enabling it in
production, an operator must sample `/proc/<pid>/status` `VmRSS` on a running
instance under real load.

## Rollout gate (operational, not code)

The drainer runs nowhere until a host is provided. Options, in order of preference:

1. a second Render instance (same image, same database) running
   `python -m workers.automation_worker` — no RAM contention with the web process;
2. a scheduled job that runs the single-cycle entrypoint
   (`python -m workers.action_outbox`) frequently enough for the intent volume;
3. an `automation:` line in the manifest, **only** after the owner accepts the
   RAM trade-off and the guard test above is updated deliberately;
4. leaving it unhosed, which is the honest current state: governed
   `action_outbox` rows accumulate and nothing drains them.

Before any host is enabled, every one of the following must be observed:

1. the process starts and stays up (heartbeat file appears, no restart loop);
2. logs show `action outbox drainer started worker=…` and `automation process started loops=[…]`;
3. a governed intent is claimed, executed and finalized exactly once, with the
   outbox row moving out of `queued`/`claimed` and the execution ledger matching;
4. `business_automation` runs a due rule once, not twice, with the durable
   reservation recorded;
5. SIGTERM stops the process inside the drain budget with no orphaned lease;
6. `VmRSS` stays within the remaining service memory after a burst of work.

If the memory budget cannot absorb it, the alternatives are, in order of
preference:

1. keep the process and move the web process to fewer Gunicorn workers;
2. run the automation process on a separate instance with the same database;
3. leave the process disabled and therefore leave governed actions undrained —
   an explicit, documented capability gap, never a silent one.

## Rollback

Stop the external host. The drainer is inert without one, `action_outbox` rows stay
durable and claimable, and nothing is lost: governed rows were never drained before
this change either.
