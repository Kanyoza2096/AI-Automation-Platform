# KDO WP2 Defect Register

Status: open items are non-blocking for WP3. The WP2 branch at `56451b5` is
preserved and was not modified by WP3.

## Closed by WP3

### Blank/whitespace decision ids could reach execution

WP2 identified that `ActionKernel` used truthiness for `decision_id`. A value
such as `"   "` could count as present even though it authorizes nothing.

WP3 closes the execution bypass:

- `services/decision_context.py` normalizes decision ids.
- `ActionKernel._build_intent()` and inline `execute()` normalize the value.
- Inline execution, durable enqueue, worker drain, and memory approval treat a
  blank value as absent.
- `Director.execute_capability()` refuses an `action_kernel` capability without
  a non-blank decision id.
- `MissionExecutionAuthority` refuses a governed mission task without a
  non-blank decision id.

The DB `approve()` path now pre-selects the row, normalizes the stored
decision id, and rejects a blank value before the update. The update is also
bound to the exact normalized decision id. This closes the previous NULL-only
filter inconsistency.

### Durable outbox DecisionGate authorization bypass

WP2's durable path accepted a non-blank `decision_id` plus operator approval
metadata as sufficient authority. It never called
`DecisionGate.require_for_action()`, so a forged, expired, revoked,
wrong-action, or cross-workspace decision could execute a governed action
through the drainer.

WP3 closes the bypass:

- `ActionKernel.process_outbox_row()` revalidates every governed durable row
  through `DecisionGate.require_for_action()` after lease ownership is
  established and immediately before the executor can invoke the handler.
- `ActionKernel.approve()` validates the same decision before promoting a row
  to `pending`. A decision revoked after approval is still rejected at
  execution time.
- The decision must exist, be approved, be active (not revoked/consumed/
  expired), and be bound to the contract's `decision_action` (or the action
  type when no separate DecisionGate action is declared) and workspace. A
  handler parameter `decision_id`, when present, must match exactly.
- A missing/unavailable gate, malformed/blank decision, mismatch, expiry,
  revocation, or gate exception fails closed and persists a non-executable
  `approval_required` hold. Approval metadata is cleared on the hold.
- Hold writes are lease-fenced (`status = 'processing'` and the current
  `lease_token`) so a stale owner cannot overwrite a newer owner's state.
- Valid decisions still execute through the same Execution Ledger
  idempotency and outbox lease fencing. No second authorization path was
  added.

### Unfenced governance/approval hold writes in the durable drain

Closed by the lease-fenced `_hold_intent_for_decision()` path described above.

### DB approval blank-string guard

Closed by the pre-select + normalize + exact-decision-bound update in
`ActionKernel.approve()`.

## Open, non-blocking

### Drainer deployment evidence is incomplete

`workers/runtime.py` starts the Action Outbox drainer only when `mode` is
`workers` or `full`. The root `Procfile` worker is
`python -m services.kdo_engineering_worker_process`, which is the disabled
Engineering Worker, not `workers/runtime.py`. There is no `render.yaml` in the
repository, and the Dockerfile runs Honcho with the root Procfile. Repository
evidence therefore does not prove that the Action Outbox drainer is deployed in
production.

This is an acceptance gap, not a WP3 code defect. Resolving it requires an
authorized deployment/topology decision: add a dedicated drainer process or
explicitly wire the existing worker entrypoint. Do not infer a Render service
that is not represented in the repository.

### Staging/DB acceptance evidence

WP2/WP3 unit and fake-store tests are green. The following remain unverified in
this workspace and are not claimed as passed:

- applying the outbox/mission migrations to a staging database;
- running the drainer against a real Supabase/Postgres instance with two
  concurrent workers;
- production Render worker topology and shutdown behavior;
- end-to-end provider receipt reconciliation after a real drain.

These require an authorized environment and are intentionally outside the
no-migration/no-deploy boundary of this work.

## WP4 regression disposition

WP4 does not close the open items above. It adds a repeatable WP1-WP3
certification command and a cross-phase suite that preserves the security
invariants:

```bash
scripts/run_wp4_regression.sh
```

The new suite covers forged, blank, expired, revoked, wrong-action, and
wrong-workspace decisions through both inline and durable paths, valid execution
and replay, lease-fenced decision holds, and mission-admission plus Action
Kernel layering. See `docs/WP4_REGRESSION_RECONCILIATION.md` for the phase
failure attribution and the full inherited-failure list.

DecisionGate cache freshness, post-side-effect receipt replay, the Gmail raw
provider HTTP boundary finding, and the approval-metadata documentation mismatch
remain deferred to the later coordinated hardening phase.
