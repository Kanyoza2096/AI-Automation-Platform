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
| Boot preflight (fail-closed) | `scripts/local_entrypoint.py` runs before uvicorn | Enforced; refuses non-local env |
| Network egress | compose network `kdo_local` is `internal: true` | Blocked (verified by `egress-check`) |
| Director admission -> assessment chain | repo postgres test against `db` | 54 real-PG tests pass |
| Colony claims / coordinator | repo postgres test against `db` | passes |
| Governed publish handoff | repo postgres test against `db` | passes |
| Non-delivering publish sink | `services/local_publish_sink.py` | Verified at real connector boundary |
| Director local profile (core tables) | `local_stack.py bootstrap-db --profile director` | Applied; 13/13 tables |
| Full 300+ file migration chain from zero | `local_stack.py bootstrap-db --profile full` | **Unavailable** (see Limitations) |
| `/health/ready` | `app` | **503** (expected; see Readiness) |
| Separate Command Center / KCPG Gateway repos | read-only reference | Not vendored (optional) |

## Quick start

Prerequisites: Docker + Docker Compose. Nothing else is required.

```bash
# 1. Local env template (dummy values only).
cp deploy/local/.env.local.example deploy/local/.env.local

# 2. Data plane: Postgres + PostgREST + /rest/v1 shim.
sudo docker compose -f deploy/local/docker-compose.local.yml up -d db rest rest-shim

# 3. Supabase-compatibility bootstrap + the core Director/outbox/colony subset.
sudo docker compose -f deploy/local/docker-compose.local.yml run --rm --no-deps app \
    python scripts/local_stack.py bootstrap-db --profile director

# 4. Prove the data plane round-trips through the Supabase client path.
sudo docker compose -f deploy/local/docker-compose.local.yml run --rm --no-deps app \
    python scripts/local_stack.py rest-smoke

# 5. Backend (starts through the fail-closed preflight).
sudo docker compose -f deploy/local/docker-compose.local.yml up -d --no-build app
curl -s http://127.0.0.1:10000/health/live

# 5a. Prove no outbound egress and report the precise local profile.
sudo docker compose -f deploy/local/docker-compose.local.yml exec app \
    python scripts/local_stack.py egress-check
sudo docker compose -f deploy/local/docker-compose.local.yml exec app \
    python scripts/local_stack.py readiness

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

## Boot preflight and network isolation

- **Fail-closed entrypoint.** `deploy/local/docker-compose.local.yml` starts the
  app through `scripts/local_entrypoint.py`, never `uvicorn` directly. Before
  uvicorn is imported it runs `guard.require_local_boot(os.environ)`, which
  requires `KDO_LOCAL_ONLY=1`, a local-only `ENVIRONMENT`, local endpoints, and
  no real credentials. On any violation it prints `REFUSING TO START` and exits
  `3`; the container never serves traffic.
- **No egress.** The compose network `kdo_local` is `internal: true`, so
  containers have no route off the network. The app can reach `db` and
  `rest-shim` intra-network but cannot reach any provider. Published ports stay
  reachable from the host on `127.0.0.1` via the Docker userland proxy.
  `local_stack.py egress-check` (run inside the app) proves it: it opens TCP 443
  to `api.openai.com`, `api.anthropic.com`, `graph.facebook.com`,
  `api.linkedin.com` and fails if any succeed.

## Migration profile and readiness

Migrations are **not rewritten**. The investigation shows why the from-zero
chain is not contiguous:

- `migrations/019_missing_core_tables.sql` creates
  `autonomous_decisions(id, workspace_id, payload jsonb, created_at)`.
- `migrations/022_condition_engine_persistence_contract.sql` runs
  `ALTER TABLE autonomous_decisions ADD COLUMN decision_key AS (decision ->> 'id')`,
  assuming a `decision jsonb` column that the deployed production table has but
  a from-zero build does not. It is a delta against an out-of-band table shape,
  so it cannot apply to a DB built from `019`.

So `bootstrap-db --profile full` honestly stops at `022` after ~25 files. The
supported local path is `--profile director`: a curated, ordered subset of real
migration files (`DIRECTOR_PROFILE` in `scripts/local_stack.py`) that applies
cleanly from zero and yields the core Director / outbox / colony tables:

`017, 019, 153, 154, 163, 166, 175, 176, 212, 213, 214, 215, 216, 228, 234,
235, 236, 237, 238, 239, 240, 242`.

`local_stack.py readiness` prints a JSON report — present/missing tables,
supported scenarios, and unavailable services — so the local profile is explicit
instead of a generic "missing infrastructure". It never fakes healthy state: the
app's `/health/ready` stays `503` because it also needs model gateways and
tables outside this profile; `/health/live` is `200`.

## Security model / proof

The guard is `services/local_environment_guard.py`, covered by
`tests/test_local_stack_isolation.py`, `tests/test_local_stack_boot_guard.py`,
and `tests/test_local_stack_compose_contract.py`.

- **Boot**: `require_local_boot()` is called by `scripts/local_entrypoint.py`
  before uvicorn; a violation exits `3` and the app never starts.
- **Endpoints**: `local_database_target()` accepts only loopback/compose hosts
  and `kdo_local`/`wave-tests`/`*_local`/`*_test`. `local_supabase_url()`
  rejects `*.supabase.co`/`*.supabase.in` and credential-bearing URLs. A dynamic
  scan validates every `*_DSN`, `*_DATABASE_URL`, `*_DB_URL`, `REDIS_URL` and
  `SUPABASE_*URL`.
- **Credentials**: the whole family surface is reviewed, not one provider:
  `model_provider` (OpenAI/Anthropic/Gemini/DeepSeek/Mistral/Groq/Together/
  Cohere/Replicate/HF/Azure/AWS/xAI/Perplexity/Fireworks/OpenRouter/Cerebras/
  SambaNova/Voyage/Jina/Cloudflare/NVIDIA/NIM/Anyscale/Lepton), `social_publishing`
  (Facebook/Instagram/Threads/TikTok/YouTube/Pinterest/Reddit/Telegram/Discord/
  Slack/Twitter/X/LinkedIn/Mastodon/`APP_SECRET`/`VERIFY_TOKEN`),
  `email_messaging` (SMTP/SendGrid/Mailgun/Resend/Postmark/Twilio),
  `external_research` (SerpAPI/Tavily/Brave/Exa/BrightData/Apify/ScrapingBee),
  and `payments` (Stripe/PayPal). A non-empty, non-placeholder value is a
  violation.
- **Network**: compose network is `internal: true`; `egress-check` proves no
  provider egress.
- **No delivery**: `services/local_publish_sink.py` returns a synthetic,
  deterministic `local-sink-<hash(idempotency_key)>` id and explicit
  `mode="local_sink"`, `simulated=True`, `is_real_publication=False`. The
  connector envelope honours a provider-declared mode, so a sink receipt is
  never labelled `live`; a real connector (which declares no mode) stays `live`.
  Replays with the same idempotency key return the same id and never create a
  second publication. No HTTP client is constructed.

## End-to-end status (precise)

- **Connected simulation** (`tests/test_local_stack_connected_simulation.py`,
  passing): real admission -> real `run_spawned_wave` -> real
  `_connector_execute` with the sink. Admission authority and external-action
  authority are both false; the wave is `advisory_only`; the receipt is
  `simulated`.
- **Staged script** (`scripts/local_mission_simulation.py`): stages are labelled
  `[staged]`, the report sets `mode="staged"` and `full_end_to_end=false`, and
  the durable outbox drain is marked `not run locally`.
- **Durable outbox drain**: not run locally — it needs the full governed kernel
  tables that the non-contiguous chain does not provide.

## Limitations (honest)

1. **Full migration chain from zero does not apply** (root cause above:
   `019` vs `022`). No history is rewritten; the documented local path is
   `--profile director`, and schema-backed behaviour is proven by the repo's own
   targeted postgres tests.
2. **`/health/ready` is 503** by design: it needs external model gateways and
   tables outside the director profile. `/health/live` is 200 and the app boots
   degraded-tolerant. `local_stack.py readiness` reports the exact supported
   profile instead.
3. **PostgREST image is distroless**, so it cannot run a Docker healthcheck;
   reachability is proven through `rest-shim`.
4. **Unavailable services**: external model providers (no gateway; adapters
   report `dependency_unavailable`), KDO Command Center and KCPG Gateway
   (separate repositories, not vendored).
5. **Engine output** in tests comes from the repository's deterministic test
   doubles only; no real model is called.

## Files

- `deploy/local/docker-compose.local.yml` — the stack (db, rest, rest-shim, app).
- `deploy/local/nginx/rest-v1.shim.conf` — `/rest/v1` -> PostgREST rewrite + auth strip.
- `deploy/local/bootstrap_supabase_compat.sql` — extensions/auth/cron/storage/vault
  shims and `service_role` grants.
- `deploy/local/.env.local.example` — dummy, loopback-only template.
- `scripts/local_entrypoint.py` — fail-closed preflight before uvicorn.
- `scripts/local_stack.py` — `check` / `wait-db` / `bootstrap-db` / `readiness` /
  `egress-check` / `rest-smoke`.
- `scripts/local_mission_simulation.py` — staged simulation + report.
- `services/local_environment_guard.py` — the isolation guard.
- `services/local_publish_sink.py` — the non-delivering publish sink.
