# Native KDO Verification Engine

## Status

Implementation boundary introduced on `feat/native-kdo-verification-engine`.
This is not yet a production-connected verifier and does not unblock task
verification in the live workspace.

The branch now contains the engine, append-only ledger migration,
workspace-bound least-privilege store, narrow internal API, Ed25519/DPoP workload
authentication adapter, isolated key provider, standalone app factory, a
canonical Director task source, a verified KDO evidence source, a schema-strict
independent reviewer, and an opt-in runtime composition with readiness probes.
Every adapter is covered by deterministic unit/contract tests. No live
PostgreSQL, Agent Registry, Redis, LLM credential or workload identity was
available, so no integration test in this document has been executed.

## Deployment boundary

The Verification Engine is hosted inside KDO but runs as a separately identified
workload. "Independent" means independent of Director and of the task producer;
it does not require a separate cloud provider or Render service.

- Director orchestration does not own or receive the verifier private key.
- The verifier receives its Ed25519 private key only from its own secret-provider
  boundary at process composition time.
- Director is configured with public keys only.
- The verifier has no publishing, mission-admission, task-execution, or Director
  authority.
- The verifier's API accepts scoped task identities, not caller-supplied
  `EvidenceRecord` or claims that an arbitrary producer has passed.
- Evidence is loaded through a trusted, producer-specific source adapter and
  must match the exact workspace, mission, and task.
- The reviewer must be a verifier-owned independent component. A producer cannot
  review its own work.
- A signed verification is persisted before it is returned to Director.

## Initial code boundary

`services/verification/engine.py` defines the verifier-side
contract and orchestration seam. It deliberately requires injected key,
evidence-source, reviewer, and durable-record-store dependencies. It does not
read Director environment variables or silently generate a key.

The initial tests cover signature validity, producer/verifier separation,
cross-scope evidence rejection, and fail-closed persistence behavior.

## Canonical task source

`services/verification/canonical_task_source.py` implements
`DirectorCanonicalTaskSource`. It reads the task row and mission aggregate that
Director committed and refuses to verify anything else. It requires:

- the mission row to be a `workspace` mission for the requested workspace,
- the task row to be a `workspace` task in the same workspace and in the
  mission's `task_ids`,
- the task payload's own `id` (or legacy `task_id`), `mission_id`,
  `workspace_id` and `scope_type` to agree with the URL scope,
- the task row, task payload and mission `state_snapshot.task_status` to all say
  `completed`,
- a non-empty objective from the canonical task payload, bounded to 2000
  characters,
- the producer to come from Director's own `state_snapshot.task_results`, never
  from an engine-supplied field.

`PostgresMissionTaskReader` is the read-only implementation. It runs
`SET TRANSACTION READ ONLY`, proves the verifier login is a restricted
`kdo_verification_writer` member bound to the requested workspace, pins
`app.workspace_id` transaction-locally, and then issues one exact-scope SELECT.
It refuses to construct without `KDO_VERIFICATION_DATABASE_URL` and never falls
back to a privileged client. The verifier migration grants SELECT and installs
forced, workspace-bound RLS policies on `director_tasks` and
`director_missions`; operators provision only the dedicated login and its
binding.

## Evidence source

`services/verification/evidence_source.py` implements
`KdoTestingEvidenceSource`. It accepts exactly one ref scheme:

```
kdo.testing.evidence:<evidence_id>
```

`<evidence_id>` is the primary key of a record in the append-only
`public.kdo_system_testing_evidence` ledger (migration 229). The adapter:

1. reads the refs Director recorded for this exact mission and task from
   `public.director_mission_events` (`engine.evidence.submitted`,
   `task.completed`), joined back to the mission's workspace scope,
2. resolves each id in the ledger and requires the record's workspace to match,
3. recomputes the payload digest and the record hash, then verifies the whole
   tenant chain from genesis with the shared contract helpers in
   `services/kdo_system_testing_contracts.py`,
4. emits an `EvidenceRecord` with `trust_class="verified_primary"`, the ledger
   record hash as `content_hash`, and provenance naming the ledger, run,
   sequence, event type, chain head and journal binding.

`verified_primary` here means the record exists in the append-only ledger, its
digest and tenant chain are intact, its workspace matches, and Director's journal
bound the ref to this task. It does not mean the recorded observation is
semantically true; judging that is the reviewer's job.

Any unresolved, unsupported, duplicated, cross-workspace, over-limit or
chain-invalid ref fails closed. Ref contents are never executed, resolved as a
URL, or read from the producer's own store.

The System Testing Engine now accepts an explicit `mission_id` and `task_id`
when enqueuing a run. It embeds the exact workspace/mission/task tuple in each
`test_started` and `test_result` evidence payload and returns bounded
`kdo.testing.evidence:<evidence_id>` refs with the completed run result.
Mission and task IDs must be supplied together; the worker reads them back from
the persisted run request, not from worker-supplied execution arguments.

The caller must still attach those returned refs to Director's canonical
`engine.evidence.submitted` event for the same task. The verifier does not
infer or create Director journal entries.

The existing WP13 Facebook health-observation source is **not** accepted as
generic mission evidence: a ref such as `hash:<...>` is rejected with
`unsupported_evidence_ref_scheme`. Producer-supplied `EvidenceRecord` objects
are never accepted by the API or the engine.

