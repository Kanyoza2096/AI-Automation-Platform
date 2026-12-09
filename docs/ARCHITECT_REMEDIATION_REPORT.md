# Architect Review Remediation Report

Status: draft remediation tranche. Local deterministic fakes only. Not production integration, not deployed, not live-verified, not merged.

- Repository: `Kanyoza2096/AI-Automation-Platform`
- Branch: `fix/architect-remediation-20261207`
- Base: `feat/wp15-ecosystem-expansion`
- Draft PR: https://github.com/Kanyoza2096/AI-Automation-Platform/pull/603 (target `staging`)
- Merge recommendation: do not merge. Independent review required; several follow-ons are blocked.

## Evidence levels used

| Level | Meaning |
|---|---|
| implementation | Code path exists and is exercised by a local test. |
| local fake proof | Deterministic local fake/adapter-boundary test. No live service. |
| production integration test | Would require a real DB/provider/worker and is not claimed here. |
| deployed/live verified | Not claimed anywhere in this tranche. |

## Findings and fixes

### F-01 — CRITICAL — DecisionGate accepted caller-minted advisory/legacy authority
- Path: `core/decision_gate.py`
- Evidence: `issue()` accepted `approved=True` with `COUNCIL`, `REFLEX_ALLOW`, `LEGACY`, or `ADVISORY`; `require_for_action()` accepted any approved non-species source.
- Fix: approved advisory/legacy sources are rejected at issuance; `require_for_action()`/`require_for_publish()` accept only `DIRECTOR_AUTO` and verified `SPECIES_OVERRIDE`. `services/governed_decision_binding.resolve_or_mint_council_decision()` already rejects Council-only authority and is covered.
- Test: `tests/reliability/test_authority_remediation.py`.
- Residual: existing persisted advisory rows are denied on use, but are not deleted.

### F-02 — CRITICAL — Direct `SPECIES_OVERRIDE` issuance bypassed HMAC and scope binding
- Path: `core/decision_gate.py`
- Evidence: arbitrary caller could pass `source=SPECIES_OVERRIDE, approved=True`.
- Fix: `issue()` rejects direct `SPECIES_OVERRIDE`. Only the `species_override:<secret>:<reason>` HMAC token path in `get()` can produce an authenticated override. A persisted `dec_*` row claiming `override_authenticated=true` is not accepted.
- Test: `test_direct_species_override_issuance_is_rejected`, `test_persisted_dec_row_with_species_source_is_not_override_proof`.
- Residual: legacy rows remain in storage but cannot authorize.

### F-03 — HIGH — Production issuance could silently use process memory
- Path: `core/decision_gate.py::_persist()`, `issue()`
- Evidence: `_persist()` returned silently when DB was `None`, then `issue()` cached the decision.
- Fix: persist-before-cache; production/staging raises `RuntimeError("Durable decision store unavailable in production")` and leaves no cached decision. Development memory fallback remains explicit.
- Test: `test_production_issue_fails_closed_without_durable_store`.
- Residual: memory fallback is still available outside production; it must never be treated as production proof.

### F-04 — CRITICAL — Platform-scope issuance trusted constructed RequestContext
- Path: `core/decision_gate.py`
- Evidence: previous patch accepted `principal_type='human'` + `auth_method='supabase_jwt'` + `platform:authorize`; an in-process constructed context could pass.
- Fix: platform issuance now requires human/Supabase-JWT/`super_admin` plus verified gateway metadata (`authority_source` and `platform_role_source` equal `verified_kcpg_hmac`) or an allowlisted server-side `PlatformSystemIssuer`. Exact target workspace binding is required unless an explicit global flag is set. `require_for_publish()` now uses the same platform target scope validator as `require_for_action()` and performs a fresh authoritative lookup by default.
- Test: `tests/reliability/test_authority_remediation.py`, `tests/test_action_kernel_inline_decision_gate.py`, `tests/reliability/test_wp14_multi_organisation_platform.py`.
- Residual: the KCPG binding is the trust anchor; a compromised process can still synthesize metadata. This is process-boundary trust, not independent cryptographic verification at the gate.

### F-05 — HIGH — Parameter tampering after approval
- Path: `core/decision_gate.py`, `services/action_kernel.py`
- Evidence: authorization checked decision/action/workspace but not recipient/content/target parameters.
- Fix: `DecisionGate.issue(parameter_digest=...)` stores a canonical sanitized digest; `require_for_action(parameters=...)` verifies it. Action Kernel passes intent parameters at enqueue/execution and rejects high/critical-risk intents whose decision has neither a parameter digest nor explicit `metadata.parameter_binding="trusted_server_policy"`. Runtime-only refs (`container`, `decision_id`) are excluded.
- Test: `test_parameter_bound_decision_rejects_tampered_payload`, `test_high_risk_action_kernel_rejects_unbound_decision_and_accepts_bound_payload`.
- Residual: medium/low-risk actions and explicitly trusted server-policy actions are not parameter-bound. High-risk callers must now supply a bound digest or be denied.

