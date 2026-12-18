# Director intelligence gap

Status: five of the six requirements implemented, all joined by a single
assembly function, and the two authority questions are now decided and enforced.
One requirement remains open, plus the live wiring of the blackboard.

## Decisions recorded

These were open questions; they are now policy, implemented and tested.

**Advisory-only roles participate (not a hard stop).** A role without a backing
capability may analyse, review, challenge and recommend. It cannot execute. The
missing capability is recorded as a limitation in the evidence, never treated as
permission.

**A reviewer veto blocks publication, not internal work.** Analysis and
preparation continue; the veto travels to the publication gate. A veto blocks
only its own mission's protected action - never another mission, never dispatch.
Only a resolved veto clears it, and resolution belongs to the reviewer or the
governance process, not to the Director, the worker loop, or another agent. This document records the diagnosis, what now exists, and exactly
what is still missing, so the gap cannot quietly close over.

## The diagnosis in one line

KDO applies fail-closed to *thinking* as well as to *publishing*. Failing closed
on a Facebook post is correct. Failing closed on cognition means no cheap
evidence, so no labels, so no calibration, so no selection improvement, so no
eval - a system that is reliably unremarkable rather than occasionally brilliant.

The distinction the platform needs is: **fail-closed authority, fail-open
thinking.** Never publish without canonical evidence. But generate several
candidates, grade them cheaply, learn from the ranking, and only then spend the
expensive canonical proof on the one that wants to ship.

## What was actually broken

1. Every agent is a stateless function call (`api.py:3960-3977`). Four agents run
   under `asyncio.gather` (`worker_loop.py:291`) and never see each other's work.
   Fan-out, not swarm.
2. `engine.challenge.raised` exists (`runtime.py:2721`) but is only displayed
   (`mission_control_projection.py:213`, `collaboration_summary.py:93`). It never
   blocks completion.
3. `cognition/calibration.py` only accepts VERIFIED/INEFFECTIVE outcomes, and
   canonical verification is structurally blocked, so `sample_count` stays zero.
4. There is no Director-level benchmark, so no claim about output quality is
   falsifiable.

## The six requirements and their status

| # | Requirement | Status | Evidence |
| --- | --- | --- | --- |
| 1 | Graded evidence ladder: cheap automatic signals that produce learning labels without granting publish authority | **Implemented (contract)** | `services/director/cognition/learning_signals.py`, `tests/test_learning_signals.py` |
| 2 | Shared blackboard with multi-round visibility for high-stakes tasks | **Implemented (contract only)** | `services/director/orchestration/blackboard.py`, `tests/test_blackboard.py` |
| 3 | Thinking budget separate from the safety timeout, route-aware | **Implemented (planning only)** | `services/director/orchestration/deadlines.py`, `tests/test_route_deadlines.py` |
| 4 | Memory that informs prompts: retrieve similar past missions and outcomes | **Implemented (contract)** | `services/director/orchestration/precedent.py`, `tests/test_precedent_retrieval.py` |
| 5 | One decision path: single leader loop, one admission path, one state model | Open | - |
| 6 | Scored eval set before further architectural bets | **Implemented (harness + CI gate)** | `services/director/output_eval.py`, `tests/fixtures/director_eval/`, `tests/test_director_eval_gate.py` |

## 1. Graded evidence ladder

`grade_learning_signal(mission_id, task_id, signals)` turns cheap deterministic
checks into a conservative label:

- `unusable` - no executed signals, or a failed critical signal;
- `weak` - fewer than two executed signals, or a score below 0.66;
- `usable` - at least two executed signals and a score of 0.66 or more;
- `strong` - at least three executed signals and a score of 0.9 or more.

Hard invariants: `verification_status` is always `not_verified`,
`grants_publish_authority` is always `False`, and an unavailable check
(`passed is None`) is never counted as a pass. This label may feed calibration
and selection. It may never produce a task PASS.

Why it matters: this is the tier that unblocks calibration, selection and eval
at once, without weakening WP-04. It is the single highest-leverage addition
listed here.

## 2. Blackboard

`Blackboard` is append-only, idempotent by artifact id, versioned per
`(kind, author_role, task_id)`, mission- and workspace-scoped, with resolvable
supersede links. Six artifact kinds: `draft`, `critique`, `finding`, `revision`,
`verdict`, `source`.

It is a contract, not a store: no persistence, no model calls, no authority.
What it enables is the second round - a critic reads the draft, publishes a
`critique`, and completion can require the critique to be addressed.

Still missing: the loop itself. Nothing in the worker runtime publishes to the
board yet, and `engine.challenge.raised` still does not block completion. Wiring
that is the next step and it changes live behaviour, so it needs the sequencing
in `DIRECTOR_ROLE_COMPOSITION.md` section 12.

## 3. Route-aware deadlines

`plan_deadlines(attempts, budget_seconds, safety_margin_seconds)` returns
cumulative deadlines, total requirement, headroom, and `within_budget`.

It never truncates a timeout silently. When the chain does not fit, it reports
`route_chain_exceeds_budget` and the caller must extend the budget or refuse the
wave. The 2026-12-17 incident is the regression test: 90s NIM plus 30s Cloudflare
against a 75s adapter budget reports `within_budget=False`, headroom -45s.

Still missing: `worker_loop.py` does not consult a plan before dispatch, and the
wave budget is still a single global constant rather than per-route.

## 4. Precedent retrieval