The verifier independently parses each immutable evidence payload and
requires its embedded `workspace_id`, `mission_id`, and `task_id` to match the
canonical task being reviewed. A valid hash chain and a matching Director
journal ref are not sufficient by themselves. This closes same-workspace
cross-task evidence reuse at the verifier boundary.

Legacy run-scoped records without the embedded tuple remain ineligible.

## Director producer adapter

`services/director/orchestration/system_testing_adapter.py` adds an explicit
Director adapter for the native System Testing Engine. It accepts only a
workspace-scoped canonical `MissionTaskContext` with capability
`system.verify.read_only` and a non-empty Director attempt identity. The
adapter always enqueues the `whole_kdo` suite in `read_only` mode; no task
input can select staging mutation, certification, publishing, or another
external action.

The adapter requires an injected trusted principal factory. The factory must
return a `TestingPrincipal` for the exact context workspace and an explicit
`kdo.testing.mutate` grant, used only for the engine's internal queue and
append-only evidence writes. The System Testing Engine now preserves explicitly
narrowed principal scopes instead of expanding them to every capability of the
role. The adapter never calls the certification operation. Its contribution
has `authority="none"` and `side_effect_class="internal_record"`.

Queue idempotency is bound to workspace, mission, task, Director attempt, and
suite. A terminal failed suite stores its result and evidence refs, so replay
returns the original result rather than attempting to execute a completed run
again. Failed assertions are reported as findings on a completed Director
adapter invocation: the test run itself completed, while the suite outcome is
FAIL. Runtime/process errors and cancelled runs remain failures.

On successful adapter return, the existing Director orchestration runtime
writes the contribution's `kdo.testing.evidence:<evidence_id>` refs into its
canonical `engine.evidence.submitted` journal event for that same task. The
runtime's bounded journal ref allowance is 50, enough for the full current
read-only whole-KDO catalog.

The adapter is **not registered by default**. It can be added to
`build_default_adapter_registry` only when both the System Testing Engine and
the trusted principal factory are explicitly injected. The production Director
composition currently supplies neither, so this code change does not activate
the adapter in the live service. A live persisted-run integration check and
the independent verifier deployment gates remain outstanding. Do not bypass
those gates or weaken verifier checks.

## Independent reviewer

`services/verification/reviewer.py` implements `KdoIndependentReviewer` over the
existing KDO model-routing gateway (`LLMGateway.complete_async_structured`). It
adds no endpoint and no credential of its own.

- The prompt contains the canonical objective, evidence metadata, and only
  allowlisted structured test observations extracted by the trusted evidence
  adapter (`test_id`, normalized outcome, and bounded duration). Free-form
  payload fields such as `detail` are never sent to the model, so producer text
  cannot inject instructions into the reviewer.
- The response must match an exact local schema: `result`, `reason`,
  `citations`, `criteria`, with bounded lengths, no unknown keys, and
  `result` restricted to `PASS`, `FAIL`, `UNCERTAIN`, `INSUFFICIENT_EVIDENCE`.
- Every citation must name a supplied evidence id **and** repeat its exact
  `content_hash`. Unknown ids, fabricated hashes, duplicate citations and
  criteria that reference uncited evidence fail closed.
- A `PASS` is accepted only when every read-only test in the current
  System Testing catalog is represented exactly once, every evidence record is
  cited with its exact hash, every structured outcome is `passed`, and every
  stated criterion is met. A `FAIL` requires at least one independently
  retrieved structured failed test observation and an unmet criterion.
  Missing, malformed, duplicate, incomplete, or contradictory observations
  deterministically downgrade the decision to `UNCERTAIN` with a
  `deterministic_consistency_veto:<code>` reason. The bounded citation capacity
  supports the full current catalog.
- Provider and model identity are mandatory, optionally restricted by
  `KDO_VERIFICATION_REVIEWER_ALLOWED_PROVIDERS`, and recorded in the signed
  `method` field together with the gateway request id and a decision digest,
  bounded to 200 characters. The digest binds the reviewer version, result,
  reason, citations, criteria, provider, model, request id, objective hash and
  supplied evidence hashes. The full reviewer transcript is not persisted;
  only its digest is retained.

The reviewer is advisory. It cannot certify evidence by itself, and its output
never grants execution or publishing authority.

## Durable record ledger

`migrations/20261216103000_native_kdo_verification_records.sql` adds an
append-only verification ledger with workspace/mission/task scope, unique
verification IDs, canonical record JSON, payload hashes, signer key IDs,
result and timestamps. The table is protected by forced RLS and a dedicated
`kdo_verification_writer` role with SELECT/INSERT only; a trigger rejects
UPDATE/DELETE. RLS requires both the transaction-local `app.workspace_id` and
an administrator-managed binding from the immutable PostgreSQL `session_user`
to exactly one workspace. The binding table has a unique database-role key and
unique workspace key, and the verifier role has SELECT but no write privileges.
The migration also installs forced workspace-scoped RLS policies and SELECT-only
grants for the verifier on canonical Director task, mission, journal, and System
Testing evidence tables. Changing `app.workspace_id` therefore cannot switch
tenants. Provision one restricted LOGIN role per workspace and its binding
out-of-band after security review; never share one verifier database login
across workspaces. The migration does not create login credentials or secrets.

