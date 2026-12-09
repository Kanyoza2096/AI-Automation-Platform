# WP14 — Multi-Organisation Platform

Status: local deterministic proof. Not a production/live acceptance claim.
Independent review remains pending.

## Branch and base

- Branch: `feat/wp14-multi-organisation-platform`
- Base: `fc586b60ca998fc085b3983abd1f6d4817fb3c33` (WP13 checkpoint)
- WP13 feature commit: `f05e641`
- No push, PR, merge, deploy, migration, worker activation, secret/config/flag
  change, production data access or provider side effect.

## Scope

WP14 proves the existing tenant/organisation boundaries:

- durable resource isolation bindings,
- explicit cross-organisation authorization,
- per-tenant capability policies,
- per-tenant budgets,
- tenant-scoped observability,
- and the adversarial multi-tenant certification.

The isolation store is disposable in-memory sqlite. No production Supabase,
real tenant/customer data or provider API is used.

## Added files

- `tests/reliability/test_wp14_multi_organisation_platform.py`
  - Seven focused tests.
- `scripts/run_wp14_multi_organisation_platform.sh`
  - Repeatable WP14 + existing tenant-isolation runner.

## Proofs

### Fail-closed isolation binding

- A resource binds to exactly one tenant/workspace.
- Same-scope access returns the binding fingerprint.
- Cross-tenant access raises `tenant_mismatch`.
- Cross-workspace access raises `workspace_mismatch`.
- Unknown resources raise `resource_scope_unknown`.
- Rebinding the same resource to another tenant raises
  `resource_scope_rebinding_denied`.
- Bindings report `authority="none"` and no authorize/execute/provider/Action
  Kernel capability.

### Tamper detection

- Mutating the stored tenant directly causes `isolation_record_tampered` on
  access.

### Tenant-scoped observability

- `list_scope` returns only the requested tenant/workspace records; tenant A
  never sees tenant B's mission or task.

### Explicit cross-organisation authorization

- A tenant-scoped DecisionGate approval authorizes its own workspace.
- The same decision is rejected for another workspace with `workspace mismatch`.
- A `platform`-scoped approved decision explicitly authorizes the action for
  both tenant workspaces.
- A denied platform decision is rejected with `not approved`.

### Per-tenant policies

- Tenant A grants `research.analyze` with an EU scope; tenant B has no such
  permission and its check is denied.
- A permission registry rejects a cross-workspace identity registry.
- A tenant B registry rejects tenant A's permission with `tenant_mismatch`.

### Per-tenant budgets

- Tenant A's budget is exhausted after one action; tenant B's budget still
  permits an action.
- Tenant B cannot resolve tenant A's budget ID.
- A budget registry rejects a cross-workspace identity registry.

### Adversarial certification

- The existing V68.16 certification reports `CERTIFIED`.
- Two synthetic tenants have zero lineage overlap.
- External side effects are zero.
- The certification grants no authority.

## Test commands and results

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
  ./scripts/run_wp14_multi_organisation_platform.sh
```

Result: **54 passed** (7 WP14 + 47 existing tenant isolation/security tests).

WP14 test file alone:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
python -m pytest -q tests/reliability/test_wp14_multi_organisation_platform.py
```

Result: **7 passed**.

### WP4–WP13 regression baselines

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp4_regression.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp5_mission_proof.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp6_readiness.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp7_integration.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp8_resilience.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp9_adaptive_intelligence.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp10_mission_control.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp11_ooda_learning.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp12_controlled_autonomy.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp13_organisational_intelligence.sh
```

Actual results: **156**, **199**, **76**, **69**, **47**, **53**, **96**, **29**,
**37** and **51** passed.

### Director and reliability

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  tests/director tests/reliability
```

Result: **409 passed, 12 skipped, 6 subtests passed**.

### Broad suite comparison

WP14 branch:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  --ignore=tests/test_legacy_devotional_source.py \
  --ignore=tests/test_trend_smart_sensor.py
```

Result: **102 failed, 5,109 passed, 40 skipped, 6 subtests passed**.

WP13 base `fc586b6`, same command:

Result: **102 failed, 5,102 passed, 40 skipped, 6 subtests passed**.

Failure-set comparison:

- Only in WP14: **0**
- Only in base: **0**
- Inherited failures: **102**
- New failures: **0**
- Pass increase: **+7**, matching the 7 WP14 tests.

## Residual defects and limitations

The WP6 consolidated register remains open:

1. DecisionGate cache-first revocation freshness.
2. Post-side-effect revocation/replay tradeoff.
3. Gmail raw provider HTTP boundary.
4. Approval metadata documentation mismatch.
5. Reliability hardening where evidence exists but no bounded probe adapter.
6. `HealthMonitorService._snapshot_age_seconds()` event-loop assumption.

WP14 limitations:

- The isolation store is in-memory sqlite, not production DB/RLS.
- Cross-organisation authorization is modelled through the existing
  `platform` DecisionGate scope. No new cross-tenant delegation plane is
  introduced.
- Per-tenant observability is proven at the isolation-binding scope. Mission
  Control projection is covered by WP10.
- Production tenant enforcement remains a DB/RLS/Action-Kernel responsibility;
  this harness does not replace it.
- No production tenant, provider, worker or database is used.

## Verdict

WP14 local deterministic acceptance: **PASS** for the multi-organisation
isolation and authorization scope.

Production/live acceptance is not claimed. Independent review remains pending.
