#!/usr/bin/env bash
# WP13 repeatable organisational-intelligence proof.
# Local deterministic tests: no provider, worker, database or production data.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pytest -q \
  tests/reliability/test_wp13_organisational_intelligence.py \
  tests/architecture/test_wp13_organisational_intelligence_persistence.py \
  tests/architecture/test_wp13_evidence_source.py \
  tests/test_v71_3_agent_memory.py \
  tests/test_ipc12_objective_decision_convergence.py \
  tests/test_ipc14_objective_outcome_learning.py \
  tests/test_knowledge_repository_workspace_scope.py \
  tests/test_organism_goal_persistence.py \
  tests/test_organism_memory.py