`services/verification/postgres_store.py` implements insert-once persistence,
identical retry idempotency, conflict detection and exact-scope reads. Before
setting the transaction scope it verifies that the current database login is
enabled and bound to the requested workspace; a missing or mismatched binding
fails closed. The engine
and API explicitly support both synchronous PostgreSQL adapters and asynchronous
adapters, so the production store is not accidentally awaited as a coroutine. It refuses
missing dedicated DSN configuration, privileged role membership, unsigned
records and records that do not prove verifier/producer separation. It never
falls back to Supabase service_role or Director credentials.

## Internal API boundary

`services/verification/api.py` adds a deliberately unmounted FastAPI router
with two narrow operations: request verification for a canonical task and read
an exact-scope persisted result. It accepts no caller-supplied evidence or
producer identity. The router requires an injected cryptographic workload
authenticator, a canonical task source, the verifier engine, and the record
store; it rejects missing composition, wrong service identity, wrong workspace,
and missing `verification:request` / `verification:read` scopes. The caller
identity is represented as a service principal, not a human identity. The
router validates that newly returned records are signed, independent and
correctly scoped.

The router remains deliberately unmounted from the production app. The new
`services/verification/workload_auth.py` adapter now bridges KDO's existing
short-lived Ed25519 workload tokens, live Agent Registry grants and per-request
DPoP proof into the router's narrow service-principal contract. It uses a
configured trusted origin rather than the incoming Host header and rejects
tokens carrying unrelated Director capabilities. The two verification scopes
are added to the Director workload allowlist, but remain inert until separately
declared and explicitly granted to the dedicated caller in the live registry.
No identity, permission grant, key, or production configuration is provisioned
by this PR.


## Standalone verifier workload composition

`services/verification/service.py` now provides a separate FastAPI application
factory. It is not imported or mounted by `main.py`. The factory requires an
explicit evidence source, independent reviewer, canonical task source, record
store, cryptographic workload authenticator, and expected Director service ID.
Missing adapters prevent service composition; there are no permissive in-memory
or Director-process fallbacks.

`services/verification/key_provider.py` loads one 32-byte Ed25519 seed only
inside the verifier process from these secret/configuration variables:

- `KDO_VERIFICATION_VERIFIER_ID`
- `KDO_VERIFICATION_SIGNING_KEY_ID`
- `KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64`

The verifier ID and signing key ID must match the signed-record contract. The
provider exposes a base64url public-key representation for controlled
publication to Director configuration, but does not generate, persist, log,
or rotate private keys. The private-key field is excluded from object
representations. Secret delivery, access policy, rotation and emergency
revocation remain operator-owned. Do not put these variables on the Director
web service.

The standalone app exposes liveness always. It exposes `/health/ready` only
when the composing process supplies explicit non-mutating probes. The runtime
supplies a database probe and a reviewer-configuration probe; both fail closed
and neither calls a model or writes to a database. The database probe requires
an enabled workspace binding for the connected login and RLS policies on every
table the verifier reads.

`services/verification/runtime.py` composes the real adapters for a standalone
process (`python -m services.verification`). It is not imported by `main.py`, and
it adds no Render service or other deployment configuration. Every dependency is
read from an explicit variable; a missing or malformed value raises
`VerificationRuntimeConfigurationError` naming only the variable:

| Variable | Purpose |
| --- | --- |
| `KDO_VERIFICATION_VERIFIER_ID` | Verifier identity and signed-record `verifier_id` |
| `KDO_VERIFICATION_SIGNING_KEY_ID` | Must equal the verifier ID |
| `KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64` | 32-byte Ed25519 seed, verifier-only secret |
| `KDO_VERIFICATION_DATABASE_URL` | Dedicated workspace-bound verifier login |
| `KDO_VERIFICATION_DIRECTOR_SERVICE_ID` | The only accepted Director workload agent id |
| `KDO_VERIFICATION_PUBLIC_ORIGIN` | Trusted HTTPS origin used for the DPoP target URI |
| `KDO_VERIFICATION_DIRECTOR_WORKLOAD_ISSUER` | Workload token issuer |
| `KDO_VERIFICATION_DIRECTOR_WORKLOAD_AUDIENCE` | Workload token audience |
| `KDO_VERIFICATION_DIRECTOR_WORKLOAD_PUBLIC_KEY_B64URL` | Director verification public key only |
| `KDO_VERIFICATION_DIRECTOR_WORKLOAD_KEY_ID` | Key id for that public key |
| `KDO_VERIFICATION_REGISTRY_READ_DATABASE_URL` | Read-only Agent Registry login |
| `KDO_VERIFICATION_DPOP_REDIS_URL` | Atomic DPoP nonce/replay store |
| `KDO_VERIFICATION_REVIEWER_CALLER` | Optional gateway policy tag, default `verification_reviewer` |
| `KDO_VERIFICATION_REVIEWER_ALLOWED_PROVIDERS` | Optional comma-separated provider allowlist |
| `KDO_VERIFICATION_REVIEWER_MAX_TOKENS` | Optional reviewer output bound |
| `KDO_VERIFICATION_MAX_CHAIN_RECORDS` | Optional evidence-chain read bound |

