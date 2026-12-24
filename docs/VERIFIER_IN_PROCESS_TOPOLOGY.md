# KDO verifier: single-process topology

Status: implemented on branch `feat/verifier-in-process`. Not deployed.

## Why

The main KDO Render service has a 512 MiB memory limit. It previously ran two
Python interpreters in the same container:

- the Gunicorn/Uvicorn web workload (`main:app`, UID 1000), and
- a separate verifier workload (`services.verification.process_launcher`,
  which forked `python -m services.verification` as UID 1001 and bound a second
  Uvicorn server to `127.0.0.1:10001`).

Two interpreters plus two copies of the framework and application imports do
not fit comfortably in 512 MiB. The verifier now runs in the same Python
process as the web application. The engineering worker is a **separate Render
service** and is not affected by this change.

## Before

```
Render service: kdo app container (512 MiB)
├── root supervisor (honcho)
│   ├── web  -> kdo_process_launcher web  -> gunicorn main:app (UID 1000)
│   │            └── /internal/verification/* proxy -> 127.0.0.1:10001
│   └── verifier -> verifier supervisor (root) -> python -m services.verification (UID 1001)
│                    └── uvicorn on 127.0.0.1:10001
│   └── worker -> kdo_process_launcher worker (UID 1003)
```

## After

```
Render service: kdo app container (512 MiB)
└── root supervisor (honcho)
    ├── web -> kdo_process_launcher web -> gunicorn main:app (UID 1000)
    │          ├── canonical LLMGateway / AIOrchestrator (booted once)
    │          ├── /internal/verification/* served in-process by main:app
    │          └── /health/* unchanged
    └── worker -> kdo_process_launcher worker (UID 1003)   [separate deployment owns the real worker]
```

There is exactly one Python interpreter and one Uvicorn/Gunicorn worker serving
both the platform API and the verifier routes. No subprocess, background
thread server, loopback proxy or second interpreter is started.

## Gateway ownership and startup timing

The verifier does **not** construct an `LLMGateway`. `build_verification_components`
installs a lazy `CanonicalLLMGateway` handle that resolves
`ai.gateway.get_llm_gateway()` on first review or readiness probe. That object is
the process singleton the Director container boots and binds to its
`AIOrchestrator`; there is no second gateway, provider client set or orchestrator.

The verifier is composed during `lifespan` startup, immediately after
`boot_infrastructure` has booted the canonical gateway/orchestrator and after
the Director routes are mounted, but before the application yields to serve
traffic. Composition therefore imports no provider stack at module import time,
and a route cannot be served before it is registered. If composition or
configuration fails, the application still boots with the verifier paths
answering an explicit `503` and readiness reporting the reason; no verification
is fabricated.

Because the gateway is shared, the verifier shares its provider circuit breaker
and daily token budget with platform traffic. An open circuit makes review
unavailable and verification fails closed (`503`); it never relaxes verification.
Readiness depends on provider configuration and caller policy, not on circuit
state. Deployments that require independent verifier capacity should keep using
the standalone two-process path.

Caller policy: the gateway's default `LLM_ALLOWED_CALLERS` already contains
`verification_reviewer`. When a deployment overrides that variable, the root
launcher appends `verification_reviewer` for the web process while preserving
every existing entry (and leaves `*`/`all` untouched). This matches the caller
the former standalone verifier process used; it grants no verification or
publishing authority by itself.

## What is unchanged

- Endpoint paths: `/internal/verification/workspaces/{ws}/missions/{m}/tasks/{t}`
  and `.../{verification_id}` are identical.
- Authentication: the verifier's own DPoP workload token verification, live
  Agent Registry grant resolution, expected Director service identity, method
  scope (`verification:request` / `verification:read`) and canonical DPoP
  target URI are unchanged.
- Tenant scoping: the workspace in the path must equal the authenticated
  caller's workspace and the canonical task's workspace.
- Evidence integrity: the independent reviewer, evidence source, Ed25519
  signed `VerificationRecord`, signer/verifier identity checks and the
  append-only store are unchanged.
- Fail-closed behaviour: an unresolved or untrusted record never becomes a
  successful verification; the engine and store errors return a sanitized 503.
- Idempotency: `verification_id` remains the durable replay key; a persisted
  trusted record is returned without invoking the reviewer again.
- `/health`, `/health/live`, `/health/ready` and `/health/detailed` are owned by
  the main app. The verifier does not add duplicate health routes.

## Configuration

The verifier still needs its dedicated configuration (signing key, database,
registry reader, DPoP Redis, Director workload trust keys). It is still read
from the dedicated Render secret file `/etc/secrets/kdo-verification.json`.

