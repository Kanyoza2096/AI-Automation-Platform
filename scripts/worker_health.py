#!/usr/bin/env python3
"""Container health probe for non-HTTP KDO processes.

The API has /health/live; CORE and WORKERS do not. Those processes publish a
small local heartbeat file so the container supervisor can distinguish a live
process from a wedged process without opening a network listener.

This probe validates the heartbeat mode when KDO_HEARTBEAT_EXPECTED_MODE is
set. Without that check, two workers sharing the default heartbeat path could
make one worker look healthy using the other worker's heartbeat.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

try:
    from services.worker_heartbeat import (
        DEFAULT_HEARTBEAT_PATH,
        DEFAULT_MAX_AGE_SECONDS,
        HeartbeatStatus,
        pid_alive,
        read_heartbeat,
    )
except ModuleNotFoundError:  # direct ``python scripts/worker_health.py`` execution
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from services.worker_heartbeat import (
        DEFAULT_HEARTBEAT_PATH,
        DEFAULT_MAX_AGE_SECONDS,
        HeartbeatStatus,
        pid_alive,
        read_heartbeat,
    )

DEFAULT_PATH = Path(DEFAULT_HEARTBEAT_PATH)
DEFAULT_MAX_AGE = DEFAULT_MAX_AGE_SECONDS


def main() -> int:
    path = Path(os.getenv("KDO_HEARTBEAT_FILE", str(DEFAULT_PATH)))
    try:
        max_age = float(os.getenv("KDO_HEARTBEAT_MAX_AGE_SECONDS", DEFAULT_MAX_AGE))
    except ValueError:
        max_age = DEFAULT_MAX_AGE

    expected_raw = os.getenv("KDO_HEARTBEAT_EXPECTED_MODE", "").strip()
    expected_modes = (
        tuple(item.strip() for item in expected_raw.split(",") if item.strip())
        if expected_raw
        else None
    )

    evidence = read_heartbeat(
        path,
        expected_modes=expected_modes,
        max_age_seconds=max_age,
        pid_probe=pid_alive,
    )
    return 0 if evidence.status is HeartbeatStatus.OK else 1


if __name__ == "__main__":
    raise SystemExit(main())
