# WP-04 verification authority contract

## Purpose

Task verification is a trust boundary. A caller may not turn a client-supplied
`VerificationRecord` into task completion, and an operator may not self-attest a
PASS. Only a trusted verifier can issue a record that the Director runtime
accepts.

## Trusted verifier configuration

Production configures the Director with a JSON object mapping verifier IDs to
Ed25519 public keys:

```text
KDO_DIRECTOR_TRUSTED_VERIFIER_KEYS={"independent-reviewer":"<base64url raw public key>"}
```

The public key may be a base64url raw 32-byte Ed25519 key or a PEM public key.
The private key stays with the verifier. The Director API never accepts a
private key, never accepts caller-supplied evidence as trusted evidence, and
never forwards caller input to `VerificationAuthority.issue()`.

If the variable is missing, malformed, or contains an invalid key, the runtime
starts with an empty authority. Independent verification then fails closed and
the API reports `verification_status: "blocked"`. It does not silently become
permissive.

`MissionOrchestrationRuntime` reads this environment variable when no authority
is injected, so every production runtime gets the same trusted verifier
configuration. Inject an explicit authority only when a deployment uses a
different trusted key source.

### Safe operator setup

1. Generate the Ed25519 keypair inside the verifier system, outside this
   repository. For example:
   `openssl genpkey -algorithm ED25519 -out verifier-private.pem` and
   `openssl pkey -in verifier-private.pem -pubout -out verifier-public.pem`.
2. Keep `verifier-private.pem` only in the verifier's secret manager. Never
   commit it, paste it into a request, or configure it on the Director.
3. Configure only the public key in `KDO_DIRECTOR_TRUSTED_VERIFIER_KEYS`.
   Treat the value as configuration, not as a secret, but still avoid committing
   deployment-specific values to the repository.
4. Use a verifier identity that is distinct from every producer engine, agent,
   and human operator. The operator who calls the verification endpoint is an
   attester of the lifecycle transition, never the verifier.
5. Rotate by adding the new public key under a new verifier ID, draining records
   signed by the old ID, then removing the old entry.

## Signed record contract

A trusted verifier signs the canonical JSON of a `VerificationRecord` with the
`signature` and `signer_key_id` fields removed. The signed record carries:

- `verification_id`, `workspace_id`, `mission_id`, `task_id`
- `verifier_id`, `producer_id`
- `method`, `independent`
- `evidence_refs`, `checked_evidence_hashes`
- `result`, `reason`, `verified_at`
- `signature` (`ed25519:<base64url>`), `signer_key_id`

`VerificationRecord` rejects a record whose `verifier_id` equals its
`producer_id`, and completion requires `independent is True`, `result == "PASS"`,
checked evidence, and a producer identity.

`VerificationAuthority.issue(record)` and `issue_signed(record)` are the same
trusted operation: both require a configured trusted verifier's valid Ed25519
signature. There is no unsigned issue path. A record is accepted only when:

- `signer_key_id == verifier_id`
- the signer key is configured in `trusted_verifiers`
- the canonical payload signature verifies
- the record is an independent PASS with evidence and checked hashes
- the verification ID is not already bound to a different signed payload

`is_issued(record)` applies the same checks. Unknown verifier IDs, unsigned
records, invalid signatures, tampered payloads, producer self-verification, and
conflicting or replayed verification IDs are rejected. A process-local binding
map rejects a reused verification ID carrying different content; the signature
itself remains valid across processes and restarts.

`MissionStateMachine` fails closed with
`task_verification_authority_unavailable` when no authority is attached, so a
direct state-machine caller cannot bypass the trust boundary.

## Evidence registry contract

`EvidenceRegistry` validates references against authoritative evidence records.
A reference must:

- resolve to a registered evidence record
- match the request workspace
- match the request mission and task when those scopes are supplied
- use an `authoritative` or `verified_primary` trust class
- be covered by an independent PASS verification for the same workspace,
  mission, and task
- have a checked hash matching either the evidence ID hash or the evidence
  content hash; a signed PASS/FAIL record must include the evidence ID hash for
  every reference it claims to have checked

The API runtime wires an `EvidenceRegistry` to the verification authority. The
registry starts empty. An empty registry is fail-closed state: evidence must be
registered by a trusted evidence source before a verification can complete a
task. Do not replace it with a permissive in-memory registry in production.

No trusted canonical workspace/mission/task-scoped evidence ingestion source is
connected yet. The runtime therefore fails closed with
`verification_evidence_source_unavailable` when an authoritative `verify_task`
or advisory `promote_advisory_task` call has no evidence registry. Optional
advisory references are only tolerated when a caller explicitly marks them
optional; missing evidence is never silently accepted.

The trusted evidence source integration is:

1. `add_evidence(EvidenceRecord)` for every authoritative record, scoped to the
   workspace, mission, and task.
2. Receive a `VerificationRecord` signed by a configured verifier and confirm it
   with `issue_signed(record)`.
3. `add_verification(record)` so the registry can associate the record with its
   evidence refs. The registry rejects an unknown evidence ref, a checked hash
   that does not bind the ref, and a reused verification ID carrying different
   content.

Only then can `validate_refs` return a `VerifiedEvidenceSet`. The API never
fabricates evidence records from caller input. Until a real source is
integrated, independent verification must remain blocked.

## API behavior

`GET /missions/{mission_id}/orchestration/verification-configuration` reports
the current trust boundary without exposing key material. It returns
`verification_blocked: true`, `verification_status: "blocked"`, the configured
verifier IDs (never keys), and `trusted_evidence_source_configured: false` while
no trusted evidence source is connected.

`POST /missions/{mission_id}/orchestration/tasks/{task_id}/verify` and
`POST /missions/{mission_id}/orchestration/tasks/{task_id}/promote-advisory`
return `verification_reference_independently_validated: true` only when the
persisted task result carries independent-verifier provenance, an independent
PASS, and distinct verifier/producer IDs. A rejected verification returns HTTP
409 with:

```json
{
  "accepted": false,
  "verification_status": "blocked",
  "verification_blocked": true,
  "verification_provenance": "unverified",
  "verification_reference_independently_validated": false,
  "verification_error": "<reason>",
  "verification_configuration": {
    "trusted_evidence_source_configured": false,
    "blocked_reason": "trusted_evidence_source_unavailable"
  }
}
```

A replay reports the persisted verification basis, not the current request.

## Advisory promotion

Advisory promotion uses the same authority. The runtime requires a trusted
signed record, binds `producer_id` to the contributing engine or agent, rejects
self-verification by that producer, and scopes evidence to the mission and task.
The persisted provenance is `independent_verifier_advisory`. The operator who
calls the endpoint is the attester of the promotion, not the independent
verifier, and operator attestation is never labelled as technical verification.

## Other process-local authorities

`GovernanceAuthority` also keeps issued approvals in process memory and
`ControlledAutonomy` creates one by default. Those approvals already fail closed
across processes because `is_issued` compares the exact issued object. If
approvals must survive restarts or be shared across workers, inject a durable
governance authority through the existing constructor boundary. Do not treat the
default in-memory authority as a durable approval store.
