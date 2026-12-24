# KDO In-Container Verification Workload Isolation

Status: proposed implementation design; not enabled in production.

> Superseded for the current deployment: the verifier runs in-process on the
> main application (see `docs/VERIFIER_IN_PROCESS_TOPOLOGY.md`). The in-process
> verifier reads `KDO_VERIFICATION_*` directly from the service environment;
> there is no secret file. The two-process design below is retained for
> operators who choose a process-isolated verifier, and its supervisor now uses
> the same environment variables instead of a mounted JSON file.

## Decision

Keep the Native KDO Verification Engine in the existing KDO backend repository and existing Render service. Do not create a second Render service or add recurring infrastructure cost.

The verifier must run as a distinct process under a dedicated operating-system identity inside the existing container. It must not be mounted into the Director FastAPI process and must not share the web/engineering-worker Unix identity.

## Security boundary

The intended container process model is:

- A minimal root-owned supervisor validates the verifier environment and passes only the verifier keys to the isolated verifier process.
- The existing web application and engineering worker run as the unprivileged `botuser` UID/GID. They receive no verifier signing key, verifier database URL, registry read URL, or verifier DPoP Redis URL.
- The verifier runs under a separate `kdo-verifier` UID/GID. The supervisor passes only an explicit allowlist of verifier configuration and reviewer-provider credentials to that process.
- The verifier binds only to loopback (127.0.0.1), never to 0.0.0.0 or the public interface.
- The verifier signing seed is supplied through the `KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64` environment variable, never through a Docker build argument or a repository file. The supervisor narrows the verifier child environment to the exact `KDO_VERIFICATION_*` keys it needs.
- The supervisor validates the environment values with the shared typed validator and never logs them.
- The verifier's database login remains workspace-bound and least-privilege; its registry login remains read-only; its DPoP replay store remains mandatory. No service-role fallback is permitted.

The container supervisor is a trusted component. A compromise of root/supervisor remains a container compromise; this design specifically prevents ordinary web/worker processes running as `botuser` from reading verifier process memory or environment.

## HTTPS and request routing

The verifier must retain its HTTPS-only DPoP target validation.

- Director uses the existing KDO public HTTPS origin as the verifier base URL.
- The KDO web application exposes a narrow reverse-proxy route only for `/internal/verification/*`.
- The proxy forwards only the required Authorization, DPoP, Content-Type, and Idempotency-Key headers to the loopback verifier listener.
- The verifier computes the DPoP target from its configured public HTTPS origin plus the request path. It never trusts Host or X-Forwarded-Host supplied by the request.
- The loopback listener is not exposed through Render's public port. All requests must pass through the HTTPS edge and the existing KDO proxy path.
- Redirects are disabled. The proxy must preserve method, path, body, and status; it must not rewrite the DPoP target.

## Fail-closed startup

- If required `KDO_VERIFICATION_*` variables are absent or malformed, the supervisor does not launch the verifier and logs only a sanitized disabled reason. The main KDO web and worker processes continue to boot.
- If the verifier process exits or its readiness probes fail, verification requests return 503. The Director must not treat absence of a verifier as success or as permission to execute.
- The verifier readiness endpoint must prove database role/RLS/workspace binding, registry read access, DPoP Redis availability, and reviewer provider availability. Liveness alone is not readiness.
- The verifier child environment contains only the exact `KDO_VERIFICATION_*` and reviewer-provider keys it needs; unrelated platform credentials do not pass.
- Existing service-wide secrets remain available only to the existing app where needed. The verifier gets only the specific reviewer-provider credentials it requires, not unrelated platform credentials.

## Required implementation and validation before activation

1. Implement a root-owned supervisor with deterministic child lifecycle and signal forwarding. It must drop privileges before executing web, worker, and verifier commands.
2. Create distinct non-login UIDs/GIDs in the Docker image; ensure the Render secret-file group permissions do not make the file readable by `botuser`.
3. Add strict environment validation and an explicit reviewer-provider environment allowlist. The verifier must not inherit the full Render environment.
4. Add the loopback verifier listener and a narrowly scoped HTTPS-origin-preserving proxy route in the KDO web app.
5. Add tests proving:
   - `botuser` cannot read the verifier process environment;
   - the web and engineering worker child environments contain no `KDO_VERIFICATION_*` values;
   - verifier child environment contains no unrelated platform secrets;
   - verifier binds only to loopback;
   - proxy preserves DPoP method/target/path/body and refuses redirect following;
   - missing or malformed verifier environment disables only the verifier, never the main KDO app;
   - readiness is false when any required database, registry, Redis, or reviewer dependency is unavailable.
