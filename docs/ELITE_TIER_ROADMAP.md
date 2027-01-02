# Elite-tier engineering: what shipped, what is sequenced, what is refused

This document is the plan behind the polish program. It exists because "make it
world class" is not actionable on its own, and because a plan that claims a
2,338-file refactor is a plan that will not happen.

The organising idea: **do not try to make the whole repository clean. Make it
impossible for it to get dirtier, then pay the debt down where you are already
working.**

---

## 1. The honest starting position

Measured on `staging`, 2027-01-01, by `python scripts/quality_gate.py --all`:

| Measure | Value |
| --- | --- |
| Python files (excluding vendored trees) | 2,338 |
| SQL migrations | 311 |
| Migrations with a duplicate ordering prefix | 50 |
| Static-analysis findings, total | 9,479 |
| — ruff | 5,043 |
| — mypy | 4,436 |
| Files/tools carrying findings | 1,594 |
| Broad `except Exception` sites | ~2,800 |
| Director test files | 1,485+ passing, 120 failing on baseline |

Two consequences follow, and they are not negotiable:

1. **A repo-wide gate is impossible today.** Any job that fails on 9,479 findings
   is red from the first commit and stays red. A permanently red gate is worse
   than no gate: it teaches the team that red means nothing.
2. **Bulk mechanical fixes are unsafe.** Rewriting 2,800 `except Exception`
   clauses or squashing 311 migrations requires knowing, per site, which
   exceptions were actually possible and which migrations were actually applied.
   That knowledge is not in the code. Guessing it produces a confident-looking
   diff that silently changes failure semantics.

So the program is a **ratchet**, not a rewrite.

---

## 2. What shipped in this tranche

### 2.1 The changed-file ratchet (the foundation)

`scripts/quality_gate.py` + `.quality-gate-baseline.json` + `pyproject.toml`.

- Runs ruff and mypy **only on files a change touches** (branch diff + uncommitted
  + untracked).
- Compares per-file finding counts against the checked-in baseline. A file at its
  baseline passes; the next finding fails. A file with no baseline entry must be
  clean.
- A missing tool is a *skip*, never a failure, so the gate cannot break a
  developer whose environment lacks ruff.
- `.pre-commit-config.yaml` runs it on staged files; `.github/workflows/quality-gate.yml`
  runs it against the base branch, plus a report-only whole-repo job that records
  the debt trend as an artifact.

Why this shape: it is green on day one, it cannot regress, and it needs no
migration of the existing 9,479 findings. The baseline is the debt ledger.

### 2.2 One migration ordering rule

`scripts/migration_order.py`. `bootstrap_migrations.py` and `verify_migrations.py`
now delegate to it instead of each carrying their own copy.

### 2.3 Pinned contracts

| Contract | Test |
| --- | --- |
| Liveness must not touch a dependency | `tests/test_health_surface_contract.py` |
| Readiness is cached-evidence based, fails closed with `Retry-After` | same |
| `/health/ready` answers HEAD as well as GET | same |
| Migration ordering is filename order, stated once | `tests/test_migration_hygiene.py` |
| The two migration scripts cannot drift apart again | same |
| Duplicate migration prefixes cannot grow past 50 | same |
| The ratchet absorbs exactly the baseline and no more | `tests/test_quality_gate.py` |

### 2.4 The observability contract (Phase 4, core delivered)

`core/structured_logging.py` + 17 tests. Before this, `services/director/observability.py`
owned trace correlation (`TraceContext`) and structural redaction, and
`core/redaction.py` owned free-text redaction - but nothing joined them into the
line an operator reads, so every call site invented a format. `log_event()` is
that join:

* one JSON object per call, on the logger at the requested level;
* every value redacted - keys via `SENSITIVE_KEY_PARTS`, free text via
  `sanitize_error_message`, containers via `redact`;
* bounded - `MAX_FIELDS` extra fields, `MAX_TEXT` per value;
* attributable - trace/correlation/workspace/mission/task ids from any
  `TraceLike` (a structural Protocol, so no Director import);
* honest - an unregistered reason code is recorded as `reason_known: false`,
  never invented and never raised, because the caller is already failing.

Two consolidations came with it, both forced by the layering guard:

1. **One sensitive-key list.** `SENSITIVE_KEY_PARTS`, `REDACTED`, `redact` moved
   into `core/redaction.py`; `observability` re-exports them, so no call site
   moved. A test asserts object identity, because a stale second copy is a
   security bug - whichever copy is out of date silently stops redacting.
2. **One dependency direction.** `core/structured_logging.py` must not import
   `services/`, because that pulls the whole Director package and therefore
   FastAPI into every worker, script and CLI. A test greps its own source to
   enforce it - and caught the violation while being written.

Validation while doing this found a real near-miss: the first attempt at moving
the key list dropped `credential` and `session_key`. The identity test and the
per-key redaction test exist because of it.

---

## 3. The defects this tranche actually found

These are the point. Each was invisible before the gate existed.

1. **`services/director/api.py:499` — `NameError` waiting for the right deployment.**
   The module logger is `log`; an optional-governance `except ImportError` branch
   called `logger.debug`. The Director API would crash *at import time* on any
   deployment where `services.director.deliberation` is not importable. Fixed.

2. **`services/director/orchestration/stigmergy.py` — variable shadowing across loops.**
   `key` held a `(task_id, verb)` tuple in the frontier accumulation loop and a
   `work_key(...)` string in the emit loop, in the same scope. mypy could not
   prove the second loop, which is the kind of thing that turns into a
   `TypeError` after the next edit. Renamed to `pull_key`. Fixed.

