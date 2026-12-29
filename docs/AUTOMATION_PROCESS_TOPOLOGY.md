# Automation process topology (governed Action Outbox + due business automations)

Status: **implemented and hosted**. One Render service, two OS processes, approved
by the service owner. No second service, no paid plan, no hosting redesign.

```
Render service (free plan, ~512 MiB shared)
└── container: honcho start --procfile /opt/kdo-supervisor/Procfile
    ├── web         python -m services.kdo_process_launcher web   (Gunicorn, 1 uvicorn worker)
    └── automation  python -m workers.automation_worker           (drainer + due business automations)
```

The manifest is no longer web-only. `Procfile` declares exactly these two
processes, and `tests/test_verification_in_process_integration.py::test_procfile_launches_web_and_one_automation_process`
plus `tests/test_scheduler_registry_coverage.py` pin that: a third process cannot
appear without an explicit decision about the memory it would consume.

## The defect this closes

`services/action_outbox_worker.py` states its own ownership contract: the web
process must never import the drainer or start one inside a Gunicorn worker, and
`python -m workers.action_outbox` is the only supported launcher. With a web-only
manifest, `services/action_kernel.py` wrote governed `ActionIntent` rows into
`action_outbox` that nothing drained, and `services/business_automation_worker.run`
had no caller at all. Both are now hosted by one process.

## What runs

`workers/automation_worker.py`:

| Loop | Purpose | Failure behaviour |
| --- | --- | --- |
| `action-outbox-drainer` | drains governed `action_outbox` rows through `ActionOutboxWorker` → Action Kernel | restarted with bounded backoff |
| `business-automation` | `business_automation_worker.run` → `run_due` on an interval | restarted with bounded backoff |
| `automation-heartbeat` | writes the liveness file and worker health evidence | never stops |

The drainer is the same `ActionOutboxWorker` the single-loop launcher runs;
`workers.action_outbox` stays available for operators who want the drainer alone.

## Supervision

`honcho` is the supervisor. Its semantics decide the failure policy:
`honcho.manager.Manager.loop()` terminates **every** child when any child exits.
So a worker crash would take the web application down with it, and a restart
policy of "exit and let the supervisor restart" is exactly the wrong choice here.

Therefore:

- **The process never exits because a loop failed.** Each loop runs inside
  `_supervise()`, which catches exceptions, records `degraded` plus a reason code
  in worker health evidence, waits (1 s doubling to 60 s), and restarts it.
- **A missing database does not exit either.** The process idles with
  `status=degraded, last_error_code=database_unconfigured`, keeps its heartbeat
  fresh, and retries every 30 s. This is the one place the previous design
  differed: raising `RuntimeError` was correct for a standalone process and is
  dangerous as a honcho sibling, because it restarts the whole service in a loop.
- **A real death is still visible.** If the process is killed (OOM, SIGKILL), the
  heartbeat goes stale within 60 s and `services/operational_readiness` reports
  the `action-outbox` worker as `stale`/`not_running` with a remediation string.
  The service is not silently healthy.
- **Bounded shutdown.** SIGTERM sets the stop event; loops drain for
  `KDO_AUTOMATION_DRAIN_TIMEOUT_SECONDS` (default 20 s, below honcho's 10 s
  KILL_WAIT grace), then are cancelled. In-flight outbox rows keep their lease and
  are reclaimed after expiry, so a hard kill loses no work.

Residual risk: any fault that kills the *whole container* (OOM) still restarts the
web process. That is a property of a one-container deployment, not of this code;
the mitigation is memory headroom (below), not a second supervisor.

## Governance boundary

The process consumes work that upstream authority already authorized. It admits no
missions, holds no Director role, and publishes nothing on its own authority:

- execution only through `ActionOutboxWorker` → `services.action_kernel`;
- `tests/test_automation_process_contract.py::test_automation_process_holds_no_authority_of_its_own`
  fails if the module ever imports `services.director*` or references
  `publish_handoff`, `admit_mission` or `admission`.

## Slim and lazy

It imports neither `lifecycle` nor `workers.runtime`, so it never calls
`boot_infrastructure` (publish outbox drainer, SLO monitor, sector reconcilers,
plugin registry, event consumers) — those would be duplicated, not scaled.
`services.action_kernel`, the recovery modules and the business runner are
imported lazily; `tests/test_automation_process_contract.py` enforces both the AST
import graph and a fresh-interpreter check that importing the module pulls in no
web stack and no kernel/recovery modules.

