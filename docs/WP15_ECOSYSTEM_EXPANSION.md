# WP15 — Ecosystem Expansion

Status: local deterministic proof. Not a production/live acceptance claim.
Independent review remains pending.

## Branch and base

- Branch: `feat/wp15-ecosystem-expansion`
- Base: `31028f55ce10bb29512ea597f9654ffd7396b7cb` (WP14 checkpoint)
- WP14 feature commit: `9699512`
- No push, PR, merge, deploy, migration, worker activation, secret/config/flag
  change, production data access or provider side effect.

## Scope

WP15 proves the existing safe extension surfaces:

- authenticated workspace binding for plugin execution,
- explicit species workspace selection,
- service-registry extension admission,
- provider capability certification,
- versioned read-only provider binding contracts,
- and governance/compatibility boundaries.

No provider is contacted. The proof uses synthetic adapters and in-process
registries only.

## Added files

- `tests/reliability/test_wp15_ecosystem_expansion.py`
  - Seven focused tests.
- `scripts/run_wp15_ecosystem_expansion.sh`
  - Repeatable WP15 + existing extension/tenancy runner.

## Proofs

### Plugin workspace binding

- `run_plugin` resolves the authenticated `RequestContext` workspace.
- A client-supplied `workspace_id` hint is ignored for an ordinary operator.
- A client `workspace_id` inside params is stripped before the plugin sees it.
- Without a request context, plugin execution fails closed with
  `PluginWorkspaceError`.

### Explicit species selection

- A species operator may explicitly select a target workspace through the
  existing `RequestContext.effective_workspace` path.

### Extension registry admission

- `ServiceRegistry` accepts live extension instances.
- It rejects classes and routines as extension services.

### Provider capability certification

- A safe synthetic adapter passes structural certification.
- An adapter that does not declare `sandbox=True` is blocked.
- A non-idempotent adapter is blocked.
- An adapter missing the reconciliation surface is blocked at the protocol
  boundary.

### Versioned provider binding contracts

- `build_sector_provider_binding_contracts` returns schema
  `KDO.SectorProviderBindingContracts/v1`.
- The contract is read-only and reports that sector packs do not grant
  execution authority.
- Every binding is `BOUND`, declares a governed provider action and provider,
  and its required gates are a subset of its satisfied gates.
- Every binding delegates authority to the Action Kernel and Connector Fabric.

## Test commands and results

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
  ./scripts/run_wp15_ecosystem_expansion.sh
```

Result: **35 passed** (7 WP15 + 28 existing extension/tenancy tests).

WP15 test file alone:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
python -m pytest -q tests/reliability/test_wp15_ecosystem_expansion.py
```

Result: **7 passed**.

### WP4–WP14 regression baselines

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
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp14_multi_organisation_platform.sh
```

Actual results: **156**, **199**, **76**, **69**, **47**, **53**, **96**, **29**,
**37**, **51** and **54** passed.

### Director and reliability

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  tests/director tests/reliability
```

Result: **416 passed, 12 skipped, 6 subtests passed**.

### Broad suite comparison

WP15 branch:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  --ignore=tests/test_legacy_devotional_source.py \
  --ignore=tests/test_trend_smart_sensor.py
```

Result: **102 failed, 5,116 passed, 40 skipped, 6 subtests passed**.

WP14 base `31028f5`, same command:

Result: **102 failed, 5,109 passed, 40 skipped, 6 subtests passed**.

Failure-set comparison:

- Only in WP15: **0**
- Only in base: **0**
- Inherited failures: **102**
- New failures: **0**
- Pass increase: **+7**, matching the 7 WP15 tests.

## Inherited failure excluded from the focused runner

`tests/test_action_boundary_audit.py::test_provider_transports_are_explicit_execution_boundary_adapters`
fails on the WP14 base as well. It is inherited and is not caused by WP15.

## Residual defects and limitations

The WP6 consolidated register remains open:

1. DecisionGate cache-first revocation freshness.
2. Post-side-effect revocation/replay tradeoff.
3. Gmail raw provider HTTP boundary.
4. Approval metadata documentation mismatch.
5. Reliability hardening where evidence exists but no bounded probe adapter.
6. `HealthMonitorService._snapshot_age_seconds()` event-loop assumption.

WP15 limitations:

- Certification is structural and synthetic; it does not certify a live
  provider adapter.
- Plugin execution is exercised through the in-process boundary, not a live
  HTTP plugin host.
- Binding contracts are read-only specifications; no new connector or provider
  is added.
- No production tenant, provider, worker or database is used.

## Verdict

WP15 local deterministic acceptance: **PASS** for the safe ecosystem-extension
scope.

Production/live acceptance is not claimed. Independent review remains pending.
