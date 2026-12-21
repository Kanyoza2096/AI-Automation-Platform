# Durable verified-outcome performance signals

Status: implemented on `feat/director-verified-performance-projection`, stacked on
`feat/director-bounded-adaptive-allocation` (PR #860). No migration is applied, no
production config/permissions change, no deploy, no merge, no job execution.

This increment supplies the missing dependency that #860 named: a durable,
engine-level, independently verified performance source for the bounded adaptive
allocator, without weakening the WP-04 trust boundary or the #868 isolation
finding.

## 1. What #868 established (and what this respects)

The verification ledger (`kdo_verification_records`) is isolated to the dedicated
`kdo_verification_writer` database role, provisioned one LOGIN per workspace and
bound in `kdo_verification_workspace_bindings`. Director and `service_role` hold
no privilege on it, and the verifier login cannot inherit `service_role` or any
other role.

Consequences honoured here:

- **No Director/service_role grant on the ledger.** The projection is written
  only under the verifier login. Director never reads the ledger directly.
- **No attribution from agent bindings.** Engine/capability are resolved only
  from canonical `task_results`, never from the `agents` binding map.

## 2. Can attribution be resolved inside the verifier boundary?

| Field | Canonical source | In the signed record? | Resolvable at PASS time? |
| --- | --- | --- | --- |
| `engine_id` | `state_snapshot.task_results[task_id].engine_id` | yes, as `producer_id` | yes (must equal `producer_id`) |
| `capability` | `state_snapshot.task_results[task_id].capability` | **no** | yes, read by the verifier under its bound login |
| multi-agent set | `task_results[task_id].agent_contributions[*]` | no | yes, used to *refuse* ambiguity |

So attribution is resolvable **for an unambiguous single-agent, single-capability
task**. It is deliberately **not** resolvable for:

- a task whose result carries more than one distinct engine (multi-agent), or
- a task with more than one distinct capability across result + contributions, or
- a result whose `engine_id` disagrees with the signed `producer_id`, or
- a result/assignment disagreement, or
- a missing engine or capability.

Those cases resolve to a refusal and are **never projected**. This is the precise
answer to the conditional in the task: the trusted verifier can resolve
attribution only for unambiguous tasks; ambiguous multi-agent tasks fail closed
rather than inventing attribution.

Because `capability` is not part of the signed `VerificationRecord`, the verifier
captures it into a **signed, append-only projection row** at PASS/FAIL time. The
row is bound to the signed record by a foreign key and by `record_hash`, and is
itself signed by the same Ed25519 verifier key. A consumer authenticates the row
with the operator-configured **public** key; it never needs the ledger.

## 3. Data model (`migrations/20261221120000_kdo_verified_outcomes.sql`, not applied)

`public.kdo_verified_outcomes`:

- `verification_id` PK, `REFERENCES kdo_verification_records(verification_id)`.
- `workspace_id, mission_id, task_id, engine_id, capability, producer_id,
  verifier_id, result, record_hash, verified_at, outcome_hash, outcome_json`.
- CHECKs: `engine_id = producer_id`; `verifier_id <> producer_id`;
  `result IN ('PASS','FAIL')`; hex hashes; capability format; `outcome_json`
  scope identity equals the typed columns; signed row carries an `ed25519:` sig.
- Forced workspace RLS: `workspace_id = current_setting('app.workspace_id', true)`
  AND the login's immutable binding matches the row workspace.
- `BEFORE UPDATE OR DELETE` trigger rejects mutation (append-only).
- `REVOKE ALL` from `PUBLIC, anon, authenticated, service_role`; `GRANT SELECT,
  INSERT` to `kdo_verification_writer` only. A guard raises if `service_role` ever
  gains SELECT.

Only deterministic `PASS`/`FAIL` verdicts are projected. `UNCERTAIN` and
`INSUFFICIENT_EVIDENCE` are not performance verdicts and produce no row.

## 4. Verifier-side writer (`services/verification/verified_outcomes.py`)

- `resolve_canonical_attribution(...)` — pure, fail-closed resolution from
  `task_results` (cross-checks `task_assignments`, ignores `agents`).
- `VerifiedOutcome` — frozen, validated projection row; `engine_id == producer_id`,
  `verifier_id != producer_id`, deterministic result, signature pair.
- `project_verified_outcome(...)` — returns `None` for every non-projectable case;
  never raises for UNCERTAIN/unresolved/ambiguous inputs.
- `sign_verified_outcome` / `verify_verified_outcome_signature` — Ed25519 over a
  canonical payload (signature fields excluded).
- `PostgresVerifiedOutcomeStore` — append-only, idempotent
  (`ON CONFLICT (verification_id) DO NOTHING` + `outcome_hash` comparison), with a
  bounded per-workspace row cap (`VerifiedOutcomeCapacityExceeded`).
- `PostgresVerifiedOutcomeReader` — read-only, workspace-bound, integrity-checks
  each row (`outcome_hash`).
- `PostgresAttributionResolver` — reads the committed mission snapshot under the
  verifier login; every failure is a refusal.

The verifier engine (`services/verification/engine.py`) accepts optional
`verified_outcome_writer` + `attribution_resolver`. When both are configured it
projects after the signed record is persisted. A projection failure is swallowed:
an already-persisted signed verification is never turned into an error. The
verifier runtime only constructs these adapters when
`KDO_VERIFICATION_VERIFIED_OUTCOMES_ENABLED` is truthy (default off).

## 5. Director-side provider (`services/director/orchestration/verified_outcome_signals.py`)

`VerifiedOutcomeSignalProvider` implements `PerformanceSignalProvider`:

- **Default off.** Enabled only with an explicit flag *and* a reader *and*
  trusted verifier public keys. Otherwise `signals_for` returns `()` and adaptive
  allocation falls back to exploration.
- Consumes an injected `VerifiedOutcomeReader` (never the ledger). It validates
  each row independently: trusted signature, `PASS`/`FAIL`, `engine_id ==
  producer_id`, `verifier_id != producer_id`, matching workspace/engine/
  capability, freshness (retention), dedupe by `verification_id`, bounded to
  `max_outcomes_per_key`.
- Aggregates to one `PerformanceSignal` per `(engine, capability)`:
  `score = pass_rate`, `sample_count = n`, `produced_by` is the projection (never
  the engine), `trust = verified`, `mission_id = None` (cross-mission within a
  workspace).
- Reader error / malformed row / missing trust config → `()` (safe exploration).
- No authority: `execution_authority_granted` and `grants_publish_authority` are
  always `False`; `to_operator_view()` states `authority: advisory_only`.

Environment: `KDO_DIRECTOR_VERIFIED_PERFORMANCE_ENABLED` (default off) and
`KDO_DIRECTOR_TRUSTED_VERIFIER_KEYS` (JSON `verifier_id -> public key`).

## 6. Transport gap (honest, unresolved)

Director must not read the isolated ledger, so the provider is **not** wired to a
Postgres reader in the Director process. Production transport is intentionally
left to the operator: the verifier may expose the signed projection over its
existing internal API (authenticated by the Director workload identity), and the
provider consumes that through an injected `VerifiedOutcomeReader`. Because every
row is signature-verified with a public key, the transport's database role is
irrelevant to integrity. Until that bridge exists and is proven, adaptive
allocation stays default-off.

## 7. Invariants preserved

- Verification is never producer self-attestation; only signed independent PASS
  records drive completion.
- The projection conveys no execution/admission/publish authority.
- `outcome_unknown` semantics and governed handoff are untouched.
- No new grant to Director/service_role; the ledger stays isolated.
- Attribution is canonical, never inferred from agent bindings or an
  assignment-only view.

## 8. Test evidence

- `tests/test_verification_verified_outcomes.py` — attribution (single-agent,
  ignored agent bindings, producer/assignment mismatch, missing engine/capability,
  ambiguous multi-agent/capability), signing/tamper, store idempotency/conflict/
  capacity/workspace binding, reader integrity, resolver fail-closed.
- `tests/test_director_verified_outcome_signals.py` — default-off, authority,
  verified aggregation, and the fail-closed matrix (unverified, self-verified,
  cross-workspace, missing attribution, mutable, duplicate, stale, reader error),
  plus integration with `allocate_swarm` proving bounded re-ranking and safe
  exploration.
- `tests/test_verification_verified_outcome_wiring.py` — engine projects on PASS,
  skips UNCERTAIN/ambiguous, swallows writer/resolver failures, default off.
- `tests/test_director_verified_outcomes_migration.py` — migration contract (FK,
  RLS, append-only, canonical constraints, no Director/service_role grant, DDL
  only, not applied).
- `tests/test_verification_verified_outcomes_postgres.py` — real `postgres:16`
  path: applies the native ledger and projection migrations for real, then
  proves FK binding to a persisted signed record, forced workspace RLS
  (cross-workspace insert → SQLSTATE 42501), append-only UPDATE/DELETE rejection,
  idempotent replay + changed-content conflict, real-DB producer-mismatch
  refusal, workspace-bound reader, `service_role`/`anon`/`authenticated` denial,
  and the absence of a second outcome table.

## 9. Unresolved risks

- **Capability is not signature-bound in `VerificationRecord`.** The projection
  row is signed by the verifier and bound to the record by `record_hash`, but a
  future schema should carry capability in the signed record itself to remove the
  re-read dependency entirely.
- **Production transport** (verifier internal API bridge to Director) is not
  implemented. Adaptive allocation remains default-off.
- **Row cap is application-enforced**, not a database constraint; a direct SQL
  insert by the verifier role could exceed it. The read-time `max_outcomes_per_key`
  and retention bound the provider's influence regardless.
- **Multi-agent tasks contribute no performance evidence** by design until a
  per-contribution verified-outcome model exists.
- **Pre-existing #860 test fragility (fixed in `4f88860d`).**
  `tests/test_director_adaptive_allocation_runtime.py` used a fixed
  `2026-12-20T10:00` observation against the default 24h signal TTL, so it rotted
  into a false failure once wall-clock passed that window. The test now derives
  its observation from wall-clock and both allocation modules are gated in the
  Director swarm focused workflow. No allocation behaviour changed.
