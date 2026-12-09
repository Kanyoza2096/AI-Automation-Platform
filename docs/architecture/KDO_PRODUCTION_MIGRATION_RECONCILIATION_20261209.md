# KDO Production Migration Reconciliation — 2026-12-09

## Scope and safety

This is a read-only reconciliation and repository preparation record for the active Supabase project `KDO` (`kfgutijhrywnxpsjjacd`). It does not authorize or perform a production migration, data write, Render change, worker activation, or Action Outbox processing.

The active project migration ledger was read through the Supabase migration listing on 2026-12-09. Its newest recorded version is:

- `20261207183904` — `index_workspace_scoped_scripture_reference_lookup`

The project ledger uses timestamp versions. It already contains these unrelated versions/names:

- `20261205185538` — `206_personal_gmail_email_triage`
- `20261205185550` — `207_personal_gmail_safe_auto_cleanup`
- `20261207085214` — `engineering_worker_credential_purpose_208`
- `20261207115657` — `kdo_engineering_artifact_storage_209`
- `20261207131304` — `kdo_engineering_worker_heartbeats_210`

Therefore the WP source filenames beginning with numeric versions 206, 207, 208 and 211 must not be submitted to the production migration ledger as those version numbers. The old numeric filenames have been replaced in the repository with timestamped filenames that sort after the latest recorded production migration.

## Timestamped repository migration plan

Apply only after the complete SQL chain has been rehearsed against a production-schema snapshot, migration ownership and grants have been reviewed, and the operator has explicitly authorized the production change.

| Order | Repository migration | Original WP source |
|---:|---|---|
| 1 | `migrations/20261209150000_business_outcome_measurement_contracts.sql` | New objective/tenant measurement contract |
| 2 | `migrations/20261209150100_retire_legacy_unfenced_action_outbox_claim.sql` | `206_retire_legacy_unfenced_action_outbox_claim.sql` |
| 3 | `migrations/20261209150200_action_outbox_per_intent_lease_tokens.sql` | `207_action_outbox_per_intent_lease_tokens.sql` |
| 4 | `migrations/20261209150300_decision_gate_atomic_action_consumption.sql` | `208_decision_gate_atomic_action_consumption.sql` |
| 5 | `migrations/20261209150400_decision_outcome_evidence_classification.sql` | `211_decision_outcome_evidence_classification.sql` |

The four WP SQL bodies are preserved; only their filenames have been changed to avoid colliding with existing production migration versions. Their PostgreSQL integration tests and CI path filters now reference the timestamped names.

## Read-only production schema snapshot

The following facts were observed before any migration:

- `public.decisions`: 133 rows; missing the WP1 atomic-consumption columns and `consume_decision_for_action` RPC.
- `public.action_outbox`: 591 rows — 588 succeeded, 3 failed, 0 processing; no current lease token/expiry values were populated.
- `public.action_outbox` already has lease owner/token/expiry columns.
- Both two-argument and three-argument `claim_action_outbox` overloads exist; the old two-argument unfenced overload remains.
- `public.decision_outcomes`: 0 rows; missing WP11 typed evidence columns.
- `decision_outcomes` and `action_outbox` already exist.
- No production rows were changed or deleted during the audit.

The three failed Outbox rows are intentionally untouched. They are not to be confused with the separate automation-job table.

## Migration execution boundary

- `scripts/verify_migrations.py` and `scripts/bootstrap_migrations.py` track filenames in their own `schema_migrations` table. They are not the active project's managed Supabase migration ledger and must not be run blindly against production.
- The managed Supabase migration operation is the candidate execution path after review. A production migration call has **not** been made.
- CI PostgreSQL integration tests use disposable PostgreSQL. The new production-shaped snapshot test materially improves fidelity, but remains a reconstructed fixture: it is not a live production rehearsal and cannot prove every project-specific owner, grant, extension, policy or operational dependency.
- Added `tests/reliability/test_wp_production_schema_migration_snapshot_postgres.py`, which reconstructs the observed production table shapes, indexes, constraints, RLS policies, claim-function overloads and representative production row counts (133 decisions; 591 Outbox rows with 588 succeeded / 3 failed; 0 outcomes) in disposable PostgreSQL. It applies the five-migration chain in order, checks that existing row counts/statuses remain unchanged, verifies the old claim overload is removed, checks per-intent lease fencing and DecisionGate grants/consumption, and confirms WP11 legacy defaults and forged-provenance rejection.
- CI at PR head `8ee2242a25b91d84ba377a168ca09e537d8ae7e3`: `architect-remediation`, `Engineering Vertical Focused Tests`, and `Backend GitHub Connector Contract CI` all completed successfully. Focused PostgreSQL/engineering suite: **1,207 passed, 1 skipped, 2 warnings**. The Daytona image build completed successfully without publishing an image.
- After application, verify the managed migration ledger and re-query exact columns, function overloads, grants, RLS policies, and row counts before considering the database accepted.

## Rollout gates

1. All focused WP1/WP2/WP11 PostgreSQL tests pass against the timestamped migration paths.
2. A disposable PostgreSQL snapshot test reproduces the production pre-migration schema and validates the ordered chain.
3. SQL review confirms function ownership, `SECURITY DEFINER` search paths, and explicit `EXECUTE` grants.
4. A separately authorized production migration is applied in dependency order.
5. The post-migration schema and data are verified read-only.
6. Worker/outbox drainer activation remains a separate explicit decision; migrations do not activate either.
