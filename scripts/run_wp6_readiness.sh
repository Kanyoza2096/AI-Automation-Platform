#!/usr/bin/env bash
# WP6 repeatable readiness proof.
# Local fakes and temporary files only: no database, provider, migration or worker.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pytest -q \
  tests/test_wp6_truthful_operational_readiness.py \
  tests/test_platform_state_health.py \
  tests/test_platform_state.py \
  tests/test_health_monitor_observability.py \
  tests/test_runtime_architecture.py \
  tests/test_c9_runtime_hardening.py \
  tests/test_v72_2_command_center_read_model.py \
  tests/architecture/test_vnext_platform_control_plane_read_model.py \
  tests/test_live_runtime_truth.py