The runtime holds the Director **public** key only. `StaticEd25519PublicKeyProvider`
raises if asked for a Director signing key. The verifier never receives
`KDO_DIRECTOR_SIGNER_DATABASE_URL` or any Director private key material.

Composition itself opens no connection and mutates nothing. Database and Redis
clients are constructed lazily; readiness is the only code path that connects.

The factory is a deployable service boundary, not a completed production
deployment. Provisioning the per-workspace database login and binding, the
read-only registry login, the Redis instance, the verifier seed, the Director
public key and LLM provider credentials remain separate operator gates. No
production secret, identity, DB role, grant, migration or service has been
provisioned by this PR.

## Operator-run integration checks (not executed here)

Live PostgreSQL, the Agent Registry, Redis and LLM providers were not available
in this environment. The following checks are deliberately left unconfigured and
must be run by an operator after provisioning:

1. **Workspace DB login and binding.** Connect with the dedicated login and run
   `SELECT session_user, workspace_id, enabled FROM public.kdo_verification_workspace_bindings WHERE database_role_name = session_user::text;`.
   Confirm exactly one enabled row for the intended workspace and no
   `service_role` membership.
2. **Source read privileges.** The verifier migration installs the SELECT
   grants and forced workspace-scoped RLS policies for
   `director_tasks`, `director_missions`, `director_mission_events` and
   `kdo_system_testing_evidence`. As the dedicated login, confirm the source
   queries execute under the bound workspace and return no data outside it.
   The runtime readiness probe verifies the exact policy names, policy roles,
   workspace/session predicates and that neither the login nor writer role owns
   the tables.
3. **Cross-workspace denial.** With the same login, attempt to read another
   workspace's task and mission. Confirm zero rows or an error, never data.
4. **Append-only denial.** Confirm `UPDATE` and `DELETE` on
   `kdo_verification_records` fail for the verifier login.
5. **Director workload identity.** Mint a short-lived Director workload token
   with only `verification:request` / `verification:read`, present a matching
   DPoP proof for the configured origin, and confirm the verifier accepts it.
   Then confirm a token with any other scope, a replayed nonce, a wrong origin or
   a wrong service id is rejected.
6. **Reviewer provider.** With real LLM credentials configured, run one
   verification for a completed task whose journal refs resolve to valid
   `kdo.testing.evidence:` records. Confirm the signed `method` names the actual
   provider/model/request id and that a deliberately partial citation set is
   downgraded to `UNCERTAIN`.
7. **Readiness.** Confirm `/health/ready` returns 200 only with the login,
   table policies, reviewer caller and provider configuration all present, and
   503 with only check names when one is removed.

## Remaining integration gates

1. Register a dedicated Director caller identity and explicitly grant only
   `verification:request` / `verification:read` after review; compose the
   workload token verifier, live grant resolver and DPoP verifier with the new
   adapter using a trusted canonical origin. **Not provisioned.**
2. Provision a distinct least-privilege database LOGIN per workspace, grant
   membership in `kdo_verification_writer` only, and insert its one enabled
   row in the privileged-only workspace-binding table. The migration supplies
   the SELECT-only table grants and forced workspace RLS policies. Never share
   one verifier login across workspaces. **Not provisioned.**
3. Distribute the Director workload **public** verification key to the verifier
   and the verifier public key to Director. Define overlapping rotation,
   revocation, and a key-id rollout plan. The runtime accepts one static public
   key today. **Not provisioned.**
4. Deliver the verifier signing seed and rotate it without downtime. The
   verifier ID must equal the signing key ID, so rotation also changes the
   trusted verifier identity unless a key-id indirection is added. **Not
   provisioned.**
5. Bind evidence to mission/task inside the producing engine's ledger payload.
   The System Testing Engine now persists and replays this tuple, and the
   verifier independently checks it. **Implemented in this PR.**
6. Add public-key publication, overlapping rotation, emergency revocation, and
   real adapter-backed readiness diagnostics without exposing key material.
   Readiness now covers database/policy and reviewer configuration; it does not
   perform an LLM call or a verification.
7. Wire the Director verification configuration endpoint to the actual
   repository/source connectivity checks. A configured public key alone must
   never report the evidence source as connected.
8. Add live integration tests across service identities, persistence
   restart/replay, cross-workspace access, key rotation/revocation, and
   negative/uncertain verification outcomes. The repository currently has
   deterministic fake-adapter contract tests only.
9. Decide whether the verifier may read the Agent Registry directly with a
   read-only login or must call a narrow Director endpoint. The runtime currently
   assumes a read-only registry login. **Security decision outstanding.**
10. The System Testing Engine now emits task-scoped
    `kdo.testing.evidence:<evidence_id>` refs, and the opt-in Director adapter
    journals them through the canonical runtime path. Production composition
    does not yet inject the engine/principal factory, so live refs are not yet
    being produced by Director missions. **Runtime wiring and live integration
    test outstanding.**

## Safety invariants

- No verifier private key in Director environment, logs, task records, or API
  payloads.
- No unsigned or unpersisted verification is accepted.
- No self-verification by the producer.
- No cross-workspace, cross-mission, or cross-task evidence binding.
- No producer-supplied evidence or producer-supplied producer identity is
  accepted as authoritative.
- A reviewer `PASS` cannot be produced without full citation coverage, matching
  content hashes and met criteria; the adapter downgrades inconsistent output.
