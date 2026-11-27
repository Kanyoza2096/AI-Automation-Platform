# Director Swarm Mission Control — Observability & Recovery

Issue: #414

## Design boundary
This surface is strictly observational. It MUST NOT dispatch agents, retry work, mutate mission state, approve tasks, complete or verify missions, publish, or call Action Kernel/KCPG. All recovery classifications are advisory and explain evidence; operator actions are a separate future governed workflow.

## Data sources
- Durable worker-wave records (migration 191)
- Agent assignment records
- Existing wave/agent claim and finish state transitions
- Read-only stale-wave assessment from reconciliation migration 192
- Mission workspace scope and identity

Do not expose provider secrets, credentials, unfiltered input/output payloads, or raw exception dumps.

## API proposal
Authenticated workspace-scoped GET endpoints (final path to align with existing API conventions):
- Mission wave list: wave identifiers, lifecycle status, created/updated times, totals, resource ceiling summary.
- Wave detail: wave status, limits, agents, timestamps, evidence references, safe failure reason.
- Recovery assessment: existing read-only classifications and explanation. Never invoke reconciliation mutations from a GET.

Authorization must verify both mission and workspace membership. Unknown mission/workspace combinations should not reveal whether records exist.

## UI sections
1. **Timeline:** admitted/reserved/dispatching/terminal and reconciliation outcomes; chronological events.
2. **Agent work:** selected agent, task summary, engine/capability, state, token estimate, timestamps, sanitized evidence.
3. **Recovery assessment:** lease expiry, reserved vs uncertain dispatch, assessment classification and why automatic retry is unsafe. Outcome-unknown remains held.
4. **Resource budget:** configured ceilings vs reserved/completed agents and estimated tokens; label estimates, never imply provider billing telemetry.
5. **Review boundary:** persistent notice that findings are advisory and no execution authority is granted.

## Safety and consistency
- Read-only routes and queries only.
- No client-side mutation controls.
- Respect workspace scope at each query.
- Preserve uncertainty: dispatching/running/outcome_unknown cannot be reclassified as not-dispatched without authoritative evidence.
- Empty, loading, error, permission-denied and stale-data states.
- Feature-flagged UI/API where appropriate; flag defaults off until reviewed.

## Test plan
- Workspace authorization and cross-workspace isolation.
- List/detail read-only query contracts.
- Lifecycle state rendering, including uncertain and reconciled statuses.
- Stale reservation classifications and no retry/dispatch side effects.
- Resource-limit presentation and zero/empty state.
- Sanitization of agent payloads and exceptions.
