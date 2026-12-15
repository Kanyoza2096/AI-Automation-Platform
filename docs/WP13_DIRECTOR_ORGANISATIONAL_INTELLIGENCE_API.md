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

## Canonical evidence source and fail-closed limits

The first connected producer-specific source is signed Facebook connector
health evidence. The Director hydrator reads durable `connector.health.observed`
events and their `connector_health_observations` / `integration_evidence`
receipts through the existing service-role client. It verifies the Ed25519
producer envelope, exact workspace/brand/connection bindings, receipt hashes,
and the append-only evidence hash chain. It then binds only evidence references
already attached to the exact canonical mission task. An independent signed
PASS verification record must also be present (or supplied to the task
verification transition) and is revalidated by the configured verifier keys.

The connection is runtime-detected, not assumed from a source-code constant.
If the Supabase service-role client, public provenance keys, receipt schema,
signed event, or exact task binding is unavailable, verification remains
blocked. Other evidence producers are not trusted by association and need
their own producer-specific adapters. The WP13 memory/goal write endpoints also
require one independent verifier signature to cover every referenced source
evidence hash and the exact content hash of the memory text or canonical
measured-outcome payload; signing only an unrelated evidence reference is
insufficient.

The API routes do not trust request evidence, create evidence records from
caller claims, or weaken verification to make the endpoints appear live.

The existing durable mission-event journal remains the persistence boundary.
No schema migration, production database change, secret/configuration change,
deployment, or execution-authority grant is part of this implementation.
