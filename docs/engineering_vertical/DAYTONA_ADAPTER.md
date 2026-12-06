# Daytona execution adapter — experimental

The synthetic-code adapter and a new Daytona-backed remote test provider now
exist in code. The provider implements the existing provider-neutral test-runner
contract; it does not replace KDO's governed build executor, queue, lease,
Council/Action Kernel authority, admission receipts, or release decision. This
is an implementation checkpoint, not a hosted-service compatibility or
activation claim.

## Configuration and safety

- Keep the API key in trusted host secrets only. Never put it in task source or
  sandbox environment variables.
- The wrapper now uses source-corroborated SDK operations for explicit
  image-based sandbox creation, code execution, stop requests, refreshed status
  lookup and client-side deletion. Stop is an interruption request, not proof of
  hard process cancellation or cleanup after a host crash.
- The remote test provider now packages and uploads a task-scoped archive,
  validates its manifest before and after transfer, requests Daytona's
  `network_block_all=True` policy and bounded CPU/memory/disk resources, runs
  only a host-selected test profile, and forces a sandbox stop on timeout or
  cancellation. These are code-level controls; they have not been proven against
  a live hosted Daytona sandbox.
- PID quotas and independently verified provider-side resource enforcement are
  still unproven. A returned sandbox state and a successful lookup-after-delete
  are useful lifecycle evidence, not a vendor-backed hard-kill certification.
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
   `DockerWorkspaceRunner`. The digest-pinned Docker runner is used for both
   initial builder diffs and later QA repair diffs, as well as allowlisted test
   execution. Patch input is mounted read-only; the task worktree is the only
   writable mount; network is disabled; the root filesystem is read-only;
   capabilities are dropped; and CPU/memory/PID/time limits are bounded.
   Container removal is checked against the Docker daemon. A timeout or
   cancellation after patch execution starts is `outcome_unknown` and is not
   automatically retried. A future remote test provider may replace only the
   test runner, not the governed build executor, queue, workflow, patch applier,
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

The provider-neutral remote test contract is wired into
`make_containerized_dynamic_quality_executor`, worker composition and the
trusted worker host through an injected provider. The new
`DaytonaRemoteTestProvider` implements that seam for the isolated test runner.
The staging composition constructs it only when both
`KDO_ENGINEERING_TEST_EXECUTION_MODE=remote` and
`KDO_ENGINEERING_REMOTE_TESTS_ENABLED=true` are explicitly configured and all
host-only Daytona settings are supplied. Docker remains the default.

No live Daytona API key has been used and no sandbox has been created. The
provider has not yet been exercised against the current hosted service, so its
SDK compatibility, provider policy behavior, forced cancellation, and cleanup
must still be verified with a disposable vendor-backed test before enabling
remote mode.

### Test coverage

The focused engineering vertical suite now includes
`tests/engineering_vertical/test_test_execution_provider.py`, covering archive
digest binding, timeout bounds, output truncation, advisory-only results and
fail-closed handling of inconsistent status, execution identity or cleanup
claims.


## Daytona-backed remote test provider implementation — 2026-12-03

`services/kdo_engineering_daytona_test_provider.py` now implements the
existing `EngineeringTestExecutionProvider` contract. It accepts only an
`EngineeringTestRequest` containing the bounded task workspace archive,
matching SHA-256, a host-selected allowlisted profile, a bounded timeout, and
the worker cancellation event.

Before allocating a sandbox, the provider validates the archive with
`WorkspaceResultValidator`. It then requests a digest-pinned runtime image,
private sandbox, `network_block_all=True`, no network allow-list, ephemeral
lifecycle, and configured CPU, memory and disk bounds. The returned sandbox
must report the requested network and resource settings or the outcome stays
unknown. It uploads the archive through the SDK streaming file API with the
worker cancellation event, then independently checks the archive manifest and
file paths in the sandbox before writing files into a fresh task directory.
Credential paths, traversal paths, links and special files are rejected.

The provider runs only one of the host-selected commands: `pytest`,
`unittest`, or `compileall`. It does not accept arbitrary shell commands,
model-selected runtimes or provider-side secrets. Build/patch generation stays
in KDO. Results remain advisory. A nonzero test exit is a failed test result;
a missing exit code, ambiguous provider response, failed stop, or unconfirmed
cleanup produces `unknown`. On cancellation or timeout it requests
`Sandbox.stop(..., force=True)`, waits for a stopped/destroyed state, deletes
the sandbox and performs a separate lookup to verify absence. Failure at any
stage prevents the provider result from being treated as a pass.

### Host-only settings

The trusted staging/production composition requires these settings only when
remote test mode is explicitly selected:

- `KDO_ENGINEERING_DAYTONA_API_KEY`: secret supplied through the trusted host
  secret manager; never place it in source control, workspace archives or task
  environment variables.
