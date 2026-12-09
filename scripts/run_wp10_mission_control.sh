#!/usr/bin/env bash
# WP10 repeatable Mission Control truthfulness proof.
# Read-only local API tests: no worker, provider, database or production data.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pytest -q \
  tests/reliability/test_wp10_mission_control.py \
  tests/test_director_mission_control_api.py \
  tests/test_director_mission_control_projection.py \
  tests/test_director_mission_health.py \
  tests/test_director_mission_health_api.py
