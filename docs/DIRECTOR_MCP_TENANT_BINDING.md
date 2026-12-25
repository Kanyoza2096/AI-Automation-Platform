# Director MCP — tenant / workspace identity binding

Status: investigation complete; requirement clarified by the owner; one
additive code change implemented. No production environment, secret, feature
flag, database row or deployment was changed, and Director MCP remains
disabled.

## 1. The question

The read-only Director MCP bridge (`services/director/mcp_readonly.py`) reports
a `tenant_id` next to every `workspace_id`. The bridge previously took that
tenant from an operator-configured JSON map,
`KDO_DIRECTOR_MCP_WORKSPACES` (`{"workspace_id": "tenant_id"}`), so the value was
whatever the operator wrote. That raised the question: is there an
authoritative, durable workspace → tenant registry the bridge should read
instead?

The owner clarified the intended KDO identity convention: **`tenant_id` IS
`workspace_id` — one identifier, not two independently allocated IDs.** The
investigation below therefore tests that convention against the code and the
active composition rather than treating "tenant equals workspace" as an unsafe
fallback.

## 2. Verdict

The convention is **real and encoded in the platform**, but it is workspace-as-
tenant, not a workspace → distinct-tenant registry:

* KDO has a single-level tenancy model. `models/workspace.py` names `Workspace`
  the "Top-level tenant entity" and `migrations/003_workspaces.sql` makes
  `workspaces` the isolation root. There is no separate tenant record that owns
  a workspace.
* Every live identity path that carries both names enforces equality:
  * `services/director/workload_identity_api.py:1093` — engineering workload
    authorization returns 403 unless `body.tenant_id == principal.workspace_id`
    (and `body.workspace_id == principal.workspace_id`).
  * `services/kdo_engineering_worker_bootstrap.py:100-106` — production worker
    config is rejected unless `tenant_id == workspace_id`.
  * `services/kdo_engineering_workload_identity_client.py:229-233` —
    `authorize()` refuses any pair where the tenant is not the workspace.
  * `services/kdo_engineering_console_provider.py:473` — audit writes reject
    `tenant_id != workspace_id`, and every call site passes
    `tenant_id=workspace_id`.
  * `services/kdo_system_testing_worker.py:414-425` — "Tenant defaults to
    workspace", matching the authenticated route.
  * `services/director/api.py:5658-5663` — `_wp13_tenant_id` uses the
    workspace when the request context has no tenant.
* The platform's own adversarial tenancy certification reports tenants as
  workspace identifiers: `services/v68_16_multi_tenant_adversarial_certification.py:211`
  (`"tenants": [a.workspace_id, b.workspace_id]`).

So `tenant_id = workspace_id` is not invented here; it is the platform's
identifier convention and is enforced in the code paths that bind real actors.

## 3. What is *not* an authoritative tenant source

