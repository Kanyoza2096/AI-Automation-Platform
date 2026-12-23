# Local KDO development / simulation stack

A reproducible, isolated way to run as much of KDO as this sandbox can support:
local PostgreSQL, a Supabase-compatible REST data plane (PostgREST + a
`/rest/v1` shim), the FastAPI backend, and a non-delivering publish sink for
end-to-end mission simulations.

Everything here is **local-only**. It refuses remote databases, real Supabase
projects, live social credentials, and production environments. It is opt-in:
nothing in the default application path uses it.

## What runs (component matrix)

| Component | How it runs | Status in OpenHands sandbox |
| --- | --- | --- |
| Local PostgreSQL 17 | `postgres:17-alpine` service (`db`) | Booted, healthy |
| Supabase-compatible REST | `postgrest/postgrest:v12.2.3` (`rest`) + nginx `/rest/v1` shim (`rest-shim`) | Booted, round-trip verified |
| Backend API (FastAPI `main:app`) | `app` service / `uvicorn` | Booted, `/health/live` = 200 |
| Scheduler/worker/Director runtime | starts inside `app` (`SERVICE_MODE=full`) | Starts (degraded, see below) |
| Supabase python client data path | app -> `rest-shim` -> PostgREST -> `db` | Verified (`rest-smoke` OK) |
| Director admission -> assessment chain | repo postgres test against `db` | 54 real-PG tests pass |
| Colony claims / coordinator | repo postgres test against `db` | passes |
| Governed publish handoff | repo postgres test against `db` | passes |
| Non-delivering publish sink | `services/local_publish_sink.py` | Verified at real connector boundary |
| Full 305-file migration chain from zero | `local_stack.py bootstrap-db --profile full` | **Unavailable** (see Limitations) |
| `/health/ready` | `app` | **503** (see Limitations) |
| Separate Command Center / KCPG Gateway repos | read-only reference | Not vendored (optional) |

## Quick start

Prerequisites: Docker + Docker Compose. Nothing else is required.

```bash
# 1. Local env template (dummy values only).
cp deploy/local/.env.local.example deploy/local/.env.local

# 2. Data plane: Postgres + PostgREST + /rest/v1 shim.
sudo docker compose -f deploy/local/docker-compose.local.yml up -d db rest rest-shim

# 3. Supabase-compatibility bootstrap + service_role grants.
sudo docker compose -f deploy/local/docker-compose.local.yml run --rm --no-deps app \
    python scripts/local_stack.py bootstrap-db --profile compat

# 4. Prove the data plane round-trips through the Supabase client path.
sudo docker compose -f deploy/local/docker-compose.local.yml run --rm --no-deps app \
    python scripts/local_stack.py rest-smoke

# 5. Backend.
sudo docker compose -f deploy/local/docker-compose.local.yml up -d --no-build app
curl -s http://127.0.0.1:10000/health/live

# 6. Non-publishing mission simulation.
sudo docker run --rm --network host \
  -e ENVIRONMENT=development -e KDO_LOCAL_ONLY=1 -e KDO_LOCAL_PUBLISH_SINK=1 \
  -e DATABASE_URL=postgresql://postgres:kdo_local_pw@127.0.0.1:5432/kdo_local \
  -v "$PWD":/app -w /app kdo-local:dev python scripts/local_mission_simulation.py

# Shut down and remove the throwaway volume.
sudo docker compose -f deploy/local/docker-compose.local.yml down -v
```

Published ports bind to `127.0.0.1` only: `5432` (db), `8000` (rest shim),
`10000` (app).

## Running the durable Director tests against the local DB

These tests create their own schema on a disposable database; they need the DB
to exist but apply their own schema.

```bash
for db in kdo_chain_test wave-tests kdo_handoff_test kdo_skill_test; do
  sudo docker compose -f deploy/local/docker-compose.local.yml exec -T db \
    psql -U postgres -d postgres -c "CREATE DATABASE \"$db\";"
done

sudo docker run --rm --network host -v "$PWD":/app -w /app \
  -e ENVIRONMENT=development \
  -e DIRECTOR_ADAPTIVE_CHAIN_TEST_DSN=postgresql://postgres:kdo_local_pw@127.0.0.1:5432/kdo_chain_test \
  -e DIRECTOR_COLONY_TEST_DSN=postgresql://postgres:kdo_local_pw@127.0.0.1:5432/wave-tests \
  -e DIRECTOR_COLONY_ALLOW_SCHEMA_RESET=1 \
  -e DIRECTOR_PUBLISH_HANDOFF_TEST_DSN=postgresql://postgres:kdo_local_pw@127.0.0.1:5432/kdo_handoff_test \
  -e DIRECTOR_SKILL_TEST_DSN=postgresql://postgres:kdo_local_pw@127.0.0.1:5432/kdo_skill_test \
  kdo-local:dev python -m pytest \
    tests/test_director_adaptive_dispatch_chain.py \
    tests/test_director_colony_claims_postgres.py \
    tests/test_director_publish_handoff_migrations_postgres.py \
    tests/test_director_skill_migration_postgres.py -q
```

