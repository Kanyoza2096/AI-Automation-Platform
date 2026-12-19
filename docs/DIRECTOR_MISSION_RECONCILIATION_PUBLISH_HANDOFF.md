# Director mission reconciliation and publish handoff contract

**Incident:** scheduled mission `mission_137824031295f65b1cd9` (2026-12-17)
**Authority:** advisory only. Director admission/dispatch is not publish
authorization; publishing still runs through the Action Kernel / governed
handoff and approval policy. Manual content requests are proposal-only unless
their durable receipt explicitly carries `publication_intent: true`. The current
Ships & Shrugs manual receipt says no post is published by that request; the
due-time scheduled path is the intended automatic publishing route.

## Observed production evidence

```text
Director workload dispatch receipt mission_id=mission_137824031295f65b1cd9 status=dispatched waves=2 follow_up_rounds=0 stop_reason=uncertain_worker_wave_requires_reconciliation
Director autonomous publish handoff receipt mission_id=mission_137824031295f65b1cd9 status=missing reason=receipt_missing
Director trusted verifier keys are not configured; independent task verification will fail closed
```

Two worker waves were dispatched. One wave finished with an uncertain agent
outcome (the NVIDIA Nemotron call timed out; the Cloudflare fallback completed
at the provider layer, which is not task verification). The governed publish
handoff was never attempted.

## Lifecycle trace

| Stage | Code path |
| --- | --- |
| Inbox request persisted | `core/event_consumer.py::_handle_scheduled_content_mission_request` |
| Proposal + auto-admission | `services/director/scheduled_mission_processor.py::process` / `_try_auto_admit_proposal` |
| Bounded dispatch | `scheduled_mission_processor.py::_dispatch_admitted_mission` → `services/director_workload_identity_client.py::DirectorWorkloadClient.dispatch_mission` |
| Swarm assessment / spawn | `POST /missions/{id}/orchestration/swarm/assess` → `services/director/api.py::assess_and_spawn_mission_swarm` |
| Worker wave | `POST /missions/{id}/orchestration/worker-wave` → `services/director/orchestration/worker_loop.py::run_spawned_wave` |
| Agent outcome persistence | `runtime.execute_agent` (adapter exception → `agent.status.changed` `outcome_unknown`), `store.finish_worker_wave_agent` |
| Advisory finalization | `POST /missions/{id}/orchestration/advisory/finalize` → `runtime.finalize_advisory_mission` |
| Publish handoff | `DirectorWorkloadClient.handoff_publish` → `POST /missions/{id}/orchestration/publish/handoff` → `core.publish_authorization.issue_internal_publish_decision` + `domain.publishing.canonical_pipeline.run_canonical_publish` (durable outbox) |
| Task verification (separate) | `runtime.verify_task` + `services/director/evidence_verification.py` |

### Why the receipt was "missing"

`dispatch_mission` stops on the first uncertain wave
(`stop_reason=uncertain_worker_wave_requires_reconciliation`), skips
`advisory/finalize`, and therefore returned `publish_handoff: null`. The
processor logged that `None` as `status=missing reason=receipt_missing`, which
is indistinguishable from a lost receipt. Publishing was correctly never
attempted: the publish handoff route requires a finalized mission in
`partial`/`review` state.

### Root cause classification

Multiple independent blockers, only the first two of which explain the logs:

1. **Uncertain worker wave handling (trigger).** The wave contained an
   `outcome_unknown`/`timeout` agent. A timeout after a durable execution claim
   is not proof that no adapter side effect occurred. The client correctly
   refused to finalize or publish.
2. **Receipt contract mismatch (observability defect).** The dispatch result
   omitted the publish handoff receipt in blocked states, so the operator saw
   `receipt_missing` instead of the real blocked reason.
3. **No durable reconciliation signal.** The inbox event is acknowledged, so
   nothing retried, and the only trace of the block was a log line. The audited
   operator reconciliation routes exist but are behind
   `KDO_DIRECTOR_WORKER_WAVE_RECONCILIATION_ENABLED`. Live DB inspection confirms
   migration 192's base reconciliation function is present, while migration
   194's audited function is absent and the feature flag is not set. Until an
   operator applies migration 194 and enables the flag, an uncertain wave cannot
   be reviewed through the audited route.
4. **Verification is blocked (separate, pre-existing).** No trusted verifier
   public keys are configured and no trusted canonical
   workspace/mission/task-scoped evidence source is connected, per
   `docs/WP04_VERIFICATION_AUTHORITY_CONTRACT.md`. Task verification therefore
   fails closed with `verification_evidence_source_unavailable` /
   `verification_authority_unavailable`. This does not cause the missing
   handoff receipt, and a model/provider completion is never evidence of task
   verification.

