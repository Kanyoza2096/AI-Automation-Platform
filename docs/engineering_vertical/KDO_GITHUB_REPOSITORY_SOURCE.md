# Trusted GitHub repository source acquisition

The trusted backend resolves the task's credential-free GitHub repository reference,
checks repository identity/state with its configured GitHub adapter, resolves the
requested branch/tag to a full immutable commit SHA, and downloads that commit's
tarball through the GitHub API. The bearer credential is sent only to api.github.com.
The redirect must target codeload.github.com and match the exact owner/repository path;
the credential is deliberately omitted from the codeload request.

Tarball extraction rejects path traversal, absolute paths, multiple archive roots,
duplicate paths, symlinks, hardlinks, special files, excessive file counts, and
oversized files/archives. Credential-bearing paths and files are excluded. The source
is hydrated into a disposable task-scoped directory, then initialized as a local
synthetic Git baseline so existing patch primitives can operate on it.

The synthetic local commit hash is not the GitHub commit. The workspace result stores
both values separately; the GitHub commit SHA remains the authoritative upstream base.

The trusted worker host injects this adapter into the approved Phase 16.2 workflow.
The adapter hydrates each bound task from its immutable upstream commit, and the
artifact lifecycle stores a base snapshot before queueing. The source archive is
packaged for Daytona patch application/testing without forwarding GitHub credentials.
This grants no repository creation, patch approval, merge, or release authority.
New repository creation is a separate explicit GitHub action through the guarded
Action Kernel path described below.


## Engineering Console integration

The Engineering Console provider can list repositories and bind an existing repository
to a proposed task. It verifies repository access and state, resolves the selected
branch/tag to a full commit SHA, and persists that immutable SHA into the task before
plan submission. The plan is then reviewed and approved with its repository context
already fixed. A repository binding cannot be changed after it is set; exact retries
are idempotent.

The console routes are workspace-operator-only:
- `GET /api/v1/engineering/console/repositories`
- `POST /api/v1/engineering/console/tasks/{task_id}/repository`
- `POST /api/v1/engineering/console/repositories` (creation)

For the current single-operator deployment, the environment-provided GitHub token is
bound to one workspace only, selected by `KDO_ENGINEERING_GITHUB_WORKSPACE_ID` or
the configured `DEFAULT_WORKSPACE_ID`. Other workspaces receive no GitHub repository
capability. Repository creation is separately disabled by default and requires
`KDO_ENGINEERING_GITHUB_REPOSITORY_CREATE_ENABLED=true` plus an explicit API
confirmation. New repositories default to private and are not automatically bound to
a task.

This environment token is a deployment-scoped integration, not a user OAuth grant.
A multi-tenant rollout must replace this single-workspace binding with a durable,
workspace-owned GitHub App/OAuth connection before exposing repository inventory to
multiple tenants.


### Governed repository creation

Repository creation is registered as the high-risk, irreversible
`github_repository_create` Action Kernel contract. The console requires a
decision ID; Action Kernel validates that it is approved, workspace-bound, and
specifically authorizes `github_repository_create`. The provider does not call
GitHub's creation endpoint directly. If the durable Action Kernel cannot be
initialized or the decision is missing, rejected, or bound to another action
or workspace, creation fails closed. The creation feature flag alone is not
authorization.