## Observability

| Signal | Path | Read by |
| --- | --- | --- |
| heartbeat (`mode=automation`) | `/tmp/kdo-runtime-heartbeat-action-outbox.json` | `services/operational_readiness` `action-outbox` spec |
| health evidence (`worker_id=action-outbox`) | `/tmp/kdo-runtime-automation-health.json` | same spec, `health_evidence_path` |

The readiness spec accepts `mode=action-outbox` (single-loop launcher) and
`mode=automation` (this process), so either launcher reads as the same declared
worker. `required=False`: a dead worker shows `degraded`/`stale` in the payload
rather than failing `/health/ready`, because failing readiness would take the web
service out of rotation for a background problem.

## Memory evidence

Sandbox, Python 3.13, same machine, no live database and no real provider. Two
processes started together: real `gunicorn main:app -k uvicorn.workers.UvicornWorker
-w 1` (full lifespan boot) serving `/health/live`, `/health/ready`, `/health`,
`/openapi.json` for 20 rounds, and the real `python -m workers.automation_worker`.

| Measurement | Value |
| --- | --- |
| web PSS (master + worker) | 180.3 MiB |
| web peak RSS | 171.9 MiB |
| automation PSS / peak RSS (idle, database unconfigured) | 30.5 / 40.8 MiB |
| **combined PSS while both run** | **210.8 MiB** |
| combined peak RSS (sum of per-process maxima) | 212.7 MiB |

Worst case for the automation process, measured inside the real supervised
process (kernel built, 20 TLS provider calls of 4 KiB, failure-path recovery
modules imported): peak RSS **67.6 MiB**, reached in this order — 23.5 (import) →
27.2 (kernel import) → 57.8 (kernel built) → 67.5 (after TLS calls) → 67.6
(recovery imported).

Combining the two: 212.7 + (67.6 − 40.8) ≈ **239.5 MiB**, about 47% of the 512 MiB
limit, leaving roughly 272 MiB of headroom.

Limitations, stated rather than glossed:

- Web memory was measured with health/OpenAPI traffic only. Director, knowledge
  base and publishing paths under real load will raise it; that is the dominant
  unknown and must be read from Render instance metrics after deploy.
- Provider I/O was a loopback TLS stub with 4 KiB JSON, not Meta/Notion latency or
  payload variety.
- The automation figure comes from the real supervised process but with a stub
  database and stub kernel construction, because no database was reachable.
- Container-level enforcement (cgroup `memory.max=512M`, `docker run --memory`)
  could not be reproduced here: no root for `/sys/fs/cgroup`, no Docker daemon.
  PSS-sum is the correct proxy — it counts shared pages once — but it is not the
  kernel's own accounting.

## Render Free sleep (accepted limitation)

A Free web service spins down after ~15 minutes without inbound traffic. While it
is asleep **nothing runs**: no draining and no due business automations. On wake,
honcho starts both processes again and the drainer resumes from durable rows.
Consequences accepted by the owner:

- no continuous-execution or latency guarantee for governed actions;
- outbox intents and due rules execute in a batch after wake;
- a long sleep cannot lose work — rows stay leased/`pending` in the database.

## Rollout and rollback

Rollout: deploy the manifest change with the web process unchanged. Rollback:
delete the `automation:` line and redeploy; nothing else depends on the process,
and no schema or data changes are involved.

## Environment

Required for real draining: `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` (the same
service-role key the web process already holds). No signing keys, verifier
material or social credentials.

| Variable | Default | Effect |
| --- | --- | --- |
| `KDO_ACTION_OUTBOX_HEARTBEAT_FILE` | `/tmp/kdo-runtime-heartbeat-action-outbox.json` | liveness file read by readiness |
| `KDO_AUTOMATION_HEALTH_EVIDENCE_FILE` | `/tmp/kdo-runtime-automation-health.json` | worker health evidence |
| `KDO_AUTOMATION_BUSINESS_LOOP_ENABLED` | `1` | `0` runs the drainer alone |
| `KDO_BUSINESS_AUTOMATION_INTERVAL_SECONDS` | 30 | due-rule poll interval |
| `KDO_AUTOMATION_DRAIN_TIMEOUT_SECONDS` | 20 | graceful shutdown budget |
| `KDO_ACTION_OUTBOX_*` | see `workers/action_outbox.py` | batch size, lease, poll, backoff |
