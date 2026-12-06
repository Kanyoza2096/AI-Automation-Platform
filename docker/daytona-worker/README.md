# Daytona sandbox runtime image

This image is intentionally separate from the KDO Render application image.

- Includes Git, Python 3.12, and the KDO backend dependency set used by the current Python test profiles.
- Does not copy KDO source code, credentials, API keys, or tenant data.
- Does not start the KDO web process or Engineering Worker. Its default command is an idle `sleep`; the trusted provider runs only bounded, host-selected commands.
- Runtime network access is blocked by the Daytona sandbox policy. Build-time package downloads happen only in GitHub Actions.

## Build and publish

Pull requests that change this image, its workflow, or `requirements.txt` automatically build the image without publishing it. A successful PR image build is required before merge.

After the PR is merged:

1. Open the repository's **Actions** tab.
2. Run **Publish Daytona Sandbox Runtime Image** manually.
3. The workflow publishes a commit-tagged GHCR image and prints its immutable digest reference in the workflow summary.
4. The GHCR package is private by default. This adapter uses the Daytona v0 create API, whose documented image source must be publicly accessible; the private-registry credential workflow is documented for Daytona v2 and is not used here. If you approve public distribution of this dependency-only image, change the GHCR package visibility to **Public** in its package settings. The image contains no KDO source code or credentials. Do not expose a private registry token in KDO task environments or sandbox archives.
5. Set the digest reference from the workflow summary as `KDO_ENGINEERING_DAYTONA_WORKER_IMAGE` in the trusted Render environment.

Also set `KDO_ENGINEERING_DAYTONA_SDK_VERSION=2.8.0` to match the pinned backend dependency.

Do not set `KDO_ENGINEERING_TEST_EXECUTION_MODE=remote` or `KDO_ENGINEERING_REMOTE_TESTS_ENABLED=true` yet. First perform the disposable hosted acceptance test for image pull, private network policy, patch application, test execution, cancellation, deletion verification, and restart reconciliation.
