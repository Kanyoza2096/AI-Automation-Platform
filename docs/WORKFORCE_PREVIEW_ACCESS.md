# Temporary workforce preview access (operator runbook)

This document covers a temporary, revocable Design/Preview-only access path for
investigating KDO Adaptive Workforce capability inference. It grants no
execution authority.

## What the path does

`POST /director/missions/{mission_id}/orchestration/workforce/preview-access`

The route resolves the authenticated human principal from the canonical
`RequestContext`, enforces a fixed workspace/mission binding, the dedicated
permission and an opt-in flag, then calls the same read-only workforce preview
service as the standard preview route. It returns the normal typed preview
response plus a `preview_access` block.

It never:

- admits or approves a mission,
- executes or dispatches a task,
- spawns or registers an agent,
- mutates mission, task or agent state,
- publishes anything.

The response always carries `authority: "advisory_only"`,
`execution_authority_granted: false` and `execution_started: false`.

## Auth contract

All of the following are required:

| Requirement | Value |
| --- | --- |
| Authentication | Existing Director authentication (`Authorization: Bearer <Supabase JWT>`), or the existing KCPG signed human envelope |
| Principal | Verified human (`principal_type = human`, `auth_method = supabase_jwt`); machine, service, workload and species grants are rejected |
| Workspace | The verified context workspace must equal `ws-e6eb6528d5b9`; the caller cannot supply a workspace |
| Role | `operator`, `admin` or `owner` |
| Permission | `director:workforce:preview` |
| Mission | The URL mission must equal `mission_9d3eb02b590b51af5d65` |
| Feature flag | `KDO_DIRECTOR_WORKFORCE_PREVIEW_ACCESS_ENABLED` must be `true` |

The mission runtime must also be enabled for the deployment
(`KDO_DIRECTOR_MISSION_RUNTIME_ENABLED=true`). That is an existing deployment
flag, not part of this access path.

Request bodies are capped at 64 KiB by default (`KDO_DIRECTOR_WORKFORCE_PREVIEW_ACCESS_MAX_BODY_BYTES`,
bounded to 1 KiB–1 MiB) and only planning fields are accepted. Unknown fields,
including execution identifiers such as `idempotency_prefix`, are rejected with
HTTP 422. Requests are rate limited per workspace and actor (default 6 per
minute, `KDO_DIRECTOR_WORKFORCE_PREVIEW_ACCESS_RATE_LIMIT_PER_MINUTE`, maximum 60).

There is no cookie authentication, so there is no CSRF surface. CORS is the
platform's existing configuration; no new origin is added by this route.

## Enable temporarily after review

1. Review the code change and the target workspace/mission constants in
   `services/director/workforce/preview_access.py`.
2. Grant `director:workforce:preview` to the intended operator, or use a
   workspace `admin`/`owner` identity. `admin`/`owner` hold all workspace
   permissions by existing RBAC.
3. Set the flag in the Preview environment only:

   ```text
   KDO_DIRECTOR_WORKFORCE_PREVIEW_ACCESS_ENABLED=true
   ```

   Optionally tighten the rate limit and body cap:

   ```text
   KDO_DIRECTOR_WORKFORCE_PREVIEW_ACCESS_RATE_LIMIT_PER_MINUTE=3
   KDO_DIRECTOR_WORKFORCE_PREVIEW_ACCESS_MAX_BODY_BYTES=16384
   ```

4. Redeploy the Preview service so the environment is applied.
5. Confirm the identity is in the target workspace and has the required role.
6. Call the route from the authenticated Command Center and inspect the typed
   preview response.

> Code change alone does not enable production access. The flag is off by
> default, the workspace and mission are fixed constants, and no Preview,
> staging or production environment is modified by merging code.

## Disable or revoke

Do any of the following; each is sufficient to deny access:

- Remove `KDO_DIRECTOR_WORKFORCE_PREVIEW_ACCESS_ENABLED` or set it to `false`
  in the environment, then redeploy. The flag is read per request, so a restart
  is the reliable switch.
- Revoke `director:workforce:preview` from the identity, or downgrade the role
  below `operator`.
- Remove the identity from `ws-e6eb6528d5b9`.

Disabling the flag returns HTTP 404 `Workforce preview access is not enabled`
and records an access-denied audit event.

## Expected audit evidence

Every decision writes one row to the canonical `audit_logs` table through
`core.audit_service.AuditService`, and emits a structured log line. When the
Director app starts with a database-backed store and the canonical audit
service has no client yet, the app attaches that Supabase client to the service
so records persist instead of only logging.

Allowed:

- `action`: `director_workforce_preview_access_allowed`
- `result`: `success`
- `resource`: `director_workforce_preview_access`
- `resource_id`: the mission ID
- `actor`: the verified principal ID
- `workspace_id`: `ws-e6eb6528d5b9`
- `correlation_id`: the request correlation ID (`X-Correlation-ID` is echoed)
- `metadata`: route, reason `preview_allowed`, HTTP status, role, feature flag,
  `authority: advisory_only`, explicit false flags for admission, execution,
  spawn, dispatch, mutation and publish, and preview counts/statuses

Denied:

- `action`: `director_workforce_preview_access_denied`
- `result`: `denied`
- `metadata.reason` is one of:
  `preview_access_disabled`, `authentication_required`,
  `authentication_failed`, `authentication_unavailable`,
  `gateway_context_invalid`, `human_workspace_identity_required`,
  `workspace_not_permitted`, `permission_required`, `mission_not_permitted`,
  `mission_not_found`, `rate_limited`, `rate_limit_unavailable`,
  `request_too_large`, `invalid_request_body`,
  `workforce_contract_rejected`, `workforce_runtime_rejected`,
  `workforce_permission_denied`, `workforce_preview_unavailable`

Audit records never contain the request objective, task text, tokens, cookies
or any credential material.

## Security limitations

- This is a temporary investigation path, not a general workforce API.
- It is limited to one workspace and one mission by constants. Changing the
  target requires a reviewed code change, not an environment change.
- The permission check follows existing RBAC: workspace `admin` and `owner`
  identities hold all workspace permissions, including
  `director:workforce:preview`. Grant the permission explicitly to `operator`
  identities that need access.
- Rate limiting is per workspace and actor. It uses the existing
  `RateLimiter`, which falls back to process-local counters if Redis is
  unavailable. If the limiter cannot be constructed at all, the route fails
  closed with HTTP 503 `rate_limit_unavailable` and does not call the preview
  service.
- Audit persistence through `audit_logs` is best-effort. A structured warning
  is logged if the write fails.
- Disabling the flag requires an environment change and restart/redeploy of the
  service; it is not hot-reloaded across already-running workers.