## Security model / proof

The guard is `services/local_environment_guard.py`, covered by
`tests/test_local_stack_isolation.py`.

- **Database**: `local_database_target()` accepts only `postgres[ql]://` URIs
  with no query/fragment, a host in `{127.0.0.1, ::1, localhost, db, rest,
  rest-shim}`, and a database name that is `kdo_local`, `wave-tests`, or ends in
  `_local`/`_test`. Remote hosts, private IP ranges, and arbitrary names are
  rejected. `bootstrap-db`, `wait-db`, `rest-smoke` and the simulation all call
  it before connecting.
- **Supabase**: `local_supabase_url()` accepts only loopback/compose hosts and
  never `*.supabase.co` / `*.supabase.in`, and rejects URLs with embedded
  credentials.
- **Publishing**: `require_local_publish_sink()` needs `KDO_LOCAL_ONLY=1` and
  `KDO_LOCAL_PUBLISH_SINK=1`. Real-looking Facebook tokens, and any
  `TWITTER_*`, `LINKEDIN_*`, `GEMINI_KEY`, `CLOUDFLARE_*`, `HF_TOKEN` values,
  are violations. The simulation refuses to run without these.
- **No delivery**: `services/local_publish_sink.py` is a `Plugin` whose
  `publish()` only appends to an in-memory list and returns a synthetic
  `local-sink-<uuid>` id. It constructs no HTTP client. It replaces only the
  provider transport; publish authorization, the Action Kernel, the execution
  ledger and the outbox receipt contract all still run.
- **Auth at the shim**: for this disposable DB the nginx shim strips
  `Authorization`/`apikey`, so PostgREST runs as its `anon` role (`service_role`,
  `BYPASSRLS`, full grants) — the Supabase `service_role` equivalent. Dummy keys
  in the template never have to be valid JWTs.

Regression tests: `tests/test_local_stack_isolation.py`,
`tests/test_local_publish_sink.py`, `tests/test_local_stack_simulation.py`.

## Limitations (honest)

1. **Full migration chain from zero does not apply.** `bootstrap-db --profile
   full` reproducibly stops at `migrations/022_condition_engine_persistence_contract.sql`
   after 25 files: `column "decision" does not exist`. Migration 022 assumes
   `autonomous_decisions(decision jsonb)`, created later/out-of-band, so the
   chain is incremental against a long-lived DB, not contiguous from zero. The
   local stack therefore applies the compatibility bootstrap only, and relies on
   the repo's own targeted postgres tests (which apply exact migration subsets
   to a fresh DB) for schema-backed Director behaviour.
2. **`/health/ready` is 503.** Readiness requires fresh healthy evidence from
   many services, several of which need external gateways (model providers) not
   present locally, and core tables (`automation_jobs`, `events`,
   `platform_state_snapshots`, ...) that only the full chain creates.
   `/health/live` is 200 and the app boots in degraded-tolerant
   `development` mode by design.
3. **PostgREST image is distroless**, so it has no in-container shell and cannot
   run a Docker healthcheck. Reachability is proven through `rest-shim`.
4. **Command Center / KCPG Gateway** repositories are not vendored here. They are
   separate systems; this stack targets the core platform only.
5. **No real model gateway** is configured. Engine adapters in the live app will
   report `dependency_unavailable`; the wave tests use the repository's existing
   deterministic test doubles for engine output only.

## Files

- `deploy/local/docker-compose.local.yml` — the stack (db, rest, rest-shim, app).
- `deploy/local/nginx/rest-v1.shim.conf` — `/rest/v1` -> PostgREST rewrite + auth strip.
- `deploy/local/bootstrap_supabase_compat.sql` — extensions/auth/cron/storage/vault
  shims and `service_role` grants.
- `deploy/local/.env.local.example` — dummy, loopback-only template.
- `scripts/local_stack.py` — `check` / `wait-db` / `bootstrap-db` / `rest-smoke`.
- `scripts/local_mission_simulation.py` — admission -> sink simulation + report.
- `services/local_environment_guard.py` — the isolation guard.
- `services/local_publish_sink.py` — the non-delivering publish sink.
