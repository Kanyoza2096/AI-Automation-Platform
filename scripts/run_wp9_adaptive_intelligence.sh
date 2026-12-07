#!/usr/bin/env bash
# WP9 repeatable adaptive-intelligence proof.
# Local deterministic gateway/runtime fakes only: no provider, worker,
# database or production data.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pytest -q \
  tests/reliability/test_wp9_adaptive_intelligence.py \
  tests/test_director_strategic_planning.py \
  tests/test_director_swarm_assessment.py \
  tests/test_director_swarm_planning.py \
  tests/test_director_swarm_mission_integration.py \
  tests/test_director_swarm_plan_preview.py \
  tests/test_director_swarm_summary.py \
  tests/test_director_swarm_evidence_api.py
