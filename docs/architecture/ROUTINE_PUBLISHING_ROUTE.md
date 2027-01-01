# Routine social publishing route

## Default route

Routine scheduled and manual social posts use the existing BrandScheduler workflow.
The selector is `KDO_CONTENT_PUBLISHING_ROUTE` and defaults to `brand_scheduler`.
The optional mission route is `director`.

```text
Scheduler slot / Manual request
        -> BrandScheduler
        -> PostPublishWorkflow / ArticlePublishWorkflow
        -> PublishStep
        -> execute_governed_publish
        -> Action Kernel / DecisionGate
        -> canonical publish pipeline and provider
        -> durable receipt / reconciliation
```

The routine route does not require a Director planning session, Swarm worker wave,
or Colony runtime. It reuses the existing brand-scoped workflow, JobService,
distributed publish lock, and canonical Action Kernel execution boundary.

## Manual posts

The authenticated manual API endpoints resolve the active brand within the
requester's workspace and call the container-owned BrandSchedulerManager.
BrandScheduler creates a durable `MANUAL_PUBLISH` job using JobService and its
idempotency key. The brand scheduler's existing queue loop claims and executes
that job through the same PostPublishWorkflow used by scheduled content.
API acceptance means the durable job was queued; it is not evidence that a
platform post was published.

## Scheduled posts

Normal brand schedule slots flow through BrandScheduler._trigger_workflow.
Rows in `scheduled_posts` are claimed with workspace/brand checks and passed
to that same workflow. Queued and dead-letter retries retain the original job,
slot identity, duplicate protection, and reconciliation rules.

## Governance and recovery

The routine route does not call Facebook or another provider directly.
`PublishStep` invokes `execute_governed_publish`, which requires a valid
DecisionGate decision and delegates the side effect to Action Kernel and the
canonical publishing pipeline. A confirmed provider post ID is required before
a job is marked published. An uncertain provider result remains protected from
blind retry until reconciled.

The following remain retired or fenced:

- `services.publish_worker` as a second publisher entry point.
- The old `PostScheduler` direct PluginRegistry publishing methods.
- Any route that calls a social provider outside the governed Action Kernel path.

## Route controls

| Setting | Default | Effect |
|---|---|---|
| `KDO_CONTENT_PUBLISHING_ROUTE` | `brand_scheduler` | `brand_scheduler` selects the routine workflow; `director` selects mission intake; invalid values hold. |
| `KDO_CONTENT_PUBLISHING_ENABLED` | unset | Preferred shared kill switch. `false` holds both routes; invalid values fail closed. When unset, the old Director routing flag remains a backward-compatible global hold if set to `false`. Explicitly set this new variable to `true` to override that legacy hold for the selected routine route. |
| `KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED` | existing deployment value | Controls Director mode. Until `KDO_CONTENT_PUBLISHING_ENABLED` is explicitly set, a legacy `false` also preserves the former global safe hold. |

Director mode continues to use durable mission intake, policy-based admission,
registered advisory capabilities, bounded Swarm execution, and a separately
authorized publish handoff. It can be re-enabled without changing the routine
BrandScheduler path.

## Deployment boundary

Changing the source default does not change a running Render service by itself.
A merge/deploy is still required before the new route takes effect. Live
publishing tests require an explicitly resumed backend and remain separate
from code-level validation.
