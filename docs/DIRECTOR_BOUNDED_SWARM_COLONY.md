# Director Bounded Adaptive Swarm Colony

**Status:** implementation contract, Phase 2
**Branch:** `feat/director-bounded-swarm-colony`
**Authority:** advisory worker coordination only. The Director remains the mission
admission and authority owner. This layer cannot create objectives, grant a
capability, exceed a budget, approve or verify a task, publish content, or bypass
the Action Kernel.

## 1. What the audit found

The existing worker-wave path was already durable in three respects:

- `director_worker_waves` / `director_worker_wave_agents` (migrations 191-194)
  provide atomic wave admission, one active wave per mission, per-agent claims
  and replay receipts;
- `run_spawned_wave` re-reads persisted agents, enforces the dispatch gate before
  any durable claim, and classifies uncertain adapter outcomes as
  `outcome_unknown` without retrying;
- `ensure_task_dependencies_ready` feeds completed advisory dependency summaries
  into later agents.

What was missing, and is added here:

1. the blackboard was an in-memory contract (`orchestration/blackboard.py`) with
   no durable persistence and no publishers;
2. there was no shared discovery/blocker channel between waves;
3. there was no duplicate-work guard across waves or across instances beyond the
   single-active-wave rule;
4. allocation did not consult dependencies, capability support or peer state
   before dispatch;
5. planning/context components were not connected to the live dispatch path.

## 2. Durable data model

Migration `migrations/234_director_bounded_swarm_colony.sql` is additive only.
It creates three tables, enables RLS, revokes all direct access, grants only
`SELECT` to `service_role`, and exposes writes through six `SECURITY DEFINER`
RPCs with a fixed `search_path`.

| Table | Purpose | Key invariant |
| --- | --- | --- |
| `director_colony_blackboard` | typed artifacts (`draft`, `critique`, `finding`, `revision`, `verdict`, `source`) | append-only; `(mission, kind, author_role, task, version)` unique; version N requires N-1 |
| `director_colony_signals` | `discovery`, `blocker`, `resolution` signals | append-only; a blocker can be resolved at most once by a partial unique index |
| `director_colony_claims` | atomic expiring work claims | one `active` claim per `(mission, work_key)` |

All three are mission- and workspace-scoped. Every RPC locks the owning
`director_missions` row with the same lock order used by wave admission
(mission -> colony/wave rows) and verifies
`scope_type = 'workspace' AND workspace_id = p_workspace_id`. A task id is only
accepted when it is present in the mission's `task_ids`.

### Claims and recovery

- `claim_director_colony_work` first moves expired `active` claims for that work
  key to `expired`, then inserts a new claim. Expiry is a status change only.
- `release_director_colony_work` only releases a claim owned by the caller.
- `expire_director_colony_claims` returns a count and
  `automatic_retry_permitted: false`.
- `assess_expired_colony_claims` (Python) is read-only and classifies every row
  as `claim_expired_work_unresolved`.

A crashed owner therefore cannot hold work forever, and an expired claim never
causes an automatic retry.

## 3. Live dispatch path

`POST /missions/{id}/orchestration/worker-wave` now calls
`orchestration.colony.run_coordinated_wave`. The wrapper does not replace the
executor: it delegates to the existing `run_spawned_wave`, which remains the only
code that invokes `runtime.execute_agent`.

Flow:

1. load the workspace-scoped mission snapshot;
2. read the mission blackboard, signals and active claims;
3. resolve engine capabilities from the adapter registry when it is available;
4. allocate agents (`plan_colony_allocation`):
   - only persisted `spawned` agents;
   - task capability must match the agent capability;
   - when a registry is available, the engine must exist and support the
     capability (fail closed otherwise);
   - an open blocker on an upstream task defers the agent;
   - a failed/cancelled/blocked upstream task defers the agent;
   - a completed `finding` for the same `task:capability` skips the agent as
     duplicate work;
   - a live claim held by another owner skips the agent;
   - at most four agents are selected;
5. acquire one atomic expiring claim per selected `task:capability`;
   - if any claim is lost, release what was acquired and return
     `colony_work_in_progress` without dispatching a reduced wave (a reduced wave
     would produce a different admission fingerprint);
6. inject a bounded `COLONY_CONTEXT` block (peer blockers and findings from other
   tasks) into `source_material`, framed as evidence, not instruction;
7. run `run_spawned_wave`;
8. publish a `finding` artifact and a `discovery` signal for each completed
   result, and a `blocker` signal for each failed/uncertain result or explicit
   `BLOCKER:` summary;
9. release every claim in `finally`, including on `CancelledError`.

Replay: if the wave idempotency key already exists, the persisted wave receipt is
returned directly and no adapter is called. Reusing the key with a different
agent set is rejected (`colony_wave_replay_request_mismatch`).

## 4. Authority boundary

- Artifacts and signals are advisory coordination data. They never set
  `task_status`, approval, verification or publication state.
- The colony never calls the Action Kernel, a publisher, the DecisionGate or the
  canonical task writer.
