# Daytona execution adapter — experimental

This adapter is an experimental provider wrapper for synthetic Python/code-run
experiments. It is not yet connected to the durable worker lifecycle and must not
be treated as an activation or readiness claim.

## Configuration and safety

- Keep the API key in trusted host secrets only. Never put it in task source or
  sandbox environment variables.
- This initial wrapper supports only the SDK code-run primitive. Workspace
  transfer, shell, network policy, durable execution IDs, provider status,
  reliable hard cancellation, timeout enforcement and resource controls remain
  unverified and are intentionally not claimed.
- Task output is truncated to 20,000 characters and is explicitly advisory.
- A real provider run must first use disposable synthetic code, verify policy,
  cancellation and destruction, and confirm free-tier eligibility and limits.
- No service settings, secrets, flags, DB records, or deployments are changed by
  this code.

The SDK import is lazy and the client injectable for tests. This prevents the
optional SDK from being required by normal application imports.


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


### Additional official SDK example found

A separate example in the official `daytonaio/helm-charts` repository installs
`daytona==0.183.*` and demonstrates the following Python surface:

- `DaytonaConfig(api_key=..., api_url=..., target=...)` and `Daytona(config)`;
- `client.create(CreateSandboxFromImageParams(image=Image.base(...)), timeout=...)`;
- `sandbox.process.exec(...)` and `sandbox.process.code_run(...)`;
- `client.delete(sandbox)` for cleanup.

The example is useful corroboration for basic creation, execution and deletion,
but it is not a vendor guarantee of hard cancellation, execution-status
reconciliation, archive upload/download, per-sandbox CPU/memory/disk/network
limits, or a confirmed free-tier entitlement. It also does not establish that
`0.183.*` is the currently supported hosted SDK version. Do not pin or deploy
that version as a production provider solely from this example.

Source: https://github.com/daytonaio/helm-charts/blob/e98cc86320495d9483ea9bded441d55b52f7d1a1/scripts/gcs-setup/e2e.sh
(accessed 2026-12-01).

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
is still only a limited code-run prototype: no verified Daytona upload/download,
cancellation, provider status, hard resource enforcement or deletion lifecycle
has been implemented. No Daytona sandbox has been created, and no concrete
Daytona provider is currently constructed or injected by the production host.
The generic remote mode therefore remains unavailable for live activation.

### Test coverage

The focused engineering vertical suite now includes
`tests/engineering_vertical/test_test_execution_provider.py`, covering archive
digest binding, timeout bounds, output truncation, advisory-only results and
fail-closed handling of inconsistent status, execution identity or cleanup
claims.