3. **`scripts/bootstrap_migrations.py` vs `scripts/verify_migrations.py` — two
   different apply orders.** Bootstrap sorted by filename; verify sorted by
   numeric prefix. This repository mixes `NNN_` and `YYYYMMDDHHMMSS_` naming, and
   for those two conventions the sorts disagree. So the verifier could report
   `STRUCTURE OK` for an order the bootstrapper would never use. Unified.

4. **The structure gate hung.** Both scripts computed gaps as
   `range(min(prefixes), max(prefixes) + 1)` with **list** membership. `max` is a
   timestamp prefix (~2.0e12), so the loop ran for trillions of iterations. The
   gate never finished, which is why nobody trusted it. Now bounded to the legacy
   `NNN_` range and set-based; it completes in milliseconds.

5. **The ratchet itself had a hole.** `git diff` never reports untracked files, so
   a brand-new module could carry any number of violations and pass. Found by
   deliberately trying to make the gate fail, then fixed with
   `git ls-files --others --exclude-standard`.

Defect 5 is the important one methodologically: **a gate you have not tried to
defeat is not known to work.** Every gate in this tranche is tested in both
directions.

---

## 4. Sequenced plan for the remainder

Ordered by (value ÷ risk). Each phase has an exit criterion that is a measurement,
not an opinion. Nothing here requires a big-bang change.

### Phase 2 — make the ratchet load-bearing (1 week)

- Turn the `quality-gate` workflow into a **required** check on `staging`.
- Add a weekly job that rewrites the baseline *downwards only*: any file whose
  finding count fell gets its budget lowered, so paying debt is permanent.
- Exit criterion: baseline entry count strictly decreases two weeks running.

### Phase 3 — the `BLE001` burn-down, by module ownership (ongoing)

2,800 blind `except Exception` sites is the single largest correctness risk in the
repository, because each one converts a real failure into a silent `None`.

Do it by **module, not by rule**:

1. Pick the modules a team owns (`services/action_outbox_worker.py` first — it is
   the most robust component and a good template).
2. Replace `except Exception` with the specific exceptions the call can raise;
   re-raise anything unknown.
3. Never widen a retry: a broad catch that retries is how `outcome_unknown`
   incidents happen.
4. Each module lands as its own small PR with its own test.

Exit criterion: `BLE001` count in the baseline falls monotonically; no module
regresses.

### Phase 4 — observability contract (core delivered; adoption open)

- ~~One structured logger, one field schema~~ — **delivered** as
  `core/structured_logging.py::log_event` (see 2.4). What remains is *adoption*:
  ~21 `getLogger` sites still format their own lines. Convert them module by
  module, the same way as Phase 3, rather than in one sweep.
- Every `reason_code` a gate can emit must appear in one registry, so a blocked
  mission is diagnosable from a log line alone.
- Exit criterion: a blocked mission can be reconstructed from logs without
  reading source. **Not met yet** — the emitter exists, the call sites have not
  moved. This is the honest status.

### Phase 5 — the health surface (2 weeks, deployment-coupled)

Five health endpoints exist (`/health`, `/health/live`, `/health/ready`,
`/health/detailed`, plus the engineering worker's own). The contracts are now
pinned; consolidating them is a deployment change, because probes live outside
this repository.

- Keep `/health/live` and `/health/ready`; deprecate the rest behind a flag.
- Exit criterion: one liveness and one readiness endpoint, documented, with
  probe configuration recorded in the repo.

### Phase 6 — migration history (high risk, needs an owner decision)

311 migrations, 50 duplicate prefixes, a chain that does not build from zero
(stops at `022_condition_engine_persistence_contract.sql`). Ordering is now at
least consistent and the gate is usable.

- **Do not squash.** Squashing applied migrations against a live Supabase ledger
  is a data-loss class operation.
- The only safe move is a **reconciliation document**: for each migration, applied
  or not, per environment. Then a single baseline schema plus forward-only
  migrations.
- Exit criterion: `structure_report(strict_gaps=True)` passes, and the from-zero
  chain builds.

### Phase 7 — test signal (1 week)

120 tests fail on `staging`, identically on baseline, and CI runs 17 curated jobs.
A suite with a permanently red tail provides no signal.

- Mark the known-red set `xfail(strict=False)` with a linked issue each, so a
  *new* failure is visible.
- Exit criterion: default `pytest` run is green; known-red is an explicit list.

---

## 5. Deliberately refused, with reasons

| Tempting move | Why not |
| --- | --- |
| Repo-wide `ruff format` / strict ruleset | 2,338 files change at once; review becomes impossible and real fixes hide in the noise. |
| Bulk rewrite of 2,800 `except Exception` | Requires per-site knowledge of what can actually raise. Bulk edits silently change failure semantics. |
| Squashing 311 migrations | Applied against a live ledger; unrecoverable if wrong. |
| Deleting `business_*` modules | They look unused, but "looks unused" is not evidence. Needs import-graph proof per module first. |
| Turning on Director flags in production | A PR is not deployment proof. Flags stay off until the budget/latency is observed on the real adapter. |
| Repo-wide mypy strictness | 66% annotation coverage; strict mode on day one is 4,798 findings becoming tens of thousands. |

---

## 6. Using it

```bash
python scripts/quality_gate.py                 # changed vs origin/staging
python scripts/quality_gate.py --staged        # staged only (pre-commit uses this)
python scripts/quality_gate.py --all --json d.json   # debt inventory, report-only
python scripts/quality_gate.py --write-baseline      # re-seed after paying debt down
python scripts/verify_migrations.py --structure-only # migration ordering check
```

When you fix findings in a file, re-seed the baseline for that file and commit the
smaller number. That is how the debt comes down: never in one commit, always in
the direction of less.
