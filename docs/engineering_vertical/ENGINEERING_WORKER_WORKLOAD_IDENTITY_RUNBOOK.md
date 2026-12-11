# Engineering Worker — Native workload identity runbook

## Security contract

The dedicated Engineering Worker authenticates as the registered machine agent
in the Agent Registry. It does not log in as a human and does not use the
legacy `kny_` workspace API token as its identity.

The worker requests a short-lived Ed25519-signed DPoP credential. The credential
is bound to its registered public-key thumbprint, workspace, active session,
agent identity, and current `engineering:execute_build` grant. Each protected
build authorization is rechecked against the live registry and requires a
fresh, one-use DPoP nonce. The worker receives no Director, publishing,
deployment, approval, or general-purpose API scope.

## Provisioning sequence

1. Register the worker from Director → Strategy & Mission → Engineering Worker
   identity. This creates a `proposed` identity only.
2. On a trusted local machine, run:

   ```bash
   python scripts/generate_engineering_workload_key.py
   ```

   The script prints a 32-byte Ed25519 private seed in base64url and its public
   JWK. Do not share or commit the private seed.
3. Add `KDO_ENGINEERING_WORKLOAD_PRIVATE_KEY_B64` as a secret on the dedicated
   Render worker service. Add `KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN` as the
   HTTPS origin of the backend workload API (origin only; no path).
4. Paste only `PUBLIC_JWK_JSON` into the Director → Strategy & Mission →
   Engineering Worker activation panel. The owner/admin activation transaction
   atomically changes the proposed identity to active, declares and grants
   only `engineering:execute_build`, and creates the public-key binding and
   bounded session. It writes an audit event. It cannot overwrite an existing
   identity or key.
5. Copy the returned `agent_id` into the dedicated worker service as
   `KDO_ENGINEERING_AGENT_ID`. Keep `KDO_ENGINEERING_WORKER_ID`,
   `KDO_ENGINEERING_TENANT_ID`, and `KDO_ENGINEERING_WORKSPACE_ID` aligned
   with the registered worker and workspace.
6. Verify token issuance, DPoP nonce consumption, the exact build authorization
   receipt, and the worker's Daytona execution isolation before enabling the
   worker process.

## Runtime requirements

The backend workload issuer must already have its restricted signer database
login, Vault signing key, Agent Registry login, shared atomic Redis replay
store, issuer, audience, public origin, and workload environment configured.
The worker service requires the workload private-key secret and backend origin.
No private key is stored in Supabase; only the public JWK and thumbprint are
registered.

The worker bootstrap now reads `KDO_ENGINEERING_AGENT_ID` as its execution
actor. It rejects a non-Engineering-Worker agent identifier and a tenant /
workspace mismatch. Its host authorizer uses the DPoP workload client and
fails closed. There is no fallback to the legacy `kny_` API token.

## Safety gate

Keep `KDO_ENGINEERING_WORKER_ENABLED=false`. Identity activation is not worker
activation and does not dispatch a job. Do not enable polling until the
dedicated worker has the new secret and agent ID, the live nonce/token/resource
authorization flow has passed, and the isolated Daytona path has passed the
full acceptance suite. The previous `KDO_ENGINEERING_WORKER_API_TOKEN` and
`KDO_ENGINEERING_WORKER_ACTOR_ID` are legacy configuration and are no longer
used by the new authorizer; remove them only after the new path is deployed and
verified. Do not paste any secret into chat or commit it to Git.
