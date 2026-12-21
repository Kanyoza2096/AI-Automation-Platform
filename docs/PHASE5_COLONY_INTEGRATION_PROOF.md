# Phase 5 colony integration proof

## Why this note exists

Phase 5's end-to-end/resilience harness calls
`services.director.orchestration.worker_loop.run_spawned_wave` directly. That
proves the executor, but it never exercises the bounded colony wrapper
`colony.run_coordinated_wave`, durable claims, peer-context injection,
blackboard publication or replay repair. Phase 5 CI can therefore be green while
the integration proof skips the layer that owns those behaviours.

This change adds a test-only proof whose entry point calls the real wrapper.

## What Phase 5 already covers

| Area | Existing proof |
| --- | --- |
| Pure allocation, dependency deferral, duplicate work, concurrency cap | `tests/test_director_colony.py` |
| Claims, replay, cancellation, degraded publication | `tests/test_director_colony.py` |
| Durable blackboard contract, versioning, scope, replay repair | `tests/test_blackboard.py`, `tests/test_blackboard_coordination.py`, `tests/test_director_colony_blackboard_integration.py` |
| Postgres claim/migration concurrency (opt-in, live database) | `tests/test_director_colony_claims_postgres.py` |
| Live route guard before colony claims | `tests/test_director_colony_dispatch_integration.py` |

Those suites are broad. This note does not replace them.

## What this proof adds

`tests/system/colony_integration_harness.py` provides a deterministic harness
whose `ColonyHarness.run_colony` calls the real
`colony.run_coordinated_wave`. Only the durable colony port/worker-wave receipt
store and the provider adapter are in-memory doubles; no database, provider,
network or production resource is touched.

`tests/test_phase5_colony_integration_proof.py` drives that harness end to end
and covers:

- the admitted/spawned agent set is the only set dispatched, and an unknown
  agent id is rejected before any claim or adapter call;
- workspace + mission isolation for board reads, claims, artifacts and signals;
- bounded `max_parallel_agents`, lease values, owner-scoped release and live
  claim fencing, including reclamation of an expired lease;
- peer discoveries/blockers are injected as bounded, explicitly untrusted
  evidence and never become the agent objective or an action;
- first-wave findings/blockers are published with truthful
  `persistence_degraded`/`errors`, and an uncertain wave is reported as
  `needs_reconciliation`, not success;
- a replay repairs a missing publication from the persisted receipt without
  re-running an adapter or reacquiring a claim;
- reusing an idempotency key with a changed agent set is rejected;
- a board read failure fails closed before dispatch, a failure after claims
  releases them, and a publication failure after a completed wave is surfaced
  as degraded rather than fabricated as persisted success.

## Request-fingerprint contract

The durable receipt binds each wave agent to its request through two
fingerprints, both persisted by the real admission RPC and projected by the real
`MissionRuntimeStore.get_worker_wave`:

1. `objective_sha256` — canonical hash of the normalized objective.
2. `input_sha256` — canonical hash of the stable durable inputs (caller inputs
   plus the deterministic colony work key), never the derived peer-context
   block.

The colony replay path compares both before repairing publications or
dispatching anything. A same-key retry with a changed objective or changed
inputs is rejected as `colony_wave_replay_request_mismatch`; an identical retry
replays the persisted receipt without re-running an adapter or reacquiring a
claim.

`tests/test_director_colony_receipt_fingerprint_regression.py` pins this
contract against the real wrapper and the real store projection: changed
objective, changed inputs, stale/uncertain receipt, idempotent retry, tenant
scoping, and digest determinism.

The harness mirrors the real projection (it always exposes both fingerprints),
so the replay tests exercise the production branch rather than an opt-in
test-double flag.

## Run

```bash
python -m pytest -q tests/test_phase5_colony_integration_proof.py
python -m pytest -q \
  tests/test_director_colony.py \
  tests/test_director_colony_blackboard_integration.py \
  tests/test_blackboard_coordination.py \
  tests/test_blackboard.py
```