- Raw evidence payloads are never sent to the reviewer model.
- No verification outcome grants execution or publishing authority.
- Missing evidence, reviewer failure, persistence failure, unknown keys, and
  unsupported sources fail closed.
- Manually owner-added Knowledge Base entries retain the owner's existing trust
  policy. This engine does not impose evidence attachments as a KB qualification
  or publication prerequisite.


### Production tenant identity composition gate

The Director System Testing adapter's injected principal factory is a security
boundary, not a convenience callback. Before it can be wired into production,
it must resolve the task workspace through an authoritative, durable
workspace-to-tenant registry and obtain a dedicated service actor identity from
that same trusted composition. It must not infer `tenant_id` from
`workspace_id`, task inputs, environment-provided caller values, or the
System Testing API's legacy `_tenant_for()` fallback. The resulting
`TestingPrincipal` must contain non-empty tenant, workspace and actor identity;
its workspace must exactly match the canonical task workspace; and its role
and scopes must be exactly `operator` and `kdo.testing.mutate`. Certification
scope and every additional scope are rejected. The adapter performs these
checks before queue access.

No verified durable workspace-to-tenant resolver is currently connected to the
active Director startup composition. Consequently this adapter remains
unregistered in production. The new principal checks strengthen the injected
seam; they do not themselves provision an identity, establish a tenant mapping,
or enable the adapter. Production activation still requires a reviewed durable
resolver, service-identity issuer, and live integration tests against the
actual identity and isolation stores.

### Tenant registry discovery result (2026-12-16)

A repository schema review found no production-wired PostgreSQL workspace-to-tenant registry that can safely issue the System Testing service principal:

- The foundational `public.workspaces` table (migration 003) is keyed by workspace ID and has no tenant ID.
- `public.workspace_members` (migrations 003/010) binds users to workspaces; it does not establish a canonical tenant ID or a dedicated Director service actor.
- Existing PostgreSQL tables with both `tenant_id` and `workspace_id` (for example, engineering task/artifact tables) are tenant-scoped resource records, not an authoritative workspace ownership registry.
- `services/director/multi_organisation.py` contains an explicit tenant/workspace registry, but it is a separate SQLite-backed store. Its startup wiring and production durability/authority are not established in the canonical Director composition inspected for this PR.
- Director workspace admission and mission tables are workspace-scoped, not tenant-mapping authorities.

Therefore the principal-factory seam remains intentionally unconfigured. Do not infer tenant IDs from workspace IDs, resource rows, user membership, task inputs, or environment variables. Activation requires a separately reviewed, durable authoritative resolver and an explicitly provisioned service actor/grant. This discovery changes no production configuration or data.


### Workspace-to-tenant registry resolver

The existing multi-organisation registry now exposes an exact workspace lookup:
`SQLiteMultiOrganisationStore.resolve_workspace(workspace_id)` reads the
unique workspace row and validates its stored integrity fingerprint, while
`MultiOrganisationPlatform.resolve_workspace(workspace_id)` additionally
rejects disabled or missing bindings. This is a resolver primitive, not proof
that production has a populated registry or that the Director currently uses
it. The System Testing adapter remains opt-in until production startup supplies
a durable registry instance and a separately authenticated service-principal
factory. No tenant is inferred from task payloads, engineering records, or
workspace identifiers.


### Canonical System Testing service-principal factory

The Director integration now includes `CanonicalSystemTestingPrincipalFactory`. It requires two independently injected dependencies: a workspace-to-tenant resolver exposing `resolve_workspace`, and a trusted workload identity issuer exposing `issue`. It resolves the task's exact workspace first, rejects missing, disabled or mismatched bindings, then requests a short-lived service identity for the `kdo-system-testing` audience with exactly `kdo.testing.mutate`. The returned verified identity must be authenticated, have service principal type, match the resolved tenant/workspace and audience, contain a non-empty actor ID, carry exactly the requested scope, and be unexpired. It produces an operator principal only after all checks pass.

This is a tested composition primitive, not production activation. The real durable registry and workload identity issuer are not yet provisioned or injected by Director startup. No environment-derived tenant/actor fallback or MCP caller identity is accepted by this factory. The default adapter registry remains unchanged and the production adapter remains disabled until those trusted dependencies and live cross-workspace tests exist.

### Director startup and workload-issuer compatibility review (2026-12-16)

A second composition review traced the actual lazy Director mission-runtime path rather than relying only on module-level availability:

- `services/director/api.py::_get_mission_runtime` constructs the runtime with `build_default_adapter_registry(director_store=director.store)`. It does not pass the System Testing Engine or a principal factory. The adapter therefore remains absent from the live registry; the separate engine on the outer FastAPI app is not implicitly visible to this Director composition.
- The native workload-token issuer in `core/director_workload_identity.py` is not a drop-in implementation of the System Testing service-identity issuer. It issues tokens with `actor_type="agent"` and `sub="agent:<agent_id>"`, and resolves an active Agent Registry grant for an exact workspace, agent, key thumbprint and scope. The System Testing principal factory deliberately requires an authenticated `principal_type="service"` assertion for audience `kdo-system-testing`. Treating an ordinary agent token as that service assertion, or silently relabelling its actor type, would weaken the identity contract and is not acceptable.
- The workload-token issuer can remain a trusted building block only if a separately reviewed service-identity protocol is designed around its real semantics. That protocol must bind a dedicated service actor to the canonical tenant/workspace pair, validate the exact audience and scope, verify a short-lived signed assertion and expiry, and preserve the agent/service distinction. No such service issuer or verified assertion adapter is currently implemented.
- The existing multi-organisation SQLite resolver is also not enough to activate the adapter. Its durable constructor requires the durable identity authority, isolation boundary and resource ledger; the production Director startup path inspected here does not construct or inject that platform, and the registry has no demonstrated authoritative bootstrap source for the production workspace mappings. A file path and integrity key alone would provide durable storage, not proof that the rows are canonical tenant ownership.

