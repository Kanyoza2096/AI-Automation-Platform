# WP13 Director organisational intelligence API

The Director exposes workspace-authenticated, mission-scoped APIs for advisory
organisational memory and measured goal outcomes. Records are appended to the
existing immutable Director mission event journal through
`MissionEventOrganisationalIntelligenceStore`; no parallel database or
execution engine is introduced.

## Endpoints

- `POST /missions/{mission_id}/organisational-memory`
- `GET /missions/{mission_id}/organisational-memory`
- `GET /missions/{mission_id}/organisational-memory/{record_id}`
- `POST /missions/{mission_id}/organisational-goals`
- `GET /missions/{mission_id}/organisational-goals`

Writes require a trusted authenticated human workspace operator. Workspace and
tenant identity are derived from the verified request context; callers cannot
select another workspace or tenant. Mission and task ownership are checked
against the canonical Director mission store. Reads are workspace and mission
scoped. All responses explicitly state that these records are advisory and
grant no execution authority.

## Evidence requirements

A request-supplied `verified` flag is not accepted. The API creates the
verified state server-side only after the configured evidence registry validates
all references against an independently issued PASS verification for the exact
workspace, mission and task.

Additionally, the evidence hash must bind the exact memory text or exact
measured goal payload. A valid signature over unrelated evidence is not enough
to certify caller-supplied memory or metric values.

## Deliberate fail-closed state

The current Director runtime still has no connected trusted canonical
workspace/mission/task evidence source. The source-connection constant remains
false. Consequently, all WP13 read/write API operations return a service
unavailable response with the verification configuration until the canonical
evidence source is connected. The API routes do not trust request evidence,
create evidence records, change the source-connection flag, or weaken
verification to make the endpoints appear live.

The existing durable mission-event journal remains the persistence boundary.
No schema migration, production database change, secret/configuration change,
deployment, or execution-authority grant is part of this implementation.
