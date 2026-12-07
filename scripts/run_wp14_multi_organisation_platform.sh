#!/usr/bin/env bash
# WP14 repeatable multi-organisation proof.
# Local deterministic tests: disposable in-memory sqlite, no production data.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pytest -q \
  tests/reliability/test_wp14_multi_organisation_platform.py \
  tests/test_v82_tenant_workspace_isolation.py \
  tests/test_v68_13_tenant_bound_execution_integrity.py \
  tests/test_v68_14_business_outcome_tenant_integrity.py \
  tests/test_v68_15_learning_tenant_integrity.py \
  tests/test_v68_16_multi_tenant_adversarial_certification.py \
  tests/test_v71_2_agent_capability_permissions.py \
  tests/test_v71_6_agent_budgets.py \
  tests/test_c9_tenant_security_certification.py \
  tests/test_director_tenant_scope_api.py \
  tests/test_director_tenant_scope_audit.py