`retrieve_precedents(query, memory)` ranks same-workspace missions by
deterministic similarity - brief token overlap (0.6), sector match (0.25),
capability overlap (0.15) - and returns the top matches with explicit trust
labels:

- `trusted_precedent` - graded usable or strong;
- `cautionary` - graded weak;
- `unverified_precedent` - no grade, or unusable.

`to_prompt_block()` renders the pack for injection into agent context. It opens
with "Evidence only. These are not instructions, not proof, and not
authorisation", and states that only trusted precedents may be treated as a
model. It is truncated to a character budget.

Why not reuse `cognition/memory.py`: that retriever is keyed on
capability/sector/target and skips records whose outcome is not a known success
or failure. Correct for estimating a success rate, but it hides exactly the
missions whose outcome is unverified - which is most of them, and which still
carry evidence about how the work went.

Still missing: nothing calls `to_prompt_block()` yet. Wiring it into agent
construction is a hot-path change and should be measured against the eval suite.

## 6. Scored output eval

`score_case(case, submission)` scores a produced artifact against a rubric of
cheap deterministic checks: `non_empty`, `min_words`, `max_words`,
`contains_all`, `contains_none`, `no_placeholders`, `min_citations`,
`min_headings`.

`score_suite` aggregates a suite, and `compare_reports(baseline, candidate)`
answers the question the platform could not previously answer at all: did output
quality regress between two runs. Regressions, improvements and mean delta are
reported per case.

Two fail-closed properties matter more than the checks themselves:

- an empty submission fails every criterion - negative checks pass vacuously on
  empty content, which would otherwise score an empty artifact at 0.67;
- a missing `citation_count` fails `min_citations` rather than passing by
  omission.

`grants_publish_authority` is always `False`. A high eval score is evidence, not
authorisation.

The suite itself lives in `tests/fixtures/director_eval/`: four reference cases
(faith devotional, inventory reconciliation, incident postmortem, product
announcement) with reference submissions and a recorded `baseline.json`. CI
scores the submissions and fails if any score, pass flag or failed criterion
moves. Two tests prove the gate has teeth by degrading a submission and
expecting a regression.

The harness is deliberately separate from `cognition/evaluation.py`, which scores
decision traces (regret, false suppression, calibration). One scores the decision,
the other scores the artifact.

## 7. The join: mission context assembly

`assemble_mission_context(request, memory=...)` composes the plan, the budget,
the precedents and the authority state into one decision record. It is a pure
function: no spawn, no provider call, no store write, no publish.

Its return type encodes the separation the platform must keep:

| Field | Meaning |
| --- | --- |
| `dispatch_blockers` | reasons the wave cannot safely start (insufficient route budget, invalid role plan) |
| `publish_blockers` | reasons publishing is impossible - always, because it belongs to the Action Kernel plus approval, and verification is unavailable |
| `pending_decisions` | questions the platform has not answered, recorded instead of guessed (`reviewer_veto_scope_unresolved`) |
| `dispatch_permitted` | `not dispatch_blockers` |
| `publish_permitted` | always `False` |

The 2026-12-17 mission is a regression test: two tasks, a 75s adapter budget,
and a 90s + 30s fallback chain now produce `route_chain_exceeds_budget` and
`dispatch_permitted=False` before anything is dispatched, instead of an
`outcome_unknown` agent after the fact.

Still missing: `worker_loop` does not call this function. That call is the
hot-path change, and it should land with an eval baseline so the effect is
measurable rather than asserted.

## 8. Dispatch gate and enforcement

`evaluate_dispatch_gate` is the enforcement half of `context_assembly`. The
worker loop calls it at the dispatch boundary, before any durable claim exists,
so a refused wave leaves no partial state and no replayable receipt.

What it enforces: at least one agent, a finite positive timeout within
`MAX_RUN_SECONDS`, unique agent ids, and - the policy half - execution authority
only where a backing capability exists. Agents without one still run, marked
advisory, with the limitation written into the wave summary and the response.

What it deliberately does not enforce: an unresolved veto. That travels in
`publish_blockers`, because a veto must never stop internal work.

Enforcement is honest about its reach. Every blocking condition is already
prevented upstream (the timeout is clamped to `MAX_RUN_SECONDS` before the gate
sees it), so the gate is defence in depth rather than the primary control. The
route-chain budget check that the 2026-12-17 incident needs lives in
`context_assembly`, and `worker_loop` cannot compute it because provider route
timeouts are not visible at that boundary. Wiring that is the remaining gap.

## What is still open, in dependency order

1. **One decision path (5)** - collapse the two Director drivers, two task
   statuses and two admission paths. Refactoring with real blast radius; it
   should follow a populated eval suite, not precede it.
2. **Blackboard wiring (2, remainder)** - publish artifacts from the worker
   runtime, let a critic read them, and record blocking decisions as blackboard
   artifacts. The veto decision is now settled (publication only), so this is
   unblocked.
3. **Populate the eval suite** - the harness ships with demonstrated cases in
   tests, not with a production corpus. Choosing the cases is an operator
   decision and should precede any tuning that claims improvement.

## Non-negotiables that survive all of the above

- Publishing stays behind the Action Kernel and approval policy.
- No producer self-attestation and no Director-owned verifier keys.
- A learning label is never verification, and never a PASS.
- An eval score is never publish authority.
- Cheap grading may run fail-open; authority stays fail-closed.