| Candidate | Verdict |
| --- | --- |
| `KDO_ENGINEERING_TENANT_ID` (production env) | Worker-scope claim, not a registry. It is read only by the engineering worker bootstrap (`services/kdo_engineering_worker_bootstrap.py:50`) and heartbeat (`services/kdo_engineering_worker_heartbeat.py:354`), and the bootstrap *rejects* any value that differs from `KDO_ENGINEERING_WORKSPACE_ID`. It therefore carries no information beyond the workspace identifier, and it is never read by the Director MCP bridge. |
| `DEFAULT_WORKSPACE_ID` | A workspace default (`main.py:1580`, workload session supervisor), not a tenant authority. |
| `public.tenants` (migrations/019) | Legacy table with `id`, `name`, `metadata`, `created_at` only — no workspace foreign key, so it cannot map a workspace to a tenant. Production has no rows. |
| `public.workspaces` | Workspace-keyed; has no `tenant_id` column. |
| `public.kdo_engineering_workspaces` / `kdo_engineering_tasks` / `kdo_engineering_worker_heartbeats` | Tenant-scoped *resource* rows. Empty for the target workspace. Rows are created by workflows; they are not an ownership directory. |
| `public.kdo_system_testing_runs` (353 rows, `tenant_id = workspace_id = ws-e6eb6528d5b9`) | Same convention in production data, but it is an execution record supplied by the authenticated principal, not a registry. `docs/NATIVE_KDO_VERIFICATION_ENGINE.md:512-519` explicitly forbids reusing it as a tenant directory. |
| `MultiOrganisationPlatform` / `SQLiteMultiOrganisationStore` (`services/director/multi_organisation.py`) | The only explicit workspace → tenant registry in the repo, with a unique workspace binding, HMAC-sealed rows and an audit trail — but it is SQLite-backed, requires `KDO_ORGANISATION_STORE_PATH` and `KDO_ORGANISATION_STORE_INTEGRITY_KEY` (absent from the production key list), and has **no production construction**: only tests import it. It also supports tenant ≠ workspace, so it is a different model. |
| `IdentityAccessHardening` / `IdentityAccessVerifier` (`services/v83_identity_access_hardening.py`, `services/director/tenant_boundary.py`) | Validates a *supplied* tenant/workspace pair against a durable identity store; it does not resolve one, and its default store is `:memory:`. |
| `TenantWorkspaceIsolation` (`services/v82_tenant_workspace_isolation.py`) | Resource→scope binding store, not a workspace ownership directory. |
| `CanonicalSystemTestingPrincipalFactory` (`services/director/orchestration/system_testing_identity.py`) | A tested seam that requires an injected `resolve_workspace` resolver; nothing injects one in production. |
| `TenantSocialAccountResolver` (`services/v69_tenant_social_account_resolver.py`) | Resolves a social account inside an already-supplied workspace; not a tenant directory. |
| `KDO_DIRECTOR_MCP_WORKSPACES` | Operator allowlist. It authorizes a workspace for MCP; it is not a registry and must not assert a tenant. |

`docs/NATIVE_KDO_VERIFICATION_ENGINE.md:502-508` reaches the same conclusion for
the *verification* boundary and forbids inferring a tenant from a workspace
there. That prohibition stays in force: the WP-04 verifier requires an
independent, separately reviewed authority, and nothing in this change touches
it. A read-only projection that reports the platform's identity convention is
not a verification authority and grants no execution or publish authority.

## 4. Is `ws-e6eb6528d5b9` the configured KDO workspace?

Repository evidence says yes for the production database:

* `migrations/227_engineering_worker_key_non_expiring.sql:15` targets the
  Engineering Worker's signing key in workspace `ws-e6eb6528d5b9`.
* `api/routers/posts.py:266-272` binds the New Nature brand
  `brand-f762c6f893b1` to the same workspace.
* `docs/new-nature-scripture-passage-evidence.md:111` and
  `docs/new-nature-web66-adapter.md:147` describe that workspace as the KDO
  production workspace.
* `tests/test_workspace_context_fail_closed.py:97` uses it as the default
  workspace in the fail-closed workspace test.

Because the bridge now derives the tenant from the KCPG-signed workspace and
never from an environment default, its correctness does **not** depend on
`DEFAULT_WORKSPACE_ID` or `KDO_ENGINEERING_TENANT_ID` holding this value. The
remaining operator check is that the gateway signs this workspace and that the
allowlist authorizes it.

## 5. What changed

`services/director/mcp_readonly.py`:

* `TENANT_BINDING_CONVENTION = "workspace_identity"` and
  `RESERVED_NON_WORKSPACE_SCOPES = {"platform", "unbound", "legacy_unclassified"}`
  are now declared contract, not an implicit assumption.
* `_validated_identity_bindings()` reduces the allowlist to identity mappings.
  An entry whose configured tenant differs from its workspace is **rejected**
  (`workspace_tenant_identity_mismatch`) rather than trusted, and the retained
  value is derived from the workspace — never copied from configuration.
* Reserved Director scopes are refused both at configuration
  (`reserved_non_workspace_scope`) and at request time
  (`workspace_scope_not_permitted`).
* The adapter exposes `tenant_binding_convention`,
  `tenant_binding_source = "signed_kcpg_workspace"` and
  `rejected_workspace_bindings`, and logs rejected bindings without their
  configured value.
