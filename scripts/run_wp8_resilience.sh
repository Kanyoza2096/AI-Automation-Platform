#!/usr/bin/env bash
# WP8 repeatable operational-resilience proof.
# Local fakes and in-process outbox only: no worker, provider, database or
# production data.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pytest -q \
  tests/reliability/test_wp8_operational_resilience.py \
  tests/reliability/test_wp7_end_to_end_integration.py \
  tests/test_autonomous_exception_recovery.py \
  tests/test_governed_provider_recovery.py \
  tests/test_scheduler_retry_classification.py \
  tests/test_director_worker_wave_batch_reconciliation.py \
  tests/test_c73_scheduled_reconciliation.py
