# Native KDO Verification Engine

## Status

Implementation boundary introduced on `feat/native-kdo-verification-engine`.
This is not yet a production-connected verifier and does not unblock task
verification in the live workspace.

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
Changing `app.workspace_id` therefore cannot switch tenants. Provision one
restricted LOGIN role per workspace and its binding out-of-band after security
review; never share one verifier database login across workspaces. The migration
does not create login credentials or secrets.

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

The standalone app exposes liveness only. It deliberately does not report
readiness until the concrete evidence source, reviewer, canonical task source,
workload identity and database adapters implement real connectivity probes.
Composition alone is not evidence that the verifier can safely process tasks.

The factory is a deployable service boundary, not a completed production
deployment. Concrete producer-specific evidence and reviewer adapters, service
entrypoint/Render workload definition, workspace-specific restricted database
login and binding, Director caller registration/grants, and key publication
remain separate gates. No production secret, identity, DB role, grant, or
service has been provisioned by this PR.

## Remaining integration gates

1. Register a dedicated Director caller identity and explicitly grant only
   `verification:request` / `verification:read` after review; compose the
   workload token verifier, live grant resolver and DPoP verifier with the new
   adapter using a trusted canonical origin.
2. Implement the dedicated verifier workload identity and concrete independent
   reviewer; the standalone app factory and isolated environment key loader now
   define the service composition boundary.
3. Connect only verified producer-specific evidence adapters. The current
   Facebook health hydrator is a narrow source adapter, not a universal evidence
   source. Unsupported producer types remain blocked.
4. Mount the router only after the independent verifier service composition,
   durable store and producer-specific evidence source are ready.
5. Add public-key publication, overlapping rotation, emergency revocation, and
   real adapter-backed readiness diagnostics without exposing key material.
6. Wire the Director verification configuration endpoint to the actual
   repository/source connectivity checks. A configured public key alone must
   never report the evidence source as connected.
7. Provision a distinct least-privilege database LOGIN per workspace, bind it
   through the privileged-only workspace-binding table, and test that changing
   `app.workspace_id` cannot cross tenant boundaries.
8. Add integration tests across service identities, persistence restart/replay,
   cross-workspace access, key rotation/revocation, and negative/uncertain
   verification outcomes.

## Safety invariants

- No verifier private key in Director environment, logs, task records, or API
  payloads.
- No unsigned or unpersisted verification is accepted.
- No self-verification by the producer.
- No cross-workspace, cross-mission, or cross-task evidence binding.
- No verification outcome grants execution or publishing authority.
- Missing evidence, reviewer failure, persistence failure, unknown keys, and
  unsupported sources fail closed.
- Manually owner-added Knowledge Base entries retain the owner's existing trust
  policy. This engine does not impose evidence attachments as a KB qualification
  or publication prerequisite.