**Decision:** keep the System Testing adapter opt-in and unregistered in production. Do not wire `app.state.kdo_system_testing_engine` directly into the Director runtime, do not instantiate an empty tenant registry from environment variables, and do not adapt agent tokens by relabelling them as service identities. The next valid implementation step requires an authoritative workspace-binding source and an explicitly designed, provisioned service-identity issuer; only then should the Director runtime pass both dependencies into `build_default_adapter_registry`. Until then the fail-closed default is intentional.

### Additional identity-source review (2026-12-16)

The repository-wide follow-up also checked existing authentication and tenant records:

- `core/request_context.py::RequestContext` carries `workspace_id`, principal, role and authentication metadata, but has no `tenant_id`. `bind_from_auth_identity` copies the authenticated workspace only; it does not resolve a tenant.
- The WP13 helper in `services/director/api.py::_wp13_tenant_id` falls back from a missing request-context tenant to the workspace ID. That fallback is explicitly unsuitable for this verifier's tenant boundary and must not be reused.
- The System Testing MCP actor registry (`KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES`) does bind an actor to an operator-configured tenant/workspace/role tuple. However, its own security contract states that HMAC proves possession of a shared secret, not issuer identity. It is safe only behind a trusted internal signer/gateway; it is not by itself a canonical workspace-to-tenant registry or a service-identity issuer for Director.
- The v8.3 `IdentityAccessHardening` store validates tamper-checked identities and sessions against a tenant/workspace pair already supplied to it. Its constructor defaults to `:memory:`, and the inspected Director startup does not inject a durable instance or use it as a workspace mapping authority. It therefore cannot independently resolve the missing tenant binding.
- The v8.2 isolation store records resource-to-tenant/workspace bindings; it is not a workspace ownership directory and cannot safely be queried as a general workspace-to-tenant resolver without a canonical resource binding and durable authority lifecycle.

**Integration decision remains unchanged:** no current production-wired component provides both (a) an authoritative, durable workspace-to-tenant resolution and (b) a separately authenticated short-lived System Testing service identity. The safe next implementation is to integrate those two authorities once their canonical source, durable deployment, signer trust and revocation lifecycle are explicitly established. Until then, the adapter stays opt-in and production-inactive.

### Tenant-bearing schema cross-check (2026-12-16)

A migration search found several tables that store both `tenant_id` and `workspace_id`, but none is a canonical directory for all production workspaces:

- The KDO Engineering task/workspace tables (migrations 138–151) store tenant/workspace scope on engineering tasks and task worktrees. Their rows are created for engineering workflows and are not a complete, authoritative mapping for ordinary Director workspaces.
- System Testing durable queue/schedule tables (migrations 229–230) persist a tenant/workspace pair supplied by the authenticated principal; they do not establish that pair independently.
- Legacy API-token and other resource records carry scope for their own credential/resource. They are not a general workspace ownership registry.
- The core `workspaces` relation remains workspace-ID based and has no canonical `tenant_id` column in the inspected schema. The legacy `tenants` relation has no canonical workspace foreign key.

Therefore, selecting one of these task/resource records as the tenant directory would create an incomplete and circular trust source. No schema change is justified until the platform defines the canonical owner of workspace-to-tenant relationships.

### Platform contract required before production activation

The remaining blocker is a platform ownership and identity contract, not another
adapter implementation. The following requirements define the acceptance
boundary for the platform team; they intentionally do not select or create a
new source of truth.

**1. Canonical workspace ownership**

- The platform must name one authoritative owner for workspace-to-tenant
  relationships and document who may create, transfer, disable, and audit a
  binding.
- Every active workspace must resolve to exactly one active tenant. Missing,
  duplicate, disabled, or conflicting bindings must fail closed.
- The resolver must read from the platform's durable production authority,
  not from task, artifact, API-token, membership, queue, or other resource rows.
- Workspace transfer must be an explicit audited operation with defined
  treatment of existing missions, tasks, evidence, database bindings, and
  verifier records. A resolver must not silently reinterpret historical data.
- Director startup must receive the resolver as an explicit dependency and
  verify its availability before registering the System Testing adapter.
  An empty local registry or an environment-supplied workspace/tenant pair is
  not an acceptable bootstrap mechanism.

**2. Dedicated System Testing service identity**

- The platform must define a distinct service principal type and issuer. An
  ordinary Agent Registry token remains an agent identity and must never be
  relabelled as a service identity.
- The issued assertion must be signed by a trusted issuer and bind issuer,
  subject/service actor, audience `kdo-system-testing`, tenant, workspace,
  exact scope `kdo.testing.mutate`, issued-at, expiry, unique token ID, and
  key ID.
