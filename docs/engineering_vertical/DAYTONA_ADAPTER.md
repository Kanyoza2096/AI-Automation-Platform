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
