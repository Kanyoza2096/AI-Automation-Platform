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
