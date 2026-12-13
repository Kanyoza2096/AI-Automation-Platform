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
private key and never forwards caller input to `VerificationAuthority.issue()`.

If the variable is missing, malformed, or contains an invalid key, the runtime
starts with an empty authority. Independent verification then fails closed and
the API reports `verification_status: "blocked"`. It does not silently become
permissive.

`MissionOrchestrationRuntime` reads this environment variable when no authority
is injected, so every production runtime gets the same trusted verifier
configuration. Inject an explicit authority only when a deployment uses a
different trusted key source.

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

`VerificationAuthority` accepts a record through one of two routes:

1. `issue(record)` for trusted in-process code and deterministic tests. No HTTP
   route calls this with caller input.
2. `is_issued(record)` when a configured trusted verifier signed the record.
   Signature validation is stateless, so issuance works across processes and
   restarts without shared mutable authority state.

Unknown verifier IDs, unsigned records, invalid signatures, and tampered
payloads are rejected. `MissionStateMachine` fails closed with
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

The trusted evidence source integration is:

1. `add_evidence(EvidenceRecord)` for every authoritative record, scoped to the
   workspace, mission, and task.
2. Receive a `VerificationRecord` signed by a configured verifier and confirm it
   with `issue_signed(record)`.
3. `add_verification(record)` so the registry can associate the record with its
   evidence refs.

Only then can `validate_refs` return a `VerifiedEvidenceSet`. The API never
fabricates evidence records from caller input.

## API behavior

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
  "verification_provenance": "unverified",
  "verification_reference_independently_validated": false,
  "verification_error": "<reason>"
}
```

A replay reports the persisted verification basis, not the current request.

## Advisory promotion

Advisory promotion uses the same authority. The runtime requires a trusted
issued record, binds `producer_id` to the contributing engine or agent, rejects
self-verification by that producer, and scopes evidence to the mission and task.
The persisted provenance is `independent_verifier_advisory`.

## Other process-local authorities

`GovernanceAuthority` also keeps issued approvals in process memory and
`ControlledAutonomy` creates one by default. Those approvals already fail closed
across processes because `is_issued` compares the exact issued object. If
approvals must survive restarts or be shared across workers, inject a durable
governance authority through the existing constructor boundary. Do not treat the
default in-memory authority as a durable approval store.
