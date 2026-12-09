#!/usr/bin/env bash
# WP4 repeatable regression command for the WP1-WP3 governance stack.
# Local/fake infrastructure only; no production database or provider calls.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pytest -q \
  tests/reliability/test_wp1_wp3_cross_phase_certification.py \
  tests/reliability/test_wp3_durable_outbox_decision_authorization.py \
  tests/reliability/test_wp2_action_outbox_drainer.py \
  tests/reliability/test_wp2_outbox_correctness.py \
  tests/test_action_kernel_inline_decision_gate.py \
  tests/test_action_execution_kernel.py \
  tests/test_ipc05_governance_approval_convergence.py \
  tests/test_wp3_mission_execution_authority.py \
  tests/test_director_execution_governance.py \
  tests/architecture/test_brand_schedule_action_kernel.py \
  tests/engineering_vertical/test_governed_actions.py \
  tests/test_governed_contract_decision_metadata.py
