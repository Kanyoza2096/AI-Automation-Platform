# Daytona execution adapter — experimental

This adapter is an experimental provider wrapper for synthetic Python/code-run
experiments. It is not yet connected to the durable worker lifecycle and must not
be treated as an activation or readiness claim.

## Configuration and safety

- Keep the API key in trusted host secrets only. Never put it in task source or
  sandbox environment variables.
- The wrapper now uses source-corroborated SDK operations for explicit
  image-based sandbox creation, code execution, stop requests, refreshed status
  lookup and client-side deletion. Stop is an interruption request, not proof of
  hard process cancellation or cleanup after a host crash.
- Workspace transfer, default-deny network policy, hard CPU/memory/disk/process
  enforcement, execution-level timeout enforcement and independently verified
  cleanup remain unimplemented.
- Task output is truncated to 20,000 characters and is explicitly advisory.
- A real provider run must first use disposable synthetic code, verify policy,
  cancellation and destruction, and confirm free-tier eligibility and limits.
- No service settings, secrets, flags, DB records, or deployments are changed by
  this code.

The SDK import is lazy and the client injectable for tests. This prevents the
optional SDK from being required by normal application imports.

### Verified SDK surface (source-level only)

Daytona's official `daytonaio/helm-charts` test harness uses
`DaytonaConfig(api_key, api_url, target)`, `Daytona(config)`,
`client.create(CreateSandboxFromImageParams(image=Image.base(...)), timeout=300)`,
`sandbox.process.code_run(...)`, `client.stop(sandbox)` (or
`sandbox.stop()` fallback), `client.get(id)` / `client.find_one(id)`, and
`client.delete(sandbox)`. The adapter now wraps these operations where
available and keeps provider calls injectable in tests.

This is source-level corroboration, not a live hosted-service compatibility
test. The official harness targets a named BYOC region; KDO has not created a
sandbox, confirmed free-tier eligibility, or verified hard cancellation and
resource controls. Do not enable remote execution on the live worker based on
this source inspection alone.

Source:
https://github.com/daytonaio/helm-charts/blob/e98cc86320495d9483ea9bded441d55b52f7d1a1/scripts/aws-setup/test/sbx.py
(accessed 2026-12-01).



## Provider-neutral lifecycle contract

`services/kdo_engineering_execution_provider.py` defines the shared execution
surface: create, submit, collect, cancel, destroy, and status. The durable KDO
worker remains responsible for admission, authorization, leases, retries, budgets,
persistence, evidence validation and mission state. A provider result is untrusted
and advisory until the governed worker validates it. Unsupported cancellation,
cleanup, or status must remain an explicit error or `unknown` outcome; it must
never be silently treated as success.


## Worker integration compatibility gate

The current adapter is **not a drop-in worker executor**. The governed KDO
worker's executor receives a claimed build-job context and operates through the
managed repository workspace, Council/Action Kernel authorization context,
specialist registry, and containerized quality pipeline. This prototype accepts
only a Python code string through `sandbox.process.code_run`.

Do not pass this adapter directly as the worker's `executor`, and do not translate
a persisted build job into arbitrary Python source as a workaround. That would
bypass the existing workspace and governed pipeline contract.

Before Daytona can be considered for worker integration, a separately reviewed
provider implementation must demonstrate:
- isolated, task-scoped workspace transfer with path and symlink protections;
- pinned runtime image and enforced CPU, memory, process, disk and wall-clock
  budgets;
- explicit default-deny network policy and no inherited host credentials;
- cancellation that is confirmed at the provider execution boundary;
- confirmed cleanup on success, failure, timeout, cancellation and host crash;
- stable execution identity and status reconciliation after worker restart;
- bounded logs/artifacts with hashes and provenance, treated as untrusted evidence;
- compatibility with the existing claimed-job, lease, authorization and
  admission-receipt context without provider-side authority.

Until those conditions are implemented and tested, the existing Docker-backed
governed executor remains the only worker execution path. The Daytona adapter
remains a synthetic SDK experiment and must not be enabled in production.


## Task-scoped workspace packaging prototype

`services/kdo_engineering_workspace_packager.py` now provides a provider-neutral
workspace packaging boundary. It accepts only a child directory beneath the
configured managed root and creates a bounded tar.gz archive with a SHA-256
digest and per-file manifest. It rejects symlinks and special files and enforces
file-count, per-file and total uncompressed-size limits.

Known credential/config paths are excluded (including `.git`, virtual
environments, `.env*`, common credential files and private-key extensions).
This is a denylist, **not** a content-based secret scanner. A trusted host must
still supply a clean task-scoped workspace with no credentials or unrelated
tenant data.

The packager does not upload or extract the archive and does not create a
Daytona sandbox. Provider-side transfer, extraction path validation, pinned
runtime selection, resource/network enforcement, cancellation and cleanup
remain separate unverified gates. Do not treat a successfully packaged archive
as permission to execute it.


## Provider result validation

The workspace module also includes `WorkspaceResultValidator`. It validates
provider-returned gzip tar archives without extracting them: member paths must
be safe relative POSIX paths, members must be unique regular files, resource
limits are enforced, and a version-1 manifest must match every file's size and
SHA-256. Symlinks, links, special members, secret/config paths, traversal paths,
and manifest mismatches fail closed.

The validator returns bounded in-memory file evidence only. It does **not**
write files into the managed workspace, apply patches, approve a task, or mark a
build successful. A later governed step must compare the returned content with
the approved task and use the existing checked patch/apply workflow.