### F-06 — HIGH — Public outcome route accepted client `verified=true`
- Path: `api/timeline_routes.py::post_outcome()`
- Evidence: `verified=bool(body.verified)` and client `evidence_refs` reached `record_action_outcome`.
- Fix: public route always writes an unverified observation (`verified=False`, no client refs/provenance). A separate server-only `services/outcome_verification.py::verify_and_record_outcome()` loads the Action Outbox row and `external_execution_ledger` receipt, validates workspace, execution id, action, idempotency, requested decision/correlation, ledger evidence intent/decision/correlation lineage, provider object id, and receipt verification. Missing lineage fails closed before `verified=True`.
- Test: `test_public_outcome_route_cannot_self_certify`, `test_server_verifier_rejects_missing_receipt_and_accepts_durable_receipt`, `test_server_verifier_rejects_incomplete_ledger_lineage`. The route test sends `verified=true` plus fake evidence refs and asserts `verified=False`, empty evidence, no provenance, and `not_performed_client_report`.
- Residual: verifier is not wired to any public route; it is a server-side function only. The durable ledger must actually persist the required lineage evidence, otherwise verification fails closed.

### F-07 — HIGH — Verified outcomes could mutate learning without durable evidence
- Path: `core/outcome_feedback.py`
- Evidence: unverified reports could be recorded as outcomes.
- Fix: only `verified=True` with nonempty evidence refs mutates the decision and publishes `outcome.recorded`; unverified reports are observations only. Tests were updated to supply real kernel receipt refs.
- Residual: evidence refs are strings; their authenticity depends on the producer.
- Follow-up: `WorkforceExecutionResult` no longer accepts any mapping with `authoritative=True`. Only a server-issued `TrustedOutcomeVerification` instance from `services/outcome_verification.py` may set `verified_outcome`; engine result and `result_summary` mappings stay unverified and withhold OODA. Adversarial mapping test: `test_workforce_status_alone_is_not_verification`.

### F-08 — HIGH — Tenantless heal signal defaulted to platform restart
- Path: `core/autonomous_loop.py`, `services/workforce/consumers/heal_command_consumer.py`
- Evidence: missing `workspace_id` defaulted to `platform`.
- Fix: missing workspace is withheld as advisory; no dispatch. The broken HTTP/`api.v1.dispatch_governed_command` path is removed. `get_status()` reports `self_heal_available=false`.
- Test: `test_heal_consumer_withholds_missing_workspace_and_never_dispatches`, `test_heal_consumer_real_dispatch_is_unavailable_not_http`.
- Residual: self-heal execution is intentionally unavailable until a real governed contract exists. This is a blocked follow-on.

### F-09 — HIGH — Durable Action Outbox not started by deployed Procfile
- Path: `Procfile`, `workers/runtime.py`, `workers/action_outbox.py`
- Evidence: drainer starts only under `SERVICE_MODE in {'workers','full'}`; deployed path is web + engineering worker.
- Fix: readiness/docs report `not_running`/unverified; no worker activation or Render change.
- Residual: durable outbox is not live. Deployment-neutral service contract/runbook follow-on.

### F-10 — MEDIUM — WP6 durable Engineering Worker heartbeat not projected into readiness
- Path: `services/kdo_engineering_worker_heartbeat.py`, `services/operational_readiness.py`
- Evidence: staging writes a typed Postgres heartbeat; readiness read generic file evidence only.
- Fix: added `heartbeat_evidence_from_row()` and `health_evidence_from_row()` validating tenant/workspace/configured worker id/freshness; a fresh heartbeat with `runtime_status != ready` projects `degraded`, never healthy. `default_worker_specs()` now reads `KDO_ENGINEERING_WORKER_ID`.
- Test: `test_durable_engineering_heartbeat_store_projects_to_readiness`, `test_configured_worker_id_and_durable_health_degradation`, `test_durable_source_requires_full_scope_and_projects_scoped_evidence`, `test_system_readiness_uses_durable_worker_reader`.
- Fix (follow-up): `/api/v1/system/readiness`, `main._build_readiness`, command-center readiness, vNext read model, and unified health now pass `engineering_readiness_kwargs()` from `KDO_ENGINEERING_DATABASE_URL` + tenant/workspace/worker env. The Engineering Worker spec requires durable heartbeat; without a configured reader it reports `durable_heartbeat_reader_not_configured` and is never marked running from a file.
- Residual: deployments must provide the worker DB URL and exact worker scope. No deployment configuration was changed here, and the durable path is not live-verified.

### F-11 — MEDIUM — Timeout/cancellation claims overstated
- Path: `services/operational_resilience.py`, WP8 tests
- Evidence: Python threads cannot be killed; cancellation is a request, not confirmation.
- Fix: tests distinguish requested vs confirmed cancellation and require ledger/reconciliation for uncertain outcomes.
- Residual: non-cooperative handlers may still side-effect after timeout. Lease fencing and reconciliation remain the only honest mitigation.

