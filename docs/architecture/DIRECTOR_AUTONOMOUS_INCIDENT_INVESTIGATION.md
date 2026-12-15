# Director Autonomous Incident Investigation

## Lifecycle

A critical `engine_alert` in the canonical events inbox is validated by
`EventConsumer`, normalized into a platform incident, and admitted through a dedicated durable platform-incident admission RPC and
ledger. Incident investigations use the `platform_incident_investigation`
mission type and the decomposition lifecycle; they do not reuse the
automation-job recovery admission record or recovery phase. The incident fingerprint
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

This integration performs autonomous intake, specialist investigation, and
evidence collection. For the narrowly classified provider-availability job
incident, after the read-only job diagnostician completes, Director may invoke
the existing guarded provider-recovery executor. That executor requires a live
successful gateway probe and a transactional database recheck before queueing
any eligible retry. It does **not** grant generic repair authority. Specialists
remain read-only, and mission tasks remain `approval_required`.
No generic service restart, shell command, deployment, environment change,
arbitrary database mutation, publication replay, or publishing action is
available through this workflow. The sole automatic state-changing exception
is the pre-existing provider-availability retry RPC, which requires a fresh
successful gateway probe and rechecks job eligibility transactionally.

All other incident classes currently have no general remediation executor in
this path. If investigation finds no supported exact-class executor, Director
records diagnosis and the safest next-step recommendation rather than
pretending a repair occurred.

## Follow-up capability

To achieve fully autonomous recovery, add narrowly scoped, service-specific
executors with explicit authority contracts, idempotency, precondition checks,
bounded retries, rollback/compensation where applicable, and independent
post-action verification. Do not widen specialist workload identity to generic
administrative permissions.


## Durable mission classification

Incident intake persists an explicit `mission_type=platform_incident_investigation`
and an incident record in the mission snapshot. The dedicated admission ledger
makes event replay idempotent without conflating incident investigations with
the separate automation-job failure-sweep recovery workflow. Investigation
tasks remain platform-scoped and `approval_required`; the initial mission phase
is `decomposition`, not `recovery`.
