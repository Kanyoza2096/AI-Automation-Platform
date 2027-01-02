# Director Stigmergic Coordination

**Status:** contract + pure coordination core implemented
**Module:** `services/director/orchestration/stigmergy.py`
**Tests:** `tests/test_director_stigmergy.py` (32)
**Migration:** none
**Wired into the live wave path:** no

## 1. The direction

The Director should stop being a scheduler. Agents should choose their own work
from what their peers left behind, the way a colony does: the *environment*
recruits, not a dispatcher.

The current colony is centrally allocated. `plan_colony_allocation` walks a
sorted agent list and decides who runs; the blackboard is read before a wave and
written after it. That is a work queue with a shared log. It is not stigmergy.

## 2. The one word that has to be scoped

"Agents should not depend on the Director" is correct about **coordination** and
must not be read as being about **authority**.

| | Self-organizing | Still Director-owned |
| --- | --- | --- |
| Who decides what work exists | the traces on the board | - |
| Who picks their next task | the agent, from the frontier | - |
| Who sets the budget, deadline, agent cap | - | the envelope |
| Who grants a capability | - | the registry |
| Who marks a task verified | - | canonical evidence + independent signed verifier |
| Who may publish | - | the governed handoff |

A stigmergic layer that also owned authority would be a producer attesting its
own work at colony scale, which is the exact thing WP-04 exists to forbid. So the
Director's job changes rather than disappearing: it stops *allocating* and
becomes the *environment* - it defines what is permitted and audits what
happened. Coordination self-organizes inside that envelope.

## 3. The mechanism: a trace grammar

Coordination policy is one table. Each artifact kind recruits exactly one next
kind, and every recruited verb is itself a recordable artifact kind, so the
medium can never ask for work whose result could not be written back:

```
source -> draft -> critique -> revision -> verdict (terminal)
finding -> nothing (a recorded outcome)
```

Evidence pulls a writer. A draft pulls a critic. A critique pulls a revision. A
revision pulls a verdict. A verdict pulls nothing, so the thread goes quiet.

That table is what replaces the allocator. Nothing decides "run the theologian
next"; the presence of a `draft` with no `critique` *is* the reason a critique
exists as work.

Three forces set how hard a trace pulls:

- **decay** - pull halves every `half_life_seconds`, so abandoned threads stop
  competing with live ones;
- **consumption** - once the recruited kind exists later on the same task, the
  source trace stops pulling entirely;
- **reinforcement** - pull is summed per `(task, verb)`, so two unresolved
  critiques pull a revision twice as hard as one.

## 4. Termination is structural, not a round limit

The grammar is acyclic: `verdict` is terminal and no kind recruits a kind that
came before it. A thread therefore cannot loop, and a colony working a thread
reaches `verdict` in four rounds and then reports `idle`. No counter is needed to
stop it, which is a stronger guarantee than a round limit because it cannot be
misconfigured.

`max_chain_length` exists anyway, as defence in depth: if the grammar is ever
extended into a cycle (re-review after a revision is the obvious candidate), the
cap converts an endless critique/revision ping-pong into a `blocked` item with
`stigmergy_chain_depth_exhausted` for an operator. A stalled mission is
recoverable; a colony that burns a budget looping is not.

## 5. The governor

Positive feedback is the failure mode of every stigmergic system, so every
unbounded pull is clamped:

| Guard | Behaviour |
| --- | --- |
| `max_frontier_items` | frontier is capped; overflow reports `stigmergy_frontier_truncated` |
| `max_chain_length` | over-deep thread becomes a blocked item, never worked |
| `threshold` | a trace too stale to matter stops recruiting (`stigmergy_below_threshold`) |
| `budget_remaining_seconds` | below `min_item_seconds` nothing is dispatchable |
| `quarantined_work_keys` | `outcome_unknown` work is removed from the frontier |
| `blocked_task_ids` | an open blocker stops the task recruiting |
| distinct-author rule | a writer cannot be the theologian who reviews the writer |

The quarantine rule is the important one. Stigmergic decay naturally re-offers
work whose owner vanished, which is exactly what must *not* happen to a wave that
ended `outcome_unknown`. Those keys are excluded and reported, never silently
retried, and `automatic_retry_permitted` is always `False`.

