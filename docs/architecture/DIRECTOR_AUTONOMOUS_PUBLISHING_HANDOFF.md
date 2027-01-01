# Director Autonomous Publishing Handoff

> **Route status:** This document describes the optional Director mission-publishing route selected by `KDO_CONTENT_PUBLISHING_ROUTE=director`. Routine scheduled and manual posts default to the BrandScheduler → PostPublishWorkflow → Action Kernel path described in [ROUTINE_PUBLISHING_ROUTE.md](ROUTINE_PUBLISHING_ROUTE.md). Both paths retain independent Action Kernel authorization and provider-receipt checks.

Status: implementation is on the draft PR branch; not enabled in production.

Branch implementation now includes the separate `director:publish_handoff` capability and audited grant route, mission-specific `/orchestration/publish/handoff` endpoint, manual/scheduled durable trigger-receipt checks, plan fingerprint and KB evidence validation, brand publication/schedule/rate checks, a Redis brand admission lock, and canonical DecisionGate/outbox handoff. Migrations `230_director_manual_mission_receipt_lookup.sql` and `231_director_publish_handoff_audit_event.sql` must be applied before manual-trigger receipt verification and audited grant activation can work.

The grant has not been activated in production. The branch has not been merged or deployed, no production policy/identity was changed, and no post was published. CI and staging verification remain required.

## Product contract

Within the optional Director route, manual initiation and scheduled initiation are trigger modes, not approval modes. Both enter one Director-owned mission lifecycle:

`trigger -> Director admission -> dynamic swarm -> Knowledge Base retrieval -> drafting -> validation -> bounded publish authorization -> Action Kernel/outbox -> provider -> outcome/OODA`

No routine per-post human approval is required on either path. A manual trigger means a human requested the mission; it does not mean a human must approve the resulting post. A scheduled trigger means the scheduler submitted a due mission. Neither trigger label is itself authorization evidence.

## Authority boundaries

- Scheduler in Director mode: may submit a due, workspace/brand-bound mission. It cannot draft, approve, issue publish decisions, or call a social provider.
- Manual trigger in Director mode: may submit an authenticated workspace request. It cannot grant itself publish authority.
- Director: admits and orchestrates the mission, selects specialists dynamically, and validates mission evidence. Its ordinary advisory swarm identity remains unable to publish.
- Specialists: retrieve Knowledge Base material, draft, review, and return evidence. They receive no publishing credentials or external-action scope.
- Trusted backend handoff: the only component allowed to convert a validated, completed mission into a bounded DecisionGate decision and canonical Action Kernel/outbox intent.
- Publish worker: consumes only a persisted decision bound to the exact workspace, brand, platform, content digest, and idempotency key. A trigger/source string is never sufficient.
- Guardian, workspace policy, brand publication enablement, schedule limits, and Action Kernel authorization remain enforced. A failed or unavailable critical gate stops publication.
- Provider outcomes that cannot be confirmed remain `uncertain`; they must not be blindly retried.

## Trigger parity

The same validator and handoff implementation must serve both triggers. The only difference is the trusted trigger receipt:
- `manual`: authenticated request identity, workspace, brand, mission, and request id.
- `scheduled`: durable scheduler admission record with workspace, brand, due slot, schedule timezone, source job, request id, idempotency key, and fingerprint.

Do not infer either receipt from caller-controlled job fields or mission metadata alone. The receipt must be read from its authoritative durable store and match the canonical mission and task records.

## Mission evidence contract