- `KDO_ENGINEERING_DAYTONA_WORKER_IMAGE`: immutable OCI image reference with
  a SHA-256 digest.
- `KDO_ENGINEERING_DAYTONA_SDK_VERSION`: exact installed Python distribution
  version. Trusted host composition checks both the installed version and the
  required SDK imports before the worker can poll or claim a job.
- Optional `KDO_ENGINEERING_DAYTONA_CPU_CORES`,
  `KDO_ENGINEERING_DAYTONA_MEMORY_GIB`,
  `KDO_ENGINEERING_DAYTONA_DISK_GIB`, and
  `KDO_ENGINEERING_DAYTONA_TARGET` (passed per v0 sandbox-create request).

No defaults turn remote mode on. Docker remains the default unless a trusted
deployment explicitly sets both remote execution gates and supplies a provider.
The host factory constructs the Daytona adapter lazily, then preflights the
installed SDK version and required imports before worker polling; this does not
create a client session or sandbox. The Daytona SDK has not yet been added to
the backend's base dependency set because the currently supported hosted SDK
version still needs vendor confirmation. Remote-mode composition therefore
fails closed until an operator packages a supported SDK version and pins the
matching environment value. The digest-pinned sandbox image must also contain
the Python runtime and any test-profile dependencies in advance; the runtime
sandbox has no outbound network for downloading packages.

### SDK provenance and acceptance limits

The public `daytonaio/daytona` repository reports that its main branch is no
longer maintained and core development moved to a private codebase in June
2026. The implementation was developed against API surfaces documented in
the public `v0.190.0` source tag, including file upload, process execution,
image-based sandbox creation, network blocking, resource configuration and
forced sandbox stop. This is source inspection of an archived tag, not proof
that `v0.190.0` is the currently supported hosted SDK release or that the
hosted service honors these settings identically today. The exact distribution
version is therefore host-configured and checked at runtime; it must be
confirmed against current Daytona vendor documentation before deployment.

Focused tests use fake SDK clients and do not invoke Daytona. They cover archive
validation, workspace upload, allowlisted command selection, remote policy
mismatch, nonzero exits, timeout/cancellation, and uncertain cleanup. They do
not prove actual network isolation, disk/PID quotas, forced process termination,
provider cleanup after host crash, restart reconciliation, or hosted SDK
compatibility.

No Daytona credentials were supplied, no live sandbox was created, and no
worker flag, Render setting, database record, or deployment was changed for
this implementation. The Engineering Worker remains disabled. Do not enable
remote test mode until the hosted-service compatibility and isolation gates,
including disposable synthetic task execution, have independent evidence.


## Daytona SDK v2 migration — 2026-12-06

The current Daytona documentation supplied for this integration identifies the
Python SDK installation range as `daytona[v0-sdk]>=2,<3` and documents the
versioned client namespace `daytona.v0.create()`. KDO now declares that SDK
range and routes sandbox create/get/delete operations through the explicit
`client.v0` namespace. The adapter retains an exact installed-version
comparison against the trusted `KDO_ENGINEERING_DAYTONA_SDK_VERSION` setting;
the range in requirements is not a substitute for recording the exact resolved
version in the worker deployment.

This update does not claim that the existing upload, process execution,
cancellation, network policy, resource reporting, or cleanup calls have been
validated against a live v2 sandbox. The supplied getting-started excerpt
confirms client construction and `v0.create()`, but not every advanced
operation used by this provider. Before enabling remote tests, check those
methods against the current Python SDK reference and run a disposable hosted
Hello World plus lifecycle test. The worker remains disabled and no sandbox
has been created by this change.

### SDK v2 configuration correction (2026-12-06)

The adapter now follows the current official SDK 2.x v0 reference more strictly:

- `DaytonaConfig` receives only the API key. SDK 2.x rejects the legacy `api_url` constructor option; `KDO_ENGINEERING_DAYTONA_API_URL` is not a supported setting for this v0 integration and must not be configured.
- v0 types, including `CreateSandboxFromImageParams` and `Resources`, are imported from `daytona.v0`, not the root `daytona` package.
- An optional region `target` is attached to the v0 create parameters rather than the shared `DaytonaConfig`; the deprecated config-level target is not used.
- The SDK 2.x sandbox-state events hub belongs to the v2 namespace; this adapter deliberately uses the v0 namespace and must not assume that v2 WebSocket events are available. KDO continues to rely on its own durable job state, bounded lifecycle calls, and restart reconciliation.

The regression test uses a synthetic SDK module to verify the import namespace, constructor arguments, and per-create target placement. It does not contact Daytona. A hosted sandbox acceptance test remains mandatory before activation.

The trusted adapter now caps configured Daytona resources at 4 vCPU, 8 GiB memory, and 10 GiB disk, matching the currently documented organization-level maximums; account-specific lower limits can still reject a create request.

Official reference: https://www.daytona.io/docs/en/python-sdk/
