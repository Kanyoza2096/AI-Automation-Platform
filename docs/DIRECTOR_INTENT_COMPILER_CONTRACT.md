# Director Intent Compiler Contract — Phase 170

**Status:** Backend implementation on an isolated feature branch; not merged or deployed.

## Purpose

Accept the versioned intent draft produced by the KDO natural-language console and preserve its operator-facing context through the existing Director strategic planner. This extends the current compiler path; it does not introduce a second planner.

## Request contract

`POST /director/strategic-plans` may include an optional `intent_context` object:

```json
{
  "schemaVersion": "kdo.director.intent.v1",
  "objective": "The exact objective description submitted to Director",
  "title": "A concise intent title",
  "scope": "repository: owner/name",
  "acceptanceCriteria": ["A measurable outcome"],
  "constraints": ["A bounded constraint"],
  "riskFlags": ["security-sensitive"],
  "interpretation": {
    "method": "deterministic-ui-classification",
    "modelValidated": false,
    "capabilityValidated": false,
    "missionGraphCompiled": false
  }
}
```

The intent envelope must agree with the top-level description, success criteria, and constraints. Scope must be explicit. Risk flags are restricted to the five known UI classifications: `production-impact`, `deployment`, `data-destructive`, `security-sensitive`, and `customer-impact`.

## Trust and authority semantics

- Intent metadata is untrusted operator/UI context, not a verified fact or authorization.
- The backend rejects any claim that the model, capability set, or mission graph has already been validated/compiled.
- Risk flags are retained as advisory context; they do not replace server-side policy, capability validation, human review, or Action Kernel controls.
- The existing structured planner still generates the proposal; the existing deterministic validator still checks capability IDs, sector alignment, dependencies, evidence references, and DAG acyclicity.
- The resulting strategic plan remains `proposed`, advisory-only, with `authority: none`, no task creation, and no execution.
- Fresh plan verification and governed mission staging remain separate transitions.

## Compatibility

`intent_context` is optional. Existing callers that submit only title, description, success criteria, and constraints retain the previous behavior. The gateway command registry must allowlist the new field before a client can pass it through.

## Verification still required

Focused backend tests, gateway contract tests, full relevant CI workflows, and review of the frontend handoff wiring must pass before merge. No Render deployment or runtime behavior is claimed by this source change.