6. Build and test the container locally/CI. Inspect the final process tree, UID/GID mapping, file permissions, signal behavior, and memory budget.
7. Only after code review and CI pass, separately authorize production secret-file creation and configuration. Do not create signing keys, database roles, grants, bindings, Redis credentials, or migrations as part of code deployment.
8. Verify the live verifier readiness and perform an authenticated non-mutating read test before enabling Director requests.

## Explicit non-goals

- No separate Render service, paid worker, or additional recurring cost.
- No weakening of HTTPS/DPoP.
- No mounting the verifier router directly into the Director application process.
- No use of the Director's private key as the verifier key.
- No reuse of a service-role database credential.
- No automatic production provisioning or migration.
- No granting mission admission, execution, or publishing authority.

## Operational note

This is a design decision, not proof that the verifier is running. The production verifier remains disabled until the process isolation, proxy, secret-file, database, registry, Redis, and reviewer checks are implemented and verified.


## Director request integration

The Director's native mission runtime now has a fail-closed integration path to the isolated verifier:

- `DirectorWorkloadVerificationCredentialProvider` reuses the existing `DirectorWorkloadClient`; it does not create another signing key or token issuer.
- The client requests one exact scope per operation: `verification:request` for POST and `verification:read` for GET. These scopes do not include `director:dispatch`, `director:swarm`, or `director:publish_handoff`.
- Requests obtain the existing short-lived workload token, a one-time resource nonce, and a DPoP proof bound to the exact HTTPS method and verifier URL.
- If the resource nonce endpoint reports the registered session has expired, the existing proof-of-possession session-renewal flow is used once before retrying with a new scoped token.
- The Director accepts a returned record only when its workspace/mission/task/verification IDs match, the verifier ID matches the configured trusted verifier, the signer is independent of the producer, and the Ed25519 signature validates.
- A PASS record is registered with the Director's existing verification authority and evidence registry before the task transition is committed. UNCERTAIN, FAIL, insufficient evidence, invalid signatures, missing grants, and unavailable verifier dependencies do not verify the task.
- The task-verification request remains a human-operator lifecycle transition. The verifier does not approve tasks, dispatch work, complete missions by itself, or grant execution/publishing authority.

The web process receives only these non-secret Director-side selectors:

- `KDO_DIRECTOR_NATIVE_VERIFIER_ID`: exact verifier ID already present in `KDO_DIRECTOR_TRUSTED_VERIFIER_KEYS`.
- `KDO_DIRECTOR_NATIVE_VERIFIER_ORIGIN`: public HTTPS origin used by the verifier proxy; it must match the Director workload public origin and the verifier's configured public origin.

The Director workload agent must separately have active Agent Registry grants for `verification:request` and `verification:read` in the intended workspace. The client requests each scope separately and fails closed when either grant is absent. No Agent Registry grant or production environment value is provisioned by this code change.

These selectors deliberately do not use the `KDO_VERIFICATION_*` prefix, because the isolated process launcher strips that entire namespace from the web and engineering-worker environments. The `KDO_VERIFICATION_*` environment remains the source of verifier signing, database, registry, Redis, and public-origin configuration.


### Governed Agent Registry grant

A separate human-owner/admin endpoint is implemented at `POST /director/workload/identities/director/verification-authority`. It atomically adds only `verification:request` and `verification:read` to the existing Director identity, creates exactly two environment-bound ALLOW permission rows, and writes `director_verification_authority_granted` to the workload identity audit log. It does not add swarm, publish, mission-admission, or execution authority. Migration `232_director_verification_authority_audit_event.sql` only extends the audit-event check constraint; it has not been applied to production. The endpoint has not been called and no production grant has been created.

The existing Director session-expiry supervisor now bootstraps expiry using a `director:read`-only token. Session renewal validates and preserves the exact currently declared scopes, including the separately granted verifier pair; it does not add scopes during renewal.

The verifier's `KDO_VERIFICATION_DPOP_REDIS_URL` must point to the exact same Redis deployment and logical database used by the Director workload identity API. Director issues the one-time resource nonce; the verifier consumes that same nonce/JTI. A separate Redis instance or database would make every proof fail. The verifier supports either Redis TLS (`rediss://`) or Upstash HTTPS REST. For Upstash REST, `KDO_VERIFICATION_DPOP_REDIS_TOKEN` is required and must be stored only in the verifier Secret File. The REST adapter uses distributed SET-NX-EX for nonce creation and one atomic EVAL for nonce consumption plus proof-JTI claiming. It has no process-local fallback and fails closed on transport/authentication/command errors. This reuses the existing replay store and does not require another Redis service.
