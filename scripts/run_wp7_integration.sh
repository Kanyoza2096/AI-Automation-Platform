#!/usr/bin/env bash
# WP7 repeatable integration proof.
# Local fakes and disposable SQLite files only: no database, provider, migration,
# worker or production data.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pytest -q \
  tests/reliability/test_wp7_end_to_end_integration.py \
  tests/test_director_governed_worker_loop.py \
  tests/test_director_swarm_assessment.py \
  tests/test_director_swarm_planning.py \
  tests/test_director_swarm_mission_integration.py \
  tests/test_director_swarm_plan_preview.py \
  tests/test_director_swarm_summary.py \
  tests/architecture/test_v71_12_worker_task_handoff.py \
  tests/architecture/test_v71_13_worker_task_progress.py \
  tests/test_v71_12_workforce_certification.py \
  tests/test_phase58_kcpg_action_convergence.py \
  tests/test_v73_intelligence_execution_convergence.py