Before creating a publish decision, the backend must verify all of the following from canonical persisted records:
1. Mission, workspace, and brand match exactly; mission is in the expected terminal-ready state.
2. Task manifest is complete and bounded. Exactly one accepted drafting contribution exists for the selected publish item.
3. A completed Knowledge Base retrieval task belongs to the same mission, workspace, and brand, and is a declared dependency of the drafting task.
4. KB contribution includes trusted `kdo-kb:` evidence references and source material. Internet research is not an acceptable substitute for the brand Knowledge Base.
5. Draft content is non-empty, within platform/brand limits, and passes the configured content validators. No question-ended Facebook captions.
6. Brand is active and publication-enabled. Scheduled triggers additionally pass the brand timezone, due-slot, daily-cap, and minimum-interval checks. Manual triggers still pass publication enablement and all applicable brand limits.
7. The exact canonical Action Kernel publish parameters are digested and bound into the authorization decision and durable outbox intent. The Director evidence envelope is persisted alongside them and must describe the same workspace, brand, platform, content, and idempotency key.

A failed check creates no publish decision and no external side effect. It produces a durable reason/evidence record for recovery or operator attention, not an approval task.

## Durable handoff and idempotency

The Director workload client now invokes the handoff immediately after successful advisory finalization for eligible manual and scheduled KB-grounded content missions. It requests the additional `director:publish_handoff` scope in a separate DPoP token; the existing swarm token is not widened. If that grant is absent, the client records a held handoff and does not block mission dispatch or mint publishing authority.

The backend handoff uses an ordered DecisionGate-plus-durable-outbox protocol to persist:
- mission and verified trigger receipt identifiers;
- workspace, brand, platform, and canonical task/evidence references;
- content digest and the exact canonical Action Kernel publish parameters in the DecisionGate record;
- the Director evidence envelope, including its `kdo-kb:` references and content digest;
- bounded DecisionGate decision id;
- deterministic mission idempotency key;
- outbox payload, state, and correlation.

Media rendering is deferred to the outbox worker so the authorized payload is stable across the durable queue. A replay with the same mission/item/idempotency key returns the existing handoff. The canonical outbox uses a deterministic item ID and preserves the Director evidence envelope. The worker never mints a missing decision. Before Action Kernel execution, the outbox drainer recomputes the caption digest, verifies trusted `kdo-kb:` references, rebuilds the canonical publish payload, requires the persisted decision parameters to match it exactly, and checks the DecisionGate parameter digest against that canonical payload. The drainer executes with the authorized `outbox` source so Council is not re-convened on an already-authorized entry-point publish. A decision without a successfully enqueued outbox item cannot cause a provider side effect. The provider is invoked only through the canonical Action Kernel/outbox path. Unknown provider outcome transitions to reconciliation/uncertain, not a second publish attempt.

## Required implementation sequence

1. Implemented on the draft branch: distinct Director publish-handoff capability, route mapping, audited grant endpoint, registry validation, renewal support, and focused tests. Production grant remains inactive.
2. Implemented on the draft branch: mission-specific handoff endpoint verifies manual/scheduled durable receipts, plan fingerprint, canonical task manifest, KB evidence, and workspace/brand binding.
3. Implemented on the draft branch: bounded DecisionGate decision and deterministic canonical outbox handoff, with brand lock, daily cap, minimum interval, due-slot, and publication-enable checks.
4. Added on the feature branch: contract tests for the canonical decision binding, outbox replay/idempotency, changed-content/media rejection, deferred rendering, authorized drainer source, and no-provider-call durable handoff.
5. Remaining: add comprehensive endpoint-level integration tests for both trigger modes, forged/missing receipts, cross-workspace/brand mismatches, incomplete KB evidence, duplicate handoff, brand limits, worker decision absence, and uncertain provider outcomes.
6. Deploy only after all CI checks pass, migrations 230/231 are applied in staging, and staging dry-run evidence is reviewed. Do not use a real social post as a test.

## Explicit non-goals

- No global change to `content_publish: single` as a shortcut.
- No direct provider credentials for agents.
- No source-label-based auto-authorization.
- No human approval for routine manual-triggered or scheduled posts.
- No production permission expansion or live publishing as part of tests.
- No internet research engine; content topics and source material come from the KDO Knowledge Base.