### F-12 — HIGH — Self-declared provider certification counted as passed
- Path: `services/v67_provider_certification_contract.py`
- Evidence: sandbox self-declaration returned `passed`.
- Fix: self-declaration is `declared_only`; `passed` requires an independent verifier attestation with evidence refs.
- Test: `tests/reliability/test_v67_11_provider_certification_contract.py`.
- Residual: verifier identity is supplied by caller; it is not a separate trust service.

### F-13 — HIGH — V71.9 could admit/execute without durable control-plane persistence
- Path: `services/v71_9_bounded_autonomous_operations.py`
- Fix: admission fails closed when persistence capability/readiness is absent.
- Test: `test_admission_fails_closed_without_durable_control_plane`.
- Residual: execution-boundary re-check and restart hydration need broader integration proof.

### F-14 — CRITICAL — Read-only hydration was reported as durable mutation
- Path: `services/v71_18_workforce_control_plane_persistence.py`, `services/v71_9_bounded_autonomous_operations.py`
- Evidence: hydration only reads rows but `PersistenceReport.durable=True`; V71.9 checked only `durable` and `restart_safe`, so it could admit autonomy after read-only hydration.
- Fix: added `mutations_durable` (default False, hydration returns False). V71.9 admission requires it True. Existing gate tests cover `durable=True, restart_safe=True, mutations_durable=False` blocking.
- Residual: no write-capable persistence adapter exists; autonomy remains blocked.

### F-15 — MEDIUM — Programme/manifest overclaimed done and stale safety flags
- Path: `docs/kdo_programme_manifest.json`, `docs/KDO_WP6_WP15_ENGINEERING_PROGRAMME.md`
- Fix: WP6–WP15 marked `local_implementation_review_pending`, `evidence_level=local_fake_proof`, `production_verified=false`, `deployed=false`; push/PR flags true, merge/deploy false; full SHAs; draft PR facts recorded.
- Residual: WP1–WP5 remain done at their historical baseline.

## Verification commands and results

All commands used deterministic local fakes. No deployment, Render/Supabase config, live DB migration/access, secrets/flags, worker start/stop, production data, provider side effects, merge, or default-branch change.

| Command | Result |
|---|---|
| `bash scripts/run_wp4_regression.sh` | 156 passed |
| `bash scripts/run_wp5_mission_proof.sh` | 199 passed |
| `bash scripts/run_wp6_*.sh` | 83 passed |
| `bash scripts/run_wp7_*.sh` | 69 passed |
| `bash scripts/run_wp8_*.sh` | 47 passed |
| `bash scripts/run_wp9_*.sh` | 53 passed |
| `bash scripts/run_wp10_*.sh` | 96 passed |
| `bash scripts/run_wp11_*.sh` | 30 passed |
| `bash scripts/run_wp12_*.sh` | 39 passed |
| `bash scripts/run_wp13_*.sh` | 51 passed |
| `bash scripts/run_wp14_*.sh` | 54 passed |
| `bash scripts/run_wp15_*.sh` | 36 passed |
| focused remediation suite (`architect-remediation.yml` list, including governance) | 118 passed |
| focused authority suite | 38 passed |
| focused persistence suite | 3 passed |
| Engineering Vertical repository creation | 5 passed |
| broad suite on `staging` baseline | 108 failed, 5259 passed, 46 skipped, 2 collection errors |
| broad suite on remediation branch | 108 failed, 5262 passed, 46 skipped, 2 collection errors (same 108 pre-existing failures as staging) |

Pre-existing collection errors on both branches: `tests/test_legacy_devotional_source.py` (syntax error) and `tests/test_trend_smart_sensor.py` (`plugins.trend_intelligence` missing).

CI verification at code head `334ccc5e765994ccd4e2cfe04d26348700d55eec`: success — https://github.com/Kanyoza2096/AI-Automation-Platform/actions/runs/47896839584.

CI: `.github/workflows/architect-remediation.yml` runs WP4–WP15 acceptance scripts and focused governance/tenant/worker/outbox/Director suites on pull requests, offline with deterministic fakes. The earlier CI failure in `test_canonical_heal_consumer_enqueues_one_governed_command` was corrected: the consumer intentionally has no governed self-heal contract, so the test now asserts zero dispatch/enqueue, advisory unavailable status, and a missing-workspace zero-dispatch case.

## Blocked follow-ons

1. WP7 real Director → Mission Runtime v2 → Engineering Worker → Action Kernel handoff with durable intent/ledger/receipt and idempotency. Current WP7 proof is local composition, not the deployed worker topology.
2. Enforce parameter digests for every high-risk contract; backfill existing decision issuance callers.
3. DB-atomic one-use decision consumption and usage binding.
4. Authenticated human takeover bound to server-side principal; default deny until proved.
5. Live per-tenant budget/capability/approval/expiry enforcement.
6. KDO-Control-plane conversational Mission Control UI. This repository has backend projections only; it must not claim UX.
7. Real governed self-heal Action Kernel contract, or keep self-heal unavailable.
8. Durable Action Outbox deployment-neutral service contract/runbook.

## Merge recommendation

Do not merge. This tranche closes several caller-minted authority and tenant-leak paths and adds adversarial local tests, but it is not production proof. The blocked follow-ons above must be completed and independently reviewed first.