- The issuer must verify that the service actor is enabled and has the exact
  workspace grant at issuance. The receiving boundary must validate signature,
  issuer, audience, tenant/workspace equality, exact scope, expiry, key status,
  and revocation/replay policy.
- Tokens must be short-lived. Key rotation must support an overlap window,
  explicit key IDs, emergency revocation, and auditable retirement. Private
  signing material must remain in the issuer's secret boundary.
- The resulting System Testing principal remains an internal queue/evidence
  writer only. It must not gain certification, mission admission, task
  execution, publishing, or general operator authority.

**3. Ordered activation gates**

1. Platform owners document and approve the canonical ownership authority and
   lifecycle, including transfer and revocation semantics.
2. Implement and test the resolver against that authority, including unknown,
   disabled, conflicting, transferred, and cross-tenant workspace cases.
3. Define and implement the dedicated service-identity issuer and verifier,
   including short expiry, exact-scope grants, key rotation, revocation, and
   replay protection.
4. Add production Director composition that injects both verified dependencies;
   retain the adapter as unregistered when either dependency is absent or
   unhealthy.
5. Run staging integration tests using real isolated identities and durable
   stores: same-workspace success, cross-workspace denial, disabled binding,
   expired/revoked token, wrong audience/scope, restart/replay, and evidence
   persistence/retrieval.
6. Verify readiness and audit evidence, then obtain a separate explicit
   production deployment approval. This PR and its passing CI do not authorize
   migration application, secret provisioning, production wiring, or deploy.

Until all gates pass, the supported state is the current fail-closed one:
verification components and deterministic tests exist on this branch, while
the Director System Testing adapter remains absent from production runtime.


### Director API client (2026-12-18)

The Director now has a dedicated DirectorNativeVerificationClient adapter for
the standalone verifier API. It supports only the verifier request and read
operations, supplies a deterministic idempotency key derived from the
verification ID, applies a bounded HTTP timeout, disables redirect following,
and sanitizes transport and server errors. Every returned record is parsed
against the versioned verification contract and checked for exact
workspace/mission/task/verification identity, expected verifier and signer key
IDs, producer/verifier independence, and a valid Ed25519 signature before it
can be returned to Director code.

The client does not contain or load a signing key. Its injected credential
provider must create short-lived workload credentials and a DPoP proof bound
to the exact HTTP method, canonical URL, and registered Director workload
session. It is asked only for the exact allowlisted capability set
verification:request and verification:read; no dispatch, execution, or
publishing scopes are accepted by this client. The same verification ID is
sent as both the request body key and Idempotency-Key, so callers must reuse
the ID when safely retrying a timed-out request.

This is an explicit integration seam, not production activation. The current
Director startup still lacks a provisioned, dedicated verification caller
identity and a credential provider composed from the live Agent Registry grant,
DPoP nonce/replay store, and dedicated workload signing key. The verifier's
independent public key must also be distributed to Director through an approved
trust configuration. Consequently the client is not mounted into the active
mission runtime, and no task status is changed by this PR. Do not reuse
KDO_DIRECTOR_AGENT_PROOF_KEY_B64 or the verifier's private signing seed for
this caller. Production activation requires those separate credentials and
public-key trust to be provisioned and verified in staging first.

## Isolated service packaging and deployment readiness

The repository has a standalone executable entrypoint at
`python -m services.verification` (`services/verification/__main__.py`),
which calls `services.verification.runtime:main` and binds Uvicorn to
`0.0.0.0:$PORT` (default 8000). The runtime is intentionally not imported by
the Director app. At this revision the repository has **no Render Blueprint
manifest** (`render.yaml` is absent), so this change does not invent a
project-wide Blueprint convention or silently add an auto-deploying service.
Create a separate **Private Service** from this repository/branch only after
reviewing the deployment settings: build with the repository's Python
requirements, start with `python -m services.verification`, expose no public
route, and use an internal service identity/origin consistent with the
Director workload token's audience and DPoP origin policy. Do not attach the
Director's production secret group.

### Environment contract

Required, verifier-service-only values (never copy private material into the
Director service):

- `KDO_VERIFICATION_VERIFIER_ID`, `KDO_VERIFICATION_SIGNING_KEY_ID`: stable
  verifier and Ed25519 key identifiers; current implementation requires them
  to match.
- `KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64`: base64-encoded 32-byte Ed25519
  seed, held only in a dedicated verifier secret store/KMS boundary. Rotate by
  key ID with an explicit overlap plan; publish only the corresponding public
  key to Director. Never reuse `KDO_DIRECTOR_AGENT_PROOF_KEY_B64`.
- `KDO_VERIFICATION_DATABASE_URL`: dedicated per-workspace verifier LOGIN
  DSN. The login inherits only `kdo_verification_writer`, has no BYPASSRLS,
  superuser, role/database creation or replication privilege, and is bound to
  exactly one workspace in `kdo_verification_workspace_bindings`.
- `KDO_VERIFICATION_REGISTRY_READ_DATABASE_URL`: separate read-only registry
  identity, not a service-role or Director DSN.
