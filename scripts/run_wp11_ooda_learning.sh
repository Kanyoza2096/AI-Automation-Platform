#!/usr/bin/env bash
# WP11 repeatable verified-outcome OODA learning proof.
# Local deterministic tests: no provider, worker, database or production data.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pytest -q \
  tests/reliability/test_wp11_ooda_learning.py \
  tests/test_organism_event_to_ooda.py \
  tests/test_phase23_verified_outcome_unknown.py \
  tests/test_director_outcome_verification.py \
  tests/test_v71_44_coordinated_verification_outcome_closure.py \
  tests/test_business_outcome_learning.py \
  tests/reliability/test_business_outcome_verification.py \
  tests/organism/test_verified_business_outcome_learning.py \
  tests/organism/test_outcome_feedback.py
