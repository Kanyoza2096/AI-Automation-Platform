#!/usr/bin/env bash
# WP12 repeatable controlled-autonomy proof.
# Local deterministic tests: no provider, worker, database or production data.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pytest -q \
  tests/reliability/test_wp12_controlled_autonomy.py \
  tests/test_v71_6_agent_budgets.py \
  tests/test_v71_7_human_takeover.py \
  tests/test_v68_4_business_workflow_autonomy.py \
  tests/test_v71_9_bounded_autonomous_operations.py \
  tests/test_autonomy_phase_reporting.py