## Upstream SDK provenance check (2026-12-01)

The public `daytonaio/daytona` GitHub repository README states that the repository
is no longer maintained and that core development moved to a private codebase
as of June 2026. This does not establish that the hosted Daytona service or its
current Python SDK is unsupported; it does mean this prototype must not infer
current SDK behavior from the archived public source. Before adding workspace
transfer, cancellation, status reconciliation, or resource-policy calls, pin an
explicit supported Python SDK version and verify those methods against the
current official documentation or a vendor-confirmed SDK reference. Keep all
such capabilities fail-closed until verified.

Source checked: https://github.com/daytonaio/daytona (README, accessed 2026-12-01).

## Exact compatibility mapping to the governed worker

Source inspection of the current `staging` worker shows three distinct execution
layers. They must not be conflated:

1. **Claimed build job and authority remain local.** The worker claims a scoped
   PostgreSQL job, checks tenant/workspace/worker ownership and lease token,
   verifies the durable admission receipt and approved plan digest, then binds
   the exact job/plan/lease into the Council/Action Kernel authorizer. The
   heartbeat supervisor fences finalization and marks uncertain work for
   reconciliation; it does not safely kill arbitrary Python threads.
2. **Build/patch generation remains the governed host-side operation.**
   `KDOPhase162Workflow.execute_approved_build` creates the task worktree and
   invokes the configured build executor with
   `(workspace_path, task_contract, approved_steps, cancellation_event=...)`.
   The existing gateway build executor proposes a unified diff and applies it
   through the checked repository patch primitive after Action Kernel
   authorization. A remote test provider must not replace this executor.
3. **The isolated test runner is the viable provider seam.** The dynamic quality
   pipeline accepts a host-created `test_runner_factory` that returns a
   `Callable[[iteration], Mapping]`. Today this is backed by
   `DockerWorkspaceRunner`; its test profile is deployment-selected and
   allowlisted, network is disabled, the filesystem is read-only except bounded
   temporary storage and the task worktree mount, and CPU/memory/PID/time limits
   are host configured. A future remote provider should replace only this test
   runner, not the governed build executor, queue, workflow, patch applier,
   Action Kernel callbacks, admission receipt verifier or lease supervisor.

### Remote test contract added

`services/kdo_engineering_test_execution_provider.py` now defines
`EngineeringTestExecutionProvider`, `EngineeringTestRequest` and
`normalize_test_provider_result`. The request carries only a bounded,
task-scoped workspace archive, its SHA-256, a host-selected test profile,
a bounded timeout and the worker cancellation event. It does not accept shell
commands, model-selected runtime settings, secrets or credentials.

The normalized response is always non-authoritative. A result becomes
`unknown` unless the archive digest matches, a stable provider execution ID is
present, cleanup is explicitly confirmed, output types are valid and the
reported exit status is internally consistent. This is evidence normalization,
not cryptographic attestation: a provider's own cleanup claim still requires
independent lifecycle verification before production integration.

### Remaining host-level integration blocker

The worker process now supports an explicit host runtime mode. Docker remains
the default and retains its CLI/daemon preflight. A remote-test deployment may
skip only that Docker preflight when both trusted configuration gates are set:
`KDO_ENGINEERING_TEST_EXECUTION_MODE=remote` and
`KDO_ENGINEERING_REMOTE_TESTS_ENABLED=true`. The trusted worker composition must
also inject a provider implementing `run_tests(request)`; otherwise composition
fails closed. This is a generic provider seam, not a verified Daytona runtime.
Do not set these flags on the live worker until a concrete provider has passed
the lifecycle and isolation gates below.

The provider-neutral remote test contract **is wired** into
`make_containerized_dynamic_quality_executor`, worker composition and the
trusted worker host through an injected provider. The Daytona-specific adapter
now wraps source-corroborated create, stop, status lookup and delete operations.
It still lacks workspace transfer, hard resource enforcement, default-deny
egress, execution-boundary timeout/cancellation proof and independently
verified cleanup. No Daytona sandbox has been created, and no concrete Daytona
provider is currently constructed or injected by the production host.

### Test coverage

The focused engineering vertical suite now includes
`tests/engineering_vertical/test_test_execution_provider.py`, covering archive
digest binding, timeout bounds, output truncation, advisory-only results and
fail-closed handling of inconsistent status, execution identity or cleanup
claims.

## Live Render host observation — 2026-12-03

The connected Render service `AI-Automation-Platform`
(`srv-dc1vqrafngtc738qfh40`) was checked read-only on 2026-12-03. Render
reported branch `staging`, a live deployment on commit
`cea73967f09461e54d5229fd933b2b43551c63c8`, a Free web-service plan and one
instance. The service has a public ingress allowlist (`0.0.0.0/0`); it is not
an isolated private worker service.

Application logs on that deployment show the Honcho `worker.1` process
starting at 06:22:23 UTC, followed at 06:22:28 UTC by the explicit message:
`Engineering worker is disabled; waiting without polling.` This is direct
evidence that the Engineering Worker process is present but inactive. The
message is not evidence of a queue poll, job claim, task execution or sandbox
launch. Separate `RenderQueue: render worker started` application messages
belong to the app's render queue and must not be confused with the Engineering
Worker process.

No Daytona API key was used, no sandbox was created, and no worker flag,
environment variable, database record or deployment setting was changed during
this read-only verification. The worker must remain disabled until a real
provider is integrated and the complete isolation, cancellation, cleanup,
restart-recovery and governed synthetic-task acceptance evidence is recorded.
