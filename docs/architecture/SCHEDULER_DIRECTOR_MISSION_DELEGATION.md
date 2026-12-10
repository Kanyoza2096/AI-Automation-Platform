# Scheduler-to-Director Mission Delegation

## Architecture boundary

The Scheduler decides **when** a scheduled content slot is due. It creates a durable, tenant-scoped request and does not own content generation, images, quality checks, or publishing. Director decides what proposal is justified and which registered advisory specialists may contribute. Swarm Runtime remains the bounded execution substrate after a separate, valid mission admission. Governance and the Action Kernel remain the only path to consequential external actions.

This implementation adds durable request intake, workspace-scoped proposal generation, and explicit workspace-policy auto-admission for routine research. Eligible proposals can become canonical workspace missions with planned, non-executable tasks. The processor does **not** spawn runtime agents, dispatch worker waves, or publish content.

## First content-drafting capability increment

The native registry now includes `content_drafting` / `content.draft_text` as a workspace-scoped advisory adapter. It calls the existing structured AI Gateway with a bounded editorial brief and returns a text contribution to the Director mission journal. It does not call the legacy PostWorkflow or Content Engine's multimodal generation method; it does not render images, mutate content history, create scheduled posts, or publish.

The capability is merely registered. A workspace policy must explicitly include this exact engine/capability pair before a task may be planned for it. Registration does not auto-expand existing workspace policy, admit missions, spawn agents, or authorize dispatch. The adapter's output remains an unapproved draft contribution; downstream editorial validation and the existing Guardian/Governance/Action Kernel publishing path remain separate.

## Remaining work before full scheduled content delegation

1. Establish a least-privilege signed Director workload identity and registry-backed grants for policy-authorised swarm assessment, agent registration, and bounded worker-wave dispatch. Do not weaken the human workspace operator API routes.
2. Connect automated dispatch only after identity, exact workspace/task/agent scope, capability grants, budget, dependency readiness, and durable wave admission are verified. Use the existing bounded concurrent worker-wave runner and durable mission journal.
3. Complete Mission Control visibility for proposal → admission decision → workspace plan → mission → task → worker-wave → evidence → review. The backend exposes the workspace-native objective and correct policy auto-admission status; remaining UI and runtime progress integration still need proof.
4. Keep all external publication behind the existing Guardian/Governance/Action Kernel route with its independent authorisation and receipt checks.

## Safety and rollout boundary

The Scheduler delegation flag, mission dispatch, Engineering Worker, and external publication remain separately gated. This increment does not enable any flag, apply migrations, enroll workload keys, change workspace admission policy, dispatch agents, retry jobs, or publish content. Existing human workspace operator routes remain human-only until the signed workload identity and grants are fully implemented and reviewed.
