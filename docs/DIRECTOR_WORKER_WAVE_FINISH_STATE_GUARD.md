# Director worker-wave finish-state guard

**Status:** Draft migration; production application is not part of this PR.
**Migration:** `193_director_worker_wave_finish_state_guard.sql`

The initial finish RPC accepted `not_started` as a terminal status even though its update predicate required the agent to be `dispatching`. That allowed a service-role caller to relabel an already-claimed agent as never dispatched, weakening the recovery proof used by migration 192.

This migration narrows finish acknowledgements to `completed`, `failed`, and `outcome_unknown`. The only transition to `not_started` remains the lease-expiry reconciliation RPC, which first proves the agent is still `reserved` under mission/wave/agent locks.

The replacement function uses the consistent lock order mission → wave → agent, validates workspace/mission/wave identity, and still permits a late terminal acknowledgement after lease expiry. It does not retry or invoke adapters.

## Validation required

- Verify the migration against the active KDO schema before application.
- Add database-level tests proving a dispatching agent cannot be finished as `not_started`.
- Verify normal completed/failed/unknown acknowledgements and late acknowledgements after lease expiry.
- Verify reconciliation and finish serialize without releasing an uncertain active wave.
- Keep worker runtime disabled until the complete release gates are satisfied.
