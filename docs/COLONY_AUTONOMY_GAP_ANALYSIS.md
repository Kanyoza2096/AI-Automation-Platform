# Colony Autonomy Gap Analysis

Date: 2027-01-02. Branch `feat/self-organizing-colony` (from `staging` @ the
pre-invocation-worker-skips commit). Audit only: no runtime behaviour changed.

Method: read the live paths (`api.py` route, `colony.run_coordinated_wave`,
`stigmergy.py`, the migration 234 board, the Action Kernel, the publish outbox),
then answer each acceptance test against what the code does, not what files exist.

## 1. What actually coordinates today

`services/director/orchestration/colony.py::run_coordinated_wave` is the live
entry for `POST /missions/{id}/orchestration/worker-wave`. Its own docstring
states the constraint:

> ``run_spawned_wave`` remains the only executor. This function adds durable
> claims, peer context, and result publication around it. **It never dispatches
> an agent the Director did not already spawn.**

That sentence is the whole finding. The colony adds durability around a
Director-made decision; it does not make the decision.

Concretely, the wave takes `agent_ids: Sequence[str]`, `objectives`, and
`inputs_by_agent` as **arguments**. The caller supplies who works and on what.
Nothing in `services/director/` lists unclaimed work for an agent to find:
a search for `available|unclaimed|pending_claim|list_open_tasks|next_task_for`
over `services/director/` returns no task-discovery function.

## 2. Does `allocation_mode="planned"` keep Director allocation mandatory?

**Yes — self-organization is opt-in, not default.** Three anchors:

| Location | What it says |
| --- | --- |
| `services/director/api.py:290` | `allocation_mode: Literal["planned","stigmergic"] = "planned"` |
| `services/director/orchestration/colony.py:982` | reads and normalizes the mode |
| `services/director/orchestration/colony.py:988` | stigmergic branch runs only when the caller asks for it |

So the normal route is Director-controlled allocation, and a caller must
explicitly request the other one.

## 3. Does stigmergy drive discovery, claiming, handoffs, review or recovery?

**No. It reorders a list it is given.** `stigmergic_preference` returns
`preferred_agent_ids`, and those ids are used only as a sort key:

```python
for agent in sorted(agents, key=_consideration_order(preferred_agent_ids)):
```

`_consideration_order` documents its own limit: *"A preference only moves an
agent earlier in the queue. It cannot admit one."* An agent that is not already
in `agent_ids` cannot be preferred into existence, and no work item is created,
claimed, handed off, escalated or reopened by the frontier. It is a scheduling
hint with an operator view attached.

`revision` appears in the codebase only as a blackboard **artifact kind**
(`blackboard.py:2`, `blackboard_coordination.py:62`) — a label for content that
a writer chose to publish. Nothing turns a rejection into a task.

## 4. Verdict against the five acceptance tests

| # | Test | Verdict | Evidence |
| --- | --- | --- | --- |
| 1 | Director independence | **FAILS** | The live route calls `_require_worker_wave_dispatch_context` (`api.py:498`) which requires a Director-built `mission_context` and fails closed with 503/409 without it. Mission admission and `task.assigned` are Director-side. |
| 2 | Autonomous discovery | **FAILS** | No unclaimed-work read exists; the agent list is a function argument. A review task cannot be created by agent A and claimed by agent B, because there is no task creation path and no claim-any path. |
| 3 | Consequential disagreement | **FAILS** | `engine.challenge.raised` is recorded and projected (`mission_control_projection.py`, `collaboration_summary.py`) but affects no state: no blocking, no revision task, no revalidation gate. |
| 4 | Independent governance | **PARTIAL** | The boundary exists and is on the publish path: `services/action_kernel.py::ActionKernel.execute`, `_require_durable_decision`, `_consume_durable_decision`; `services/action_outbox_worker.py:148` builds the default kernel with `allow_in_memory=False` and `core/publish_outbox.py` reads its `ActionResult.output`. I did **not** exercise a denial, so I am not calling this proven. |
| 5 | Optional Director | **FAILS** | There is no path where a clear mission proceeds with the Director excluded; check 1 blocks it. Model-driven decomposition exists (`workforce/inference.py`) but is opt-in per workspace allowlist, and it feeds the Director, not the colony. |

Summary: one boundary is real (the Action Kernel), four autonomy claims are not.
The system is a durable, well-guarded Director wave runner, and the stigmergy
module is a preference policy layered on top of it.

## 5. Hidden Director dependencies to remove

1. `_require_worker_wave_dispatch_context` — mandatory, fails closed (route).
2. Agent selection + task assignment — Director-side, arrives as arguments.
3. Mission admission — Director owns the mission record and status transitions.
4. `_main_loop` + `_event_drain_loop` — Director drives state transitions
   (`core.py`), so "the colony reacts to change" is really "the Director polls
   and writes".
5. Recovery — operator routes, not colony self-healing.

## 6. Consolidation candidates (verify before deleting; nothing removed today)

- Two allocation engines: `planned` vs `stigmergic` in the same function. Collapse
  into one board-driven path rather than keeping a strategy switch.
- Duplicate task/event state: Director mission state, colony claims, blackboard
  artifacts, and `automation_jobs` all describe "who is doing what".
- `services/director/deliberation/`, `council`, `organism`, `meta_engine` — prior
  audits found these read-only or decorative; confirm zero runtime consumers
  before touching.
- Duplicate redaction (already consolidated into `core/redaction.py` on this
  branch) and duplicate structured logging (emitter exists, call sites not moved).

## 7. Minimal change set to make self-organization real (not a new layer)

Order matters: each step is independently testable and none adds a coordinator.

1. **Board with unclaimed work.** A read that returns claimable tasks for a
   workspace+m mission, filtered by capability, excluding active leases. Reuse
   migration 234 (`director_colony_claims`, `status CHECK IN ('active',
   'released','expired')`) rather than creating a fourth table.
2. **Claim-any.** `claim_next(agent_id, capabilities)` built on the existing
   atomic claim RPC. Success is one agent winning a row; the loser sees nothing.
   This alone makes acceptance test 2 possible.
3. **Agent entrypoint that does not need the Director.** One route or worker
   loop: *read board → claim → execute → publish artifact → repeat*, with the
   existing executor. No `mission_context` required for a clear mission.
4. **Rejection has consequence.** A `reject` artifact transitions the work item
   to `revision_required` and inserts a claimable revision task referencing the
   rejected artifact; publish becomes unavailable while an open rejection exists.
   This makes test 3 possible and keeps publishing behind the kernel.
5. **Director demotion.** `strategic_planning` becomes one capability among the
   registered ones; the ambiguous-objective path asks for it through the same
   board (a planning task), instead of a hard gate. Remove the mandatory
   `mission_context` requirement for missions whose objective is decomposable.
6. **Flip the default.** Only after 1-5 exist: `allocation_mode` default becomes
   the board-driven path, with `planned` retained as an explicit override.

Authorization is unchanged throughout: the colony decides *what* work happens;
`ActionKernel` still decides whether any external action is permitted.

## 8. Risks

- Flipping the default before 1-5 would relabel the same Director behaviour as
  self-organization. That is the failure mode this document exists to prevent.
- Removing `_require_worker_wave_dispatch_context` without a board means a wave
  can run with no mission context at all — dispatch blockers silently lost.
- Board-driven claims raise concurrency and duplicate-execution risk; the atomic
  claim RPC is the only safe place to enforce it.
- Publishing must keep going through the outbox + kernel; nothing here may add a
  colony-side publish path.
