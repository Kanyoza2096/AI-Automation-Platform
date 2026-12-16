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

`services/director/native_verification_engine.py` defines the verifier-side
contract and orchestration seam. It deliberately requires injected key,
evidence-source, reviewer, and durable-record-store dependencies. It does not
read Director environment variables or silently generate a key.

The initial tests cover signature validity, producer/verifier separation,
cross-scope evidence rejection, and fail-closed persistence behavior.

## Remaining integration gates

1. Implement the dedicated verifier workload identity and service composition.
2. Implement a durable append-only verification-record repository and migration
   with workspace/mission/task scope, unique verification IDs, payload hashes,
   signer key IDs, timestamps, and immutable audit fields.
3. Connect only verified producer-specific evidence adapters. The current
   Facebook health hydrator is a narrow source adapter, not a universal evidence
   source. Unsupported producer types remain blocked.
4. Add a narrow authenticated internal verification endpoint. Director may
   request a review and fetch signed results; it cannot invoke signing primitives
   or access verifier secrets.
5. Add public-key publication, overlapping rotation, emergency revocation, and
   readiness diagnostics without exposing key material.
6. Wire the Director verification configuration endpoint to the actual
   repository/source connectivity checks. A configured public key alone must
   never report the evidence source as connected.
7. Add integration tests across service identities, persistence restart/replay,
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