## 6. Gaps are reported, never invented

`bound_verbs` is the set of verbs some agent in the colony can perform. A pull
for a verb nothing binds surfaces as a `RecruitmentRequest`
(`stigmergy_verb_unbound`) rather than dispatchable work. A self-organizing
colony can therefore say "this draft wants a theologian and nobody here is one"
without fabricating a specialist - the existing workforce/registry path decides
whether such an engine exists.

## 7. Authority

`execution_authority_granted`, `publish_authority_granted` and
`verification_granted` are always `False`, and the module has no store, no
network, no model and no clock of its own. A frontier item is a statement that
work appears to exist, not a task transition. Collaboration improves quality; it
never becomes verification authority.

## 8. What is now wired, and what is not

Wired (2027-01-01):

- `run_coordinated_wave(..., allocation_mode="planned" | "stigmergic")`.
- `stigmergic_preference(...)` derives the frontier from the board and returns the
  agents whose work it recruits, strongest pull first.
- `plan_colony_allocation(..., preferred_agent_ids=...)` uses that order.

**The allocator was not retired.** Auditing it first showed it does four things:
legality (status, task, capability, registry, dependency, duplicate, claim),
selection (first N eligible in `agent_id` order), classification (skipped vs
deferred with reason codes) and blocker reporting. Only the second is a *choice*.
So only the ordering changed; every legality check is untouched, and a preference
can rank an agent but never admit one.

Still missing before the frontier can replace the allocator outright:

1. **In-wave dialogue.** The frontier is read *between* waves. An agent still
   cannot consult a peer during its turn. `runtime.ask_engine` /
   `answer_engine_question` / `engine.challenge.raised` exist and are unwired.
2. **Claim per selected item.** The self-selection loop needs to claim what it
   picked and treat a lost claim as "someone else got there first".
3. **Recording why.** Self-selection is not deterministic across a real run, so
   the chosen item's stimulus components must be persisted for the trace to be
   reconstructible. `to_operator_view()` carries them.
4. **Bootstrap.** A fresh mission has no traces, so the frontier is empty and the
   wave falls back to `planned` with `stigmergy_no_recruited_work`. The
   stigmergic answer is to publish a `source` trace per admitted task at wave
   start, so `source -> draft` can recruit the writer. That is a board write and
   needs its own review; until then stigmergic mode is additive, not primary.

## 9. Two semantics that differ from the allocator

Both are deliberate, and both would be easy to "fix" wrongly:

- **Own-task blocker vs upstream blocker.** `plan_colony_allocation` defers an
  agent when an *upstream dependency* is blocked. The frontier stops recruiting
  work on a task that has an open blocker *on itself*. The frontier is stricter.
  Because the frontier only orders, the allocator still wins on legality, so the
  two do not conflict today - but do not assume they agree.
- **Duplicate work keys.** Two agents on the same `task:capability` are the same
  work item, so only one is ever selected regardless of preference.

## 10. What to measure before building dialogue

An earlier version of this document claimed wave-granular consequence delivers
"about 80%" of the value of in-wave dialogue. That number was invented. It is an
empirical question and it should be measured, not asserted - otherwise it becomes
a reason to defer the expensive half indefinitely.

Measure, per mission, from the `allocation` block and the board:

| Question | Why it decides the next step |
| --- | --- |
| How often does `applied_mode` reach `stigmergic`? | If never, the grammar is not describing real work |
| How many `RecruitmentRequest`s for `critique`/`verdict`? | Each one is a mission that wanted a reviewer and had none |
| Do threads reach `verdict`, or stall at `draft`? | Stalling at `draft` means review is the bottleneck |
| How many waves per mission after the first? | Extra waves are the latency cost of wave-granular review |
| Do `blocked` items with `chain_depth_exhausted` appear? | A non-zero count means the loop is not converging |

The expected finding, which is testable and currently untested: **there is no
capability that binds `critique` or `verdict`**, so every draft recruits a
reviewer that does not exist. If that holds on real missions, dialogue is not the
next step - hiring a reviewer capability is, because the grammar is already
asking for one and being told no.

