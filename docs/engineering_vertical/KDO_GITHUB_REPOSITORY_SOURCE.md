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

This source adapter is not yet connected to the approved task workflow. It grants no
repository creation, dispatch, patch, merge, or release authority. New repository
creation is a separate explicit GitHub action through the guarded adapter method.
