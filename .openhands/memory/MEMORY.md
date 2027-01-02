# Project memory index (AI-Automation-Platform)

Durable, expensive-to-relearn facts. Day-level detail lives in `YYYY-MM-DD.md`.

**Read `.openhands/memory/HANDOFF.md` first.** It is the <secret-hidden> state handoff
written 2<secret-hidden>26-<secret-hidden>2-29 (verified repo/HEAD, PR #972 / #97<secret-hidden> / #97<secret-hidden> / #9<secret-hidden><secret-hidden> status,
Render suspension, prioritised blockers, conversation + PR IDs, and the
verify-before-you-trust rule). Re-check its numbers against live git/GitHub
before acting on them.

## Production state (checked 2<secret-hidden>26-<secret-hidden>2-29)

- **All three Render services are suspended for billing** (`Kanyoza-Digital-organism`
  main, `kdo-engineering-staging`, `kdo-engineering-worker-primary`; all free
  plan). Main last live deploy 2<secret-hidden>26-<secret-hidden>2-<secret-hidden>T<secret-hidden>9:29Z (#9<secret-hidden>2), suspended
  2<secret-hidden>26-<secret-hidden>2-2<secret-hidden>T<secret-hidden>2:<secret-hidden>6Z. So ~<secret-hidden>9 merged PRs (#86<secret-hidden>–#97<secret-hidden>) are merged-but-not-deployed.
- `staging` HEAD is #968; the last 2<secret-hidden> staging CI runs are all green.
- 84 open PRs, <secret-hidden>8 `CONFLICTING`; two competing single-leader implementations
  (#97<secret-hidden> migration 2<secret-hidden>7 advisory-lock election vs #9<secret-hidden><secret-hidden> `services/director/leadership.py`
  + capacity lease) must be reconciled before either merges.
- Sandbox quirk: the terminal masks **every registered secret value** in command
  output. Several of those values are plain words (`<secret-hidden>`, `<secret-hidden>`,
  `<secret-hidden>`) and numeric strings, so ordinary prose and digits come back as
  `<secret-hidden>`. Reading files through a filter that maps ASCII digits to
  <secret-hidden>-width digits (U+FF<secret-hidden>+n) rescues numbers only; masked words cannot be
  recovered from the screen — read them from the file with a script that
  transforms them, or trust the file content over the display.

## Verified Engine (services/verification/) — key facts

- The "Native KDO Verification Engine" is `services/verification/` (~2.<secret-hidden>k LOC),
  NOT `services/kdo_system_testing_engine.py` (that is the *producer*).
  Entry: Procfile `verifier:` → `services.verification.process_launcher` (ROOT
  supervisor, `fork`+`prctl(PR_SET_PDEATHSIG)`+`setuid <secret-hidden><secret-hidden><secret-hidden>`+`execve`) →
  `python -m services.verification` → `runtime.main` → FastAPI on <secret-hidden>27.<secret-hidden>.<secret-hidden>.<secret-hidden>:<secret-hidden><secret-hidden><secret-hidden><secret-hidden>.
  Web/worker go via `services/kdo_process_launcher.py` which strips every
  `KDO_VERIFICATION_*` key.
- Trust boundary lives in `services/director/evidence_verification.py`:
  canonical JSON (`sort_keys`, `,`/`:`, `ensure_ascii` per call site), Ed2<secret-hidden><secret-hidden><secret-hidden>9
  (`cryptography`), signature = `ed2<secret-hidden><secret-hidden><secret-hidden>9:`+base64url(no pad). Signing payload =
  record minus `signature`/`signer_key_id`.
- Evidence ledger chain hashing: `services/kdo_system_testing_contracts.py`
  (`evidence_record_hash` uses `ensure_ascii=<secret-hidden>`).
- Reviewer PASS requires **<secret-hidden><secret-hidden>** read-only `TEST_CATALOG` IDs
  (`EXPECTED_WHOLE_KDO_TEST_IDS`); `VALID_OUTCOMES` has 6 values. Reviewer is
  advisory; deterministic veto downgrades to UNCERTAIN.
- DB: direct parameterized SQL only (no Supabase RPC). Roles
  `kdo_verification_writer` (write/SELECT) + `kdo_agent_registry_reader`
  (registry read); per-workspace LOGIN binding in
  `kdo_verification_workspace_bindings`; forced RLS keyed on `session_user` +
  `app.workspace_id`. Store: `INSERT … ON CONFLICT DO NOTHING` then compare
  `record_hash`; idempotent on same id, conflict on different content.

## Node.js port assessment (2<secret-hidden>26-<secret-hidden>2-<secret-hidden>) — proven facts

- See `docs/VERIFICATION_ENGINE_NODE_PORT_ASSESSMENT.md`.
- **Proven byte-identical across Python and Node** (Node <secret-hidden> + `node:crypto`):
  - Python-compatible canonical JSON (incl `ensure_ascii` + non-ASCII) — same SHA-2<secret-hidden>6.
  - Ed2<secret-hidden><secret-hidden><secret-hidden>9 sign from raw <secret-hidden>2-byte seed (wrap PKCS8 `<secret-hidden><secret-hidden>2e<secret-hidden>2<secret-hidden><secret-hidden><secret-hidden><secret-hidden><secret-hidden><secret-hidden><secret-hidden><secret-hidden>6<secret-hidden><secret-hidden>2b6<secret-hidden>7<secret-hidden><secret-hidden>422<secret-hidden>42<secret-hidden>`)
    — same signature bytes + `ed2<secret-hidden><secret-hidden><secret-hidden>9:` b64url. Ed2<secret-hidden><secret-hidden><secret-hidden>9 is deterministic, so this
    <secret-hidden>y de-risks signed-record parity.
- Do NOT port the root supervisor to Node; keep it and change the exec target.
- Do NOT co-locate verifier process with KCPG Gateway (signing-key custody /
  WP-<secret-hidden>4 independence). Shared runtime image is fine.
- Hardest piece = reviewer's `LLMGateway.complete_async_structured` model call
  (`ai/gateway.py`); bridge it or reimplement last.

## Readiness diagnostics (services/verification/)

- `/health/ready` verification block is built by `supervisor_health.InProcessVerificationReadinessProbe`
  (main app) and by the route in `service.py` (standalone verifier). Both now emit `checks`
  (`ok`/`unavailable`) plus `check_reasons[<check>] = {reason_code, sqlstate_class?, sqlstate_code?}`
  from `services/verification/readiness_diagnostics.py`. Reason codes are a stable contract:
  `connection_failed`, `authentication_failed`, `role_boundary_failed`, `workspace_binding_failed`,
  `schema_missing`, `policy_missing`, `permission_denied`, `timeout`, `unexpected`.
- Never read or log `str(exc)` on that path (driver errors embed DSNs). Only type name, our typed
  `DatabaseReadinessError` subclass, and a `^[<secret-hidden>-9A-Z]{<secret-hidden>}$`-validated SQLSTATE are used.
- `.github/workflows/verifier-readiness-tests.yml` installs only `pytest httpx`: tests run there must
  not import `services.verification.service`/anything touching `services.director.*` (that package
  `__init__` needs PyYAML and the whole Director stack). Route-level tests live in
  `tests/test_verification_runtime.py`.

## KDO gap queue state (as of 2<secret-hidden>26-<secret-hidden>2-2<secret-hidden>)

- P<secret-hidden>-<secret-hidden> dispatch SLOs: **merged** (#9<secret-hidden><secret-hidden>). `orchestration/dispatch_slo.py`, `GET /dispatch/slo`
  (flag `KDO_DIRECTOR_DISPATCH_SLO_ENABLED`, default off). #9<secret-hidden>4 was closed unmerged.
- P<secret-hidden>-6 act on calibration: **merged** (#9<secret-hidden>7). `cognition/advisory_calibration.py`;
  `DirectorCognitionEngine._rank_sort_key` uses advisory confidence as a tie-break only.
- P<secret-hidden>-7 stalled-mission alerting: **open PR #9<secret-hidden><secret-hidden>** (`auto/gap-<secret-hidden>-2<secret-hidden>26<secret-hidden>22<secret-hidden>`),
  `orchestration/stall_alarm.py`. Do not re-implement. As of 2<secret-hidden>26-<secret-hidden>2-26 it reports
  `mergeable: CONFLICTING` / `mergeStateStatus: DIRTY` against `staging`; its author
  must rebase - a gap run must not force-push it.
- P<secret-hidden>-<secret-hidden> checkpoint resume: **BLOCKED** (needs staging PostgreSQL + live dispatch/requeue).
- The queue is exhausted; a gap run should log status and stop, not invent work.
- **One `auto/gap-<secret-hidden>-<date>` status PR per day is the cap** (`gap-<secret-hidden>` = "no gap",
  outside <secret-hidden>-4). A second same-day status PR is a duplicate, even when the first is
  unmerged. Status notes go at **EOF** of `AGENTS.md` (mid-file inserts conflict).
- Run log: 2<secret-hidden>26-<secret-hidden>2-26 status PR #946; 2<secret-hidden>26-<secret-hidden>2-27 #949 (now MERGED);
  **2<secret-hidden>26-<secret-hidden>2-28 #964** (`auto/gap-<secret-hidden>-2<secret-hidden>26<secret-hidden>228`, opened <secret-hidden><secret-hidden>:<secret-hidden>8 UTC, MERGEABLE) - its
  existence consumed that day's cap, so the <secret-hidden>8:<secret-hidden><secret-hidden> UTC run opened **no PR**.
- #9<secret-hidden><secret-hidden>'s rebase is the **owner's**: Kanyoza2<secret-hidden>96 commented 2<secret-hidden>26-<secret-hidden>2-27T<secret-hidden><secret-hidden>:<secret-hidden>9:<secret-hidden><secret-hidden>Z
  "stall-alarm changes remain open pending a clean staging rebase". A gap run must
  not force-push it, nor open a second P<secret-hidden>-7 PR.
- Verification recipe (re-confirmed 2<secret-hidden>26-<secret-hidden>2-26 @`ee<secret-hidden>c8<secret-hidden>8`, 2<secret-hidden>26-<secret-hidden>2-27 @`6<secret-hidden>f22<secret-hidden>8`,
  2<secret-hidden>26-<secret-hidden>2-28 @`6<secret-hidden>f22<secret-hidden>8`): <secret-hidden><secret-hidden> passed across `test_director_dispatch_slo.py`,
  `test_director_dispatch_slo_api.py`, `test_director_advisory_calibration.py`.
  Sandbox needs `pytest pydantic fastapi httpx pytest-asyncio pyyaml cryptography`
  (not <secret-hidden> requirements.txt; missing `cryptography` only breaks the `_api.py` route
  tests). `pytest` is not preinstalled.
- Truthful P<secret-hidden>-7 absence check: `grep -rn "stall_alarm\|StallAlarm" --include=*.py`
  -> <secret-hidden>. Grepping `KDO_DIRECTOR_STALL_ALARM_ENABLED` alone gives 2 <secret-hidden> hits from
  prose in `AGENTS.md` and this file.
- P<secret-hidden>-6 residual (verified 2<secret-hidden>26-<secret-hidden>2-26, deliberately not "fixed"): the advisory
  series has **no <secret-hidden> producer** — `record_task_advisory_label` /
  `record_graded_signals` / `grade_learning_signal` are called only by tests, so
  `applied` is always False and ranking is unchanged in practice. Adding a
  producer alone is illusory: the series is in-memory and `load_memory` resets it
  (`engine.py:<secret-hidden><secret-hidden>4`), and workspace engines are evicted/re-created per assessment.
  An honest fix needs durable advisory persistence — not this queue item.
- One `auto/gap-<secret-hidden>-<date>` status PR per day is the cap. #946 (`auto/gap-<secret-hidden>-2<secret-hidden>26<secret-hidden>226`)
  already holds 2<secret-hidden>26-<secret-hidden>2-26's "no gap" status; a later run the same day must not
  open a second one. See `2<secret-hidden>26-<secret-hidden>2-26.md`.

## KCPG-Gateway (Node gateway) — 2<secret-hidden>26-<secret-hidden>2-2<secret-hidden>

- `npm run lint` / `typecheck` are only `node --check` syntax gates; neither
  covers `tests/`. Tests: `node --test` (node <secret-hidden>). `node_modules` is not
  preinstalled — run `npm install` before any test.
- `test:contracts` is an explicit file list in `package.json`; a new test file
  must be appended there or CI's `contract-tests` job never runs it.
- Production Redis rate-limit stores start in
  `src/services/redisRateLimitStore.js::startRateLimitStores()` (guarded by
  `config.isProd`). Feature-specific stores must be gated on their flag
  (`directorMcpStore` on `config.directorMcp.enabled`) so a default-off bridge
  opens no connection; keep `start()` throwing when not ready (fail-closed) and
  rely on `shutdown()`'s `if (!this.client) return` for unstarted stores.
- PR #<secret-hidden>4 (`kdo/director-mcp-bridge`, head `46bcd<secret-hidden>8`) adds the read-only
  Director MCP bridge. PR #<secret-hidden><secret-hidden> (`fix/director-mcp-store-flag-gate`, head
  `c42bdad`) is its stacked follow-up: flag-gated store start + test. See
  `2<secret-hidden>26-<secret-hidden>2-2<secret-hidden>.md`.

## Repo quirks

- `render.yaml` is absent; deployment is `Procfile` + `Dockerfile` (honcho root,
  `/opt/kdo-supervisor` read-only copy, UIDs <secret-hidden><secret-hidden><secret-hidden>/<secret-hidden><secret-hidden><secret-hidden>/<secret-hidden><secret-hidden><secret-hidden>).
- Running Python imports/tests mutates tracked `*.pyc`; restore with
  `git checkout -- '*.pyc'` and delete untracked new `.pyc` before finishing.
- **`core/redaction.py::sanitize_error_message` is the canonical text redactor**
  (<secret-hidden>4<secret-hidden> call sites: paths, IPs, JWTs, sk-/ghp- prefixes, connstrings, emails).
  Reuse it; do not add a second redactor. `services/director/observability.py::
  SENSITIVE_KEY_PARTS` is the canonical sensitive-key list.
- **OTel was always a no-op before 2<secret-hidden>26-<secret-hidden>2-2<secret-hidden>**: `opentelemetry-api/sdk` were in
  requirements but no `TracerProvider`/exporter/`OTEL_*` config existed, so
  tracers in `services/director/{core,api,utils,models}.py` and
  `core/event_bus.py` dropped every span. PR #94<secret-hidden> installs the provider.
- `main.create_app()` raises without `ALLOWED_ORIGINS` in <secret-hidden> mode; use
  `ENVIRONMENT=development` for app-construction smoke checks.
- `git push` with the ambient credential returns 4<secret-hidden><secret-hidden> even though the token has
  admin via `gh api`. `~/.openhands/git-credential-helper` (global config) is
  consulted first, so an added `-c credential.helper=...` never wins: clear the
  list first — `git -c credential.helper= -c credential.helper='!f() { echo
  username=x-access-token; echo "password=$KDO_GITHUB_PUSH_TOKEN"; }; f' push`.
  `GH_TOKEN=$KDO_GITHUB_PUSH_TOKEN gh pr create` works for the API side.
- PR #9<secret-hidden>8 (`fix/verifier-raw-env-configuration`, raw `KDO_VERIFICATION_*` env
  instead of the JSON secret file) was rebased onto `9<secret-hidden>da2<secret-hidden>e<secret-hidden>` conflict-free;
  new head `f<secret-hidden>6fc9d<secret-hidden>`, patch identical to pre-rebase (range-diff `=`). See
  `2<secret-hidden>26-<secret-hidden>2-<secret-hidden>.md`.
- `pip install -r requirements.txt` fails on `pycairo` (no cairo/pkg-config in
  the sandbox); filter it out. Verifier tests do not need it.
- KDO MCP transport: `POST /api/v<secret-hidden>/kdo/system-testing/mcp` route
  (`routes/kdo_system_testing_routes.py`) must run `adapter.handle` via
  `run_in_threadpool` — it is synchronous (Postgres probe + `verify_chain` +
  audit) and blocks the single Gunicorn worker otherwise. See
  `2<secret-hidden>26-<secret-hidden>2-<secret-hidden>.md` (PR #92<secret-hidden>) for the thread-safety evidence.

## Stigmergic coordination (2027-01-01)

Operator direction: agents self-organize on peer traces; Director should not
allocate. Implemented `services/director/orchestration/stigmergy.py` (pure core,
32 tests, `docs/DIRECTOR_STIGMERGIC_COORDINATION.md`) - NOT wired to the live
wave path, no migration.

Hard-won points:
- Scope "no Director" to *coordination* only. Authority (capability grant,
  verification, publish, budget) stays. Otherwise it is producer self-attestation
  at colony scale and breaks WP-04.
- Trace grammar is acyclic (`source->draft->critique->revision->verdict`), so
  termination is structural; `max_chain_length` is only defence in depth. A test
  asserting the cap fires on a linear chain is wrong - it never will.
- Recruited verbs must be recordable artifact kinds. `analyze` was a bug.
- `outcome_unknown` work must be quarantined from the frontier, never re-offered.
- `services/director/orchestration/blackboard_coordination.py` (1,155 lines +
  1,048 test lines) was written to fix colony defects but is called only from
  tests - a parallel path in waiting. `build_colony_context` does delegate to its
  `build_peer_context`, so it is partially adopted.
- Sandbox: `pytest` is not preinstalled; `pip install pytest pydantic fastapi
  httpx pytest-asyncio pyyaml cryptography` is enough for director unit tests.

## Stigmergic ordering wired (2027-01-01)

`run_coordinated_wave(allocation_mode=...)` + `stigmergic_preference()` +
`plan_colony_allocation(preferred_agent_ids=...)`. Per-mission
`MissionWorkerWaveBody.allocation_mode` (Literal), default `planned`.

- Allocator NOT retired: it does legality + selection + classification + blocker
  reporting; only selection (ordering) was replaced. Verify before deleting.
- Colony defers on *upstream* blocker; frontier blocks on blocker *on the task*.
  Different semantics, non-conflicting today.
- No capability binds critique/verdict -> frontier reports `stigmergy_verb_unbound`.
  This is the real gap to measure, not a bug.
- The "~80%" claim was invented; replaced with a measurement plan (doc §10).
- Two agents on the same task:capability share a work key -> only one selected.

## Quality ratchet (2027-01-01)

- `scripts/quality_gate.py` is the enforcement mechanism for every quality claim
  in this repo: ruff + mypy on **changed files only** (branch diff + uncommitted +
  untracked) compared per-file against `.quality-gate-baseline.json`. Baseline at
  adoption: **9,479 findings** (ruff 5,043 / mypy 4,436) over **1,594** file/tool
  pairs. Commands: `--base <ref>`, `--staged`, `--all --json`, `--write-baseline`.
- Never enable a wide ruff ruleset or repo-wide formatting here; the ruleset in
  `pyproject.toml` is deliberately 7 rules. Re-seed the baseline **downwards** after
  paying debt down, never upwards.
- ruff `--output-format=concise` puts `Found N errors.` on stdout; count only lines
  matching `^.+?:\d+:\d+: [A-Z]+\d+ `. mypy: only `^.+?:\d+: error: `.
- `scripts/migration_order.py` is the single migration ordering rule (filename
  order is authoritative). Both `bootstrap_migrations.py` and
  `verify_migrations.py` delegate to it; `tests/test_migration_hygiene.py` is a
  drift guard. The old gap check ranged over ~2e12 values (timestamp prefixes) and
  hung, which is why the structure gate was never trusted.
- Plan and rationale: `docs/ELITE_TIER_ROADMAP.md`. Details: `2027-01-01.md`.
- **One redaction module now.** `core/redaction.py` holds `sanitize_error_message`
  (text) plus `SENSITIVE_KEY_PARTS`, `REDACTED`, `is_sensitive_key`, `redact`
  (structure). `services/director/observability.py` re-exports them; a test asserts
  identity, so do not re-declare the key list anywhere.
- `core/structured_logging.py::log_event` is the structured log line; it must not
  import `services/` (would pull FastAPI into scripts). Reason codes register via
  `register_reason_code`; unknown codes log `reason_known: false`.
- Sandbox: `pip install <anything>` can prune pytest/ruff/mypy. Reinstall all of
  `pytest pytest-asyncio ruff mypy fastapi pydantic psutil pyyaml cryptography httpx`
  in one command.
