#!/usr/bin/env bash
# WP5 repeatable end-to-end mission proof.
# Local fakes only: no production database, provider call, migration or worker.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pytest -q \
  tests/reliability/test_wp5_end_to_end_mission_proof.py \
  tests/reliability/test_wp1_wp3_cross_phase_certification.py \
  tests/reliability/test_wp2_action_outbox_drainer.py \
  tests/reliability/test_wp2_outbox_correctness.py \
  tests/reliability/test_wp3_durable_outbox_decision_authorization.py \
  tests/test_action_kernel_inline_decision_gate.py \
  tests/test_action_execution_kernel.py \
  tests/test_director_execution_governance.py \
  tests/test_director_mission_runtime.py \
  tests/test_wp3_mission_execution_authority.py