* Tool envelopes carry `"tenant_binding": "workspace_identity"`, so an external
  client is told the basis of the tenant it receives. The audit line records it
  too.

Unchanged: the bearer requirement, the KCPG HMAC envelope (workspace/actor/role
are signed; no tenant header exists and none is read), the allowlist as an
independent second gate, the five read-only tools, redaction, rate limits,
replay rejection, workspace-scoped store calls, and the default-off flag.

## 6. Tests

`tests/test_director_mcp_tenant_binding.py` (20 tests) proves:

* the binding is declared and derived from the workspace, not copied from
  configuration;
* a non-identity or empty configured tenant is rejected and unusable;
* an empty allowlist does not fall back to `DEFAULT_WORKSPACE_ID`,
  `KDO_ENGINEERING_WORKSPACE_ID` or `KDO_ENGINEERING_TENANT_ID`, and an AST
  check pins the exact set of environment variables the module may read;
* a caller cannot supply a tenant through any header, and swapping the signed
  workspace invalidates the signature;
* two allowlisted workspaces bind to their own tenant with no bleed;
* reserved scopes cannot be served even if they appear in the allowlist;
* a mutated in-memory binding map fails closed;
* gateway and backend agree because both use the same workspace identifier, and
  an environment map with a foreign tenant is refused.

`tests/test_director_mcp_readonly.py` and `tests/test_director_mcp_route.py`
were updated to the identity map and still pass (53 tests).

## 7. Residual gaps and the durable path (not implemented)

The convention is code-enforced but not schema-enforced and not stated in a
single normative identity document. If KDO ever moves to distinct tenants (one
tenant owning several workspaces), the bridge must stop deriving the tenant and
read a registry instead. That requires an owner decision plus:

1. **Migration** — `public.kdo_tenant_workspace_bindings` with
   `workspace_id TEXT PRIMARY KEY`, `tenant_id TEXT NOT NULL`,
   `enabled BOOLEAN NOT NULL DEFAULT TRUE`, `policy_version`, `created_by`,
   `created_at`, `reviewed_by`, `reviewed_at`, `version INTEGER`, plus
   `UNIQUE (workspace_id)` and a CHECK rejecting empty values and reserved
   scopes. A `kdo_tenant_workspace_binding_audit` table records every attempt.
2. **SQL functions** — `register_tenant_workspace(...)`, `disable_...`,
   `review_...` exposed only to `service_role` with `REVOKE ALL` from `public`,
   `anon`, `authenticated`, matching migrations 234/242; updates require an
   explicit reviewer and a new `version` (no silent overwrite), and a workspace
   can never be rebound without disabling the previous binding first.
3. **Resolver** — one `resolve_workspace(workspace_id)` implementation, exact
   match, fail closed on missing / disabled / ambiguous / unreadable; injected
   into the bridge, never read from request data.
4. **Production inputs** — a reviewed owner identity for the registrar, and the
   durable store reachable from the Director process. No environment-supplied
   workspace/tenant pair may bootstrap rows.
5. **Activation order** — migrate, register the binding with an audit trail,
   verify with a live read, then flip `KDO_DIRECTOR_MCP_ENABLED`; the allowlist
   remains the second gate and must still contain the workspace.

Until that exists, the identity convention here is the truthful one: it is the
platform's actual tenancy model, and every mismatch fails closed.

## 8. Activation checklist (operational, unchanged by this work)

1. Gateway signs `ws-e6eb6528d5b9` (or the intended workspace) in the KCPG
   envelope; it never sends a tenant.
2. `KDO_DIRECTOR_MCP_WORKSPACES` contains that workspace with the same value
   (`{"ws-e6eb6528d5b9": "ws-e6eb6528d5b9"}`); any non-identity entry is refused
   and logged.
3. `KDO_DIRECTOR_MISSION_RUNTIME_ENABLED` is on, and the bridge runs on a single
   instance while replay/rate-limit state is process-local.
4. `KDO_DIRECTOR_MCP_ENABLED` is turned on last, by the owner.