## What this change enforces

`DirectorWorkloadClient.dispatch_mission` now:

- derives a fail-closed `reconciliation` block from durable wave receipts and
  persisted mission agent statuses (ids and statuses only, never payloads);
- checks persisted uncertain agents **before** dispatching any new wave, so a
  retry cannot duplicate work, dispatch new specialists around an unresolved
  wave, finalize, or publish;
- never finalizes while any wave or agent is uncertain, and requires an
  explicit confirmed finalization receipt (`status: "partial"`, or a replayed
  terminal `"completed"`) with `publishing_authority_granted: false` and
  `external_actions_permitted: false` before calling the handoff;
- always returns an explicit `publish_handoff` receipt: `not_requested`,
  `blocked`, `invalid`, or a recognized handoff/outbox status
  (`queued_for_publication`, `pending`, `processing`, `published`, `held`,
  `failed`, `dead`, `uncertain`). Every receipt carries `mission_finalized`,
  `publication_queued`, `publication_started`, `provider_outcome_uncertain`,
  `external_actions_permitted: false` and a machine-readable `reason`. A
  replayed `uncertain` outbox is reported as an unknown provider outcome that
  needs `services/provider_reconciliation.py`, never as success.

`scheduled_mission_processor._dispatch_admitted_mission` now logs
`reconciliation_required` at ERROR with the blocked reason, unresolved wave and
agent counts, the operator route and `automatic_retry_permitted=False`. A
missing/invalid handoff receipt is logged as `status=invalid` with
`publish_permitted=false`; it is never treated as success.

## Operator runbook (no key material required)

1. Read the durable wave state:
   - `GET /missions/{mission_id}/orchestration/worker-waves`
     (requires `KDO_DIRECTOR_WORKER_WAVE_OBSERVABILITY_ENABLED`)
   - `GET /missions/{mission_id}/orchestration/worker-waves/{wave_id}`
2. If the wave contains any `dispatching`, `running` or `outcome_unknown`
   agent, the outcome is unknown. Review the persisted agent/task evidence; do
   not assume the provider fallback proves success.
3. Reconcile through the audited operator route as a signed workspace
   operator/admin/owner:
   - `POST /missions/{mission_id}/orchestration/worker-waves/{wave_id}/reconcile`
   - `POST /missions/{mission_id}/orchestration/worker-waves/reconcile-stale`
   - Requires `KDO_DIRECTOR_WORKER_WAVE_RECONCILIATION_ENABLED` and migration
     194's audited RPC (migration 192's base function is already present in
     production). These routes never retry an adapter, cancel a provider call,
     approve a task or publish.
4. Only after the wave is terminal can a later scheduled dispatch of the same
   mission finalize and request the governed publish handoff. The handoff
   remains gated by the Action Kernel, brand publishing policy, limits and the
   durable publish outbox.

## Verification contract still required (do not fabricate)

Task completion stays blocked until **all** of the following exist:

1. A trusted canonical workspace/mission/task-scoped evidence ingestion source
   that calls `EvidenceRegistry.add_evidence(EvidenceRecord)` with
   `authoritative`/`verified_primary` records, exact workspace, mission and task
   binding.
2. An independent verifier (distinct from every producer/agent/operator) that
   signs a `VerificationRecord` PASS with checked evidence hashes; accepted via
   `VerificationAuthority.issue_signed` and
   `EvidenceRegistry.add_verification`.
3. The verifier's **public** key configured by the operator in
   `KDO_DIRECTOR_TRUSTED_VERIFIER_KEYS` as
   `{"<verifier-id>":"<base64url raw Ed25519 public key or PEM>"}`. The private
   key stays in the verifier's secret manager. The Director never accepts a
   private key, and this repository does not generate or configure key material.

Persisted worker contributions and wave results are producer self-attestation.
They are not, and must not be wired as, canonical evidence. A provider
completion (including a successful fallback) is not verification.

## Residual blockers

- The live `automation_jobs_status_check` constraint still omits `DELEGATED`, even though the backend model supports it. Apply `migrations/231_automation_job_director_delegation_state.sql` before the next scheduled slot; otherwise the source job remains `CREATED`, is archived, and cannot satisfy the publish-handoff provenance check.
- The production database has migration 192's base reconciliation function,
  but migration 194's audited reconciliation function is absent. The
  KDO_DIRECTOR_WORKER_WAVE_RECONCILIATION_ENABLED feature flag is also not set.
  Applying migration 194 and changing the environment variable are operator
  actions outside this change.
- No trusted verifier keys and no canonical content evidence source are
  configured. Until both exist, canonical tasks cannot be verified PASS.
- A wave closed as failed/partial by reconciliation does not automatically
  retry the specialist; no automatic retry authority is granted.
