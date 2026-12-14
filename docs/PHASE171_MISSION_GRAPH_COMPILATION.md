# Phase 171 — Authoritative Mission Graph Compilation

**Status:** Implemented on an isolated feature branch; not merged or deployed.

## Purpose

Phase 171 extends the existing Director strategic planner with a deterministic,
versioned mission-graph contract. It does not create a parallel planner and it
does not turn a proposal into an admitted mission.

## Compilation pipeline

1. The existing strategic planner proposes bounded steps.
2. The existing strategic-plan validator checks capability names and sectors,
   evidence references, required fields, and dependency acyclicity.
3. The mission-graph compiler converts those validated steps into graph nodes,
   prerequisite-to-dependent edges, deterministic topological layers, and
   explicit deliverable-verification evidence requirements.
4. The graph is persisted as part of the advisory strategic-plan payload.
5. The existing fresh plan verifier recompiles the graph against the current
   capability/evidence snapshot and rejects graph tampering or registry drift.

## Contract

Schema: `kdo.director.mission-graph.v1`

The graph carries:
- plan and scope binding;
- source context and capability-registry fingerprints;
- node/capability snapshots, including enabled and handler-bound state;
- dependency edges and topological layers;
- evidence requirements for each deliverable;
- unresolved capability and pending-evidence lists;
- explicit non-authority flags.

A capability snapshot is descriptive, not a live runtime reservation. A node
whose capability is disabled or not handler-bound is retained as a blocked
proposal node, never treated as executable. Evidence requirements remain
pending until a later governed workflow supplies and verifies the evidence.

## Governance invariants

- `authority=none` and `advisory_only=true`.
- `task_creation_permitted=false`.
- `mission_admission_permitted=false`.
- `execution_permitted=false`.
- No capability handler is invoked.
- No task, mission, approval, admission, or worker dispatch is created.
- Existing verification and admission boundaries remain separate.

## Verification

Focused tests cover graph construction, deterministic order, missing/duplicate
capability registration, unavailable capability disposition, invalid evidence
references, dependency cycles, tampering, and capability-registry drift.

## Limitations

The graph is authoritative only as a deterministic representation of the
validated proposal and the supplied registry snapshot. It is not proof that a
capability remains available at execution time, nor does it replace fresh
verification, Action Kernel checks, workspace/tenant policy, approvals, or
mission admission.
