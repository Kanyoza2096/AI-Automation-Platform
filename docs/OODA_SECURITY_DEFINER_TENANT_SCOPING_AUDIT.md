# OODA `SECURITY DEFINER` RPC tenant-scoping audit (migration 240)

Read-only audit of `migrations/240_director_ooda_durable_learning.sql`, plus the
hardening in `migrations/241_director_ooda_rpc_workspace_scoping.sql`.

## Why this matters

The three OODA tables are `REVOKE`d from `PUBLIC, anon, authenticated,
service_role`. All access goes through `SECURITY DEFINER` functions that run as
the table owner. `service_role` holds `EXECUTE` on those functions but no table
grant, so the RPC signature and body are the **only** tenant boundary at the
database layer.

## Exposed RPCs (granted to `service_role`)

| RPC | Tenant scope before 241 | Verdict |
| --- | --- | --- |
| `record_director_ooda_learning_signal(JSONB, TEXT)` | workspace from payload, checked against `director_missions(scope_type='workspace', workspace_id=...)` and `task_ids @> [task_id]` | scoped |
| `list_director_ooda_learning_signals(TEXT, INTEGER)` | `WHERE workspace_id = p_workspace_id` | scoped |
| `record_director_ooda_policy_proposal(JSONB, TEXT)` | workspace from payload, signal must exist with `signal_id AND workspace_id` | scoped |
| `transition_director_ooda_policy_proposal(TEXT, ...)` | `WHERE proposal_id AND workspace_id = p_workspace_id` | scoped |
| `get_director_ooda_learning_signal(TEXT)` | **none** — `WHERE signal_id` only | **cross-tenant read by id** |
| `get_director_ooda_policy_proposal(TEXT)` | **none** — `WHERE proposal_id` only | **cross-tenant read by id** |

The two id-only getters were a latent cross-tenant read: a `service_role`
caller holding `EXECUTE` could read any workspace's payload by supplying its
id. They were **not reachable from any HTTP route** at audit time — `api.py`
only calls `learner.signals_for(workspace_id)` (workspace-scoped); `propose` /
`proposal` / `review` / `activate` / `rollback` had no route. That made the
exposure latent rather than active, but it violated defence-in-depth and would
become a live cross-tenant leak the moment a route exposed those methods.

## Hardening (migration 241)

- `DROP FUNCTION IF EXISTS` the 1-arg `get_director_ooda_learning_signal(TEXT)`
  and `get_director_ooda_policy_proposal(TEXT)` so the insecure overload cannot
  be called as a parallel back door.
- Recreate both as `(p_workspace_id TEXT, <id> TEXT)` with
  `WHERE <id> = ... AND workspace_id = p_workspace_id`.
- `REVOKE ALL ... FROM PUBLIC, anon, authenticated` and `GRANT EXECUTE ... TO
  service_role` on the new signatures only.
- No rows are read, written or deleted; function definitions only.

`services/director/ooda_store.py` now requires a workspace on `get_signal` /
`get_proposal` and fails closed on an empty workspace
(`ooda_learning_workspace_required`). `services/director/ooda_learning.py`
requires a trusted `workspace_id` on `propose` / `review` / `activate` /
`rollback` / `proposal` and rejects a loaded object whose `workspace_id`
differs (the in-memory signal/proposal caches span workspaces, so the mismatch
check is enforced there too).

## Tests

- `tests/test_director_ooda_store_cross_workspace.py` — real PostgreSQL, real
  `service_role`: proves each getter returns `NULL` for a foreign workspace,
  `list` never leaks another workspace, proposal record/transition refuse a
  foreign signal/proposal, cross-mission record is refused, and the 1-arg
  overloads no longer exist (`SQLSTATE 42883`).
- `tests/architecture/test_wp11_ooda_store_migration.py` — structural guard that
  241 drops the id-only overloads, filters both getters by workspace, and grants
  only the scoped variants.
- `tests/test_director_ooda_store.py` — unit: RPC parameters carry
  `p_workspace_id`, empty workspace fails closed.
- `tests/architecture/test_wp11_ooda_learning.py` — unit: cross-workspace
  `propose`/`proposal`/`review` are denied in both the in-memory and durable
  (restart-hydrated) paths.

## Residual notes

- `capability` is not signature-bound in `VerificationRecord`; the proposal
  payload carries it. Unchanged by this audit.
- `service_role` remains a shared role. The workspace argument is a trusted
  application input; the DB filter is defence-in-depth, not caller
  authentication.
