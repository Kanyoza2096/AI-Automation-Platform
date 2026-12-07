#!/usr/bin/env bash
# WP15 repeatable ecosystem-expansion proof.
# Local deterministic tests: no provider, worker, database or production data.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pytest -q \
  tests/reliability/test_wp15_ecosystem_expansion.py \
  tests/security/test_plugin_isolation.py \
  tests/reliability/test_v67_11_provider_certification_contract.py \
  tests/architecture/test_sector_provider_binding_contracts.py \
  tests/architecture/test_synthetic_sector_pack_certification.py \
  tests/tenancy/test_request_context.py \
  tests/security/test_tenant_isolation_matrix.py