- `services/kdo_process_launcher.py` launches the **web** process as root
  first, reads the secret file with the strict validation in
  `services/verification/process_launcher.py`, then injects the verifier keys
  into the web process environment before dropping privileges. The file is
  never logged.
- The **worker** process receives none of the `KDO_VERIFICATION_*` variables.
- If the file is absent or invalid, the web process starts without verifier
  configuration. The routes exist but answer `503` and readiness reports
  `not_configured`. Verification never silently succeeds.

The environment-only path (`KDO_VERIFICATION_*` set directly) also works for
local development and tests. `services/verification/integration.py` is the only
place that resolves it.

## Security trade-off (read this)

The previous design deliberately kept the verifier signing key out of the web
process (separate UID, stripped environment). Same-process execution means the
web process now holds the verifier configuration, because the verifier code
runs there. This is an inherent consequence of the requested consolidation, not
an accidental weakening.

What is preserved:

- the verifier is still an independent reviewer; a producer completion is never
  task verification;
- the Director still cannot mint or accept its own verification;
- only the root supervisor reads the secret file, and it never logs it;
- the worker never receives the verifier keys.

Operators who require process-level key isolation can still run the verifier as
a separate workload: `services/verification/process_launcher.py` and
`services/verification/supervisor_health.py::VerificationReadinessProbe`
remain available. In that case restore the `verifier:` Procfile entry and the
loopback proxy (`services/verification/proxy.py`).

## Readiness and diagnostics

- `/health/ready` and `/health/detailed` include a `verification_engine` block.
  In-process readiness runs the same non-mutating database, registry, DPoP
  Redis and reviewer probes in a worker thread and caches the result briefly.
  It reports `not_configured` when the verifier is not configured.
- `/health/detailed` (master-token gated in production) also includes
  `verification_integration`: `configured`, `reason`, `signing_key_id`,
  `route_prefix`, `pid` and `mode: "in_process"`. These are non-secret and are
  the safest way to confirm the topology in a live process.
- Process identity check (no secrets): the web process is the verifier process.
  Compare `pid` from `/health/detailed` with `ps -o pid,uid,cmd` for the
  `gunicorn main:app` parent/worker; there is no process running
  `services.verification` and no listener on `127.0.0.1:10001`.

## Internal callers

`services.verification.integration.in_process_verification_client(app, base_url=...)`
returns an `httpx.AsyncClient` bound to the application's ASGI transport. It
avoids a network round-trip but still traverses the full FastAPI stack: route,
workload token, DPoP proof, live grant, workspace scope and signature checks.
It is a transport optimisation, not an authority shortcut. The existing
`DirectorNativeVerificationClient` HTTP path continues to work unchanged.

## Memory implications

- One interpreter instead of two; one import graph instead of two.
- The verifier adapters (signing key object, reviewer, evidence source, task
  reader, record store, DPoP replay client) are allocated once at composition.
  Per-request database connections are opened and closed inside the adapters.
- No second `LLMGateway`, orchestrator or provider client set is created. The
  reviewer resolves the existing process gateway lazily, so the residual
  duplicate-client footprint is zero provider clients.
- The single process-lifetime DPoP replay client is closed once during app
  shutdown. The canonical gateway is owned by the application, not the verifier,
  and is not closed by verifier shutdown.
- No subprocess fork, no second Uvicorn server socket, no proxy connection pool.

## Verification performed

Focused tests: `tests/test_verification_in_process_integration.py` plus the
existing verifier suites. See the pull request for exact commands and results.

The tests assert, among other things:

- verifier routes are reachable on the parent application object;
- no subprocess, Uvicorn server or multiprocessing process is created during
  install or request handling;
- missing/invalid configuration returns 503 and `not_configured`;
- a forged or cross-workspace record can never return a success;
- installation adds no lifespan handlers and a second install is rejected;
- composition creates no second `LLMGateway` and resolves the canonical
  singleton only on first use;
- the verifier is composed after canonical boot and before serving;
- closing verifier resources is idempotent;
- composition failure registers an explicit fail-closed 503;
- importing the integration module loads neither the verifier runtime nor
  `ai.gateway`;
- the Procfile no longer starts a verifier process;
- only the web process receives verifier configuration, and its caller
  allowlist gains `verification_reviewer` without losing existing entries.

## Rollback

Revert the branch. The standalone verifier code was not deleted. Restoring the
`verifier:` Procfile entry and removing the in-process install restores the
previous two-process topology.