- `run_spawned_wave` and `runtime.execute_agent` still enforce workspace
  authorization, execution authority, budgets, adapter capability and the
  WP-04 boundary.
- Operator blocker resolution is a coordination action. It requires a verified
  human workspace operator and grants no authority.

## 5. Read and resolution endpoints

Both are gated by `KDO_DIRECTOR_COLONY_OBSERVABILITY_ENABLED` (default off):

- `GET /missions/{id}/orchestration/colony` - artifacts, signals, active claims
  and expired-claim recovery assessment. Read-only.
- `POST /missions/{id}/orchestration/colony/signals/{signal_id}/resolve` -
  records one operator resolution for one open blocker. The resolution signal id
  is deterministic, so a retry replays instead of duplicating.

## 6. Migration, rollback and compatibility

- The migration is additive: no existing table, function, grant or policy is
  altered.
- Rollback statements are recorded at the top of the migration. Dropping the
  colony objects deletes colony history but leaves waves, missions and the
  journal intact.
- The Python dispatch path fails closed when the RPCs are absent
  (`colony_store_contract_unavailable`). Apply the migration before deploying
  the application revision that uses it.
- No migration is applied to production by this branch.

## 7. Tests

Local commands and results are recorded in the pull request. Coverage includes:

- pure allocation: dependency blockers, failed dependencies, capability and
  engine matching, duplicate work, live vs expired claims, concurrency cap;
- context rendering: own-task exclusion, resolved blockers, bounded size;
- store validation: scope, lease bounds, digest format, resolution target;
- coordinated wave: claims, context injection, artifact/signal publication,
  duplicate-work skip, claim collision, replay and replay mismatch, cancellation
  release, publication degradation, missing store contract, workspace/mission
  scoping;
- real PostgreSQL (opt-in): simultaneous claims, release/reclaim, expiry
  replacement, cross-mission isolation, wrong-workspace rejection, artifact
  version/idempotency, single blocker resolution, expiry without retry.

## 8. Known limits and next dependencies

- Duplicate-work prevention is per `task:capability`. A revision of the same
  task by the same capability is not automatically scheduled; a future revision
  path must use `kind=revision` and a new claim key.
- Dependency deferral follows the `depends_on` edges supplied for the requested
  tasks (direct dependencies). Transitive failure surfaces on the next wave,
  because the mission snapshot does not carry the full dependency graph.
- When the adapter registry is unavailable, capability support is not checked
  here; the adapter still validates the request before execution. When the
  registry is available, an unknown engine or unsupported capability fails
  closed.
- Findings store a bounded summary and a content reference, not a full document.
  Durable artifact bodies belong in object storage, referenced by `content_ref`.
- The colony does not yet auto-resolve blockers. An operator resolves them.
- `worker_loop.py` and `dispatch_gate.py` were deliberately left untouched to
  avoid conflicting with PR #856 (route-aware wave deadlines). This branch is
  compatible with #856: the colony passes `timeout_seconds` unchanged and the
  gate still runs before any durable claim.
- `api.py` changes are in regions untouched by #853, #855 and #857.

## 9. Phase 4 context guard integration (PR #859)

The live worker-wave route now has one dispatch order:

1. read each canonical persisted task;
2. derive objectives and bounded inputs from that task only;
3. ask Phase 4 for a mission context decision;
4. acquire durable colony claims only if the context permits dispatch;
5. run the bounded wave and publish artifacts/signals;
6. release claims in `finally`.

`_require_worker_wave_dispatch_context` in `services/director/api.py` enforces
step 3. It calls `runtime.mission_context(...)` from PR #859 and fails closed:

- missing builder -> `503 worker_wave_context_unavailable:phase4_not_deployed`;
- builder raises -> `503 worker_wave_context_unavailable:assembly_failed`;
- builder returns `None` -> `503 worker_wave_context_unavailable:no_derivable_route`;
- `dispatch_permitted` false -> `409 worker_wave_context_blocked:<reason codes>`.

A `None` context is not treated as "no guard". The wave cannot dispatch without
a route decision, because the 2026-12-17 incident was exactly an undecidable
route (75s adapter budget against a 90s+30s fallback chain).

Dependency and merge order:

- #859 adds `MissionOrchestrationRuntime.mission_context`, `MissionContext` and
  `GET /missions/{id}/orchestration/context`. This branch does not re-implement
  them.
- Both PRs edit the same block in `run_mission_worker_wave`, immediately after
  `derived_inputs[agent_id]` is populated and before the wave is dispatched.
  The merge conflict is one hunk. Resolve it by keeping the guard call above
  and `run_coordinated_wave` below; drop #859's inline `wave_context` block.
- Merge #859 first, or rebase this branch onto #859. If this branch is merged
  alone, the route returns `worker_wave_context_unavailable:phase4_not_deployed`
  rather than silently dispatching without the context blockers.

The colony remains coordination-only. The context decision can block dispatch
and publishing, but it cannot approve tasks, create objectives, grant
permissions, exceed budgets or bypass the Action Kernel.
