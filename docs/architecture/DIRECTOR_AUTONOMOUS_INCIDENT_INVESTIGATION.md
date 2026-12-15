# Director Autonomous Incident Investigation

## Lifecycle

A critical `engine_alert` in the canonical events inbox is validated by
`EventConsumer`, normalized into a platform incident, and admitted through
the existing durable Director platform-mission RPC. The incident fingerprint
creates stable mission and task identifiers so duplicate event rows and event
redelivery converge on one mission.

Director registers only trusted built-in read-only specialists:
- Meta Engine platform health snapshot for every accepted incident.
- Automation-job failure diagnostics only when the alert identifies a known
  automation-job service, a whitelisted failure category, and bounded job IDs.

Specialists are spawned through `MissionOrchestrationRuntime` and its existing
bounded swarm planner. Their findings and evidence are recorded as agent
contributions. Event claims are released when durable admission or dispatch
fails, allowing the same event to be retried. Notification cooldown never
suppresses mission admission.

## Authority and current coverage

This initial integration performs autonomous intake, specialist investigation,
and evidence collection. It does **not** grant generic repair authority. The
specialists are read-only, and mission tasks remain `approval_required`.
No service restart, shell command, deployment, environment change, database
mutation, job replay, or publishing action is available through this workflow.

A remediation may be performed only by an existing exact-class executor that
is already independently tested and governed. This generic engine-alert path
does not yet select or invoke a general incident remediation executor. If the
investigation finds no supported executor, it records a diagnosis and safest
next-step recommendation rather than pretending a repair occurred.

## Follow-up capability

To achieve fully autonomous recovery, add narrowly scoped, service-specific
executors with explicit authority contracts, idempotency, precondition checks,
bounded retries, rollback/compensation where applicable, and independent
post-action verification. Do not widen specialist workload identity to generic
administrative permissions.