- `KDO_VERIFICATION_DPOP_REDIS_URL`: the exact same Redis deployment and logical
  database used by the Director workload identity API. Supports either
  `rediss://` Redis or an Upstash HTTPS REST endpoint. For Upstash REST, also
  provide `KDO_VERIFICATION_DPOP_REDIS_TOKEN` in the verifier Secret File.
  Replay writes use strict distributed SET-NX-EX and atomic EVAL operations;
  there is no process-local fallback.
- `KDO_VERIFICATION_DIRECTOR_SERVICE_ID`,
  `KDO_VERIFICATION_PUBLIC_ORIGIN`,
  `KDO_VERIFICATION_DIRECTOR_WORKLOAD_ISSUER`,
  `KDO_VERIFICATION_DIRECTOR_WORKLOAD_AUDIENCE`,
  `KDO_VERIFICATION_DIRECTOR_WORKLOAD_PUBLIC_KEY_B64URL`, and
  `KDO_VERIFICATION_DIRECTOR_WORKLOAD_KEY_ID`: pin the expected Director
  workload identity, exact origin, issuer/audience and public key only.

Optional bounded reviewer/runtime controls:
`KDO_VERIFICATION_REVIEWER_CALLER` (default
`verification_reviewer`),
`KDO_VERIFICATION_REVIEWER_ALLOWED_PROVIDERS` (comma-separated provider
allowlist; empty means use the existing gateway caller policy),
`KDO_VERIFICATION_REVIEWER_MAX_TOKENS` (128–4096, default 1800), and
`KDO_VERIFICATION_MAX_CHAIN_RECORDS` (1–100000, default 5000).
The existing KDO model gateway must be configured with the approved reviewer
provider credentials in the verifier's own secret boundary and must report the
reviewer caller as allowed. Do not embed provider credentials in code or the
Director service.

### Readiness contract

`/health/live` is process liveness only. `/health/ready` must return 200 only
when the workspace-fenced verification DB and RLS policies pass, the registry
read connection is available read-only, DPoP Redis answers its ping, and the
reviewer gateway has configured providers and permits its caller. It returns
503 with sanitized per-dependency states on any failure. A successful readiness
probe does not prove a production workspace binding, key custody, Director
client integration, or durable signed-record readback; those require isolated
staging integration tests. Never treat liveness as readiness.

### Explicit activation blockers

No live migration was applied, no production role/binding or secret was
provisioned, and no isolated service was deployed in this work. Before claiming
operational readiness, verify all of: isolated service startup, restricted
per-workspace DB login and forced RLS, independent Ed25519 private-key custody
with Director holding public key only, the separately implemented Director
client, Redis-backed DPoP replay across process restart, reviewer provider
credentials, and a signed record persisted then read back from the durable
ledger under the same workspace scope. The KB evidence-review setting is
unrelated and remains untouched.

### Director verification-authority audit prerequisite

The Director API and PostgreSQL repository already implement the owner-authorized
`/workload/identities/director/verification-authority` operation. It adds only
`verification:request` and `verification:read`, with no execution,
mission-admission, or publishing authority. Its repository transaction records
`director_verification_authority_granted` in
`agent_workload_identity_audit`.

The existing production audit-event CHECK constraint does not yet allow that
event. Apply
`migrations/20261218130000_director_verification_authority_audit_event.sql`
before invoking the endpoint. This migration changes only the event-type
allowlist; it does not grant either capability or modify any identity,
permission, session, key, or workspace binding. The endpoint remains an
explicit owner/operator action and must not be invoked automatically by
startup, deployment, migration, or verifier health checks.

The migration is a prerequisite for a future separately approved production
grant. Passing its migration test is not evidence that the grant was made.
After the migration is separately approved and applied, the owner-authorized
endpoint must still be explicitly invoked with an audited reason. The resulting
two permissions must be checked against the exact production Director identity
and environment before configuring the verifier caller.

### Same-container supervisor status

The currently deployed KDO Autonomous System service starts the verifier
supervisor in the existing container. This is process supervision only; it is
not evidence that the verifier has activated. The supervisor must continue to
refuse activation when its dedicated secret file, database identities,
workspace binding, trusted Director workload identity, or DPoP replay store
is absent. Do not infer readiness from a live Render deployment or
`/health/live`; use the verifier's dependency-aware readiness check and a
signed-record persistence/readback integration test.



### Read-only Agent Registry boundary (2026-12-18)

The standalone verifier resolves the Director's current workload grant through
`PostgresVerificationRegistryReader`, not the registry writer repository.
Its dedicated LOGIN must inherit only `kdo_agent_registry_reader`; the reader
group is NOLOGIN, NOBYPASSRLS, and has SELECT-only grants on the four Agent
Registry source tables plus the workspace-binding table.

The registry LOGIN must have exactly one enabled row in
`kdo_verification_workspace_bindings`. Registry RLS derives its permitted
workspace from that row using `session_user`, rather than trusting the
application-set `app.workspace_id`. The reader connection also executes
`SET TRANSACTION READ ONLY` and rejects service_role, BYPASSRLS, privileged
role attributes, extra role memberships, missing bindings, and ambiguous
bindings. The verifier's write-capable evidence connection remains separate
and is not reused for Agent Registry reads.

Migration `233_verification_registry_readonly_role.sql` creates the NOLOGIN
reader group and policies only. It does not create a LOGIN/password or insert
a workspace binding; those remain separately provisioned with secure
credential handling. No Director verification scopes are granted by this
migration.
