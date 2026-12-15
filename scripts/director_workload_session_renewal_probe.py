"""One-shot, no-dispatch Director workload session renewal probe.

Run this only in the deployed KDO backend service shell that already holds the
Director runtime proof key. It exercises the real ``DirectorWorkloadClient`` /
``DirectorWorkloadSessionManager`` signed renewal path and never imports the
scheduled mission processor, admits a mission, runs a swarm wave, or calls a
dispatch route. Output and logs never contain tokens, possession proofs,
private keys, or raw session identifiers.
"""
from __future__ import annotations

import json
import os
import sys

from services.director.workload_session_probe import (
    PROBE_ENABLE_ENV,
    PROBE_WORKSPACE_ENV,
    DirectorWorkloadProbeConfigurationError,
    run_director_workload_session_renewal_probe,
)


def run() -> int:
    if os.environ.get(PROBE_ENABLE_ENV, "").strip().lower() != "true":
        print(json.dumps({
            "status": "blocked",
            "reason": "explicit_probe_opt_in_required",
            "expected_setting": PROBE_ENABLE_ENV,
            "dispatch_triggered": False,
        }))
        return 2

    workspace_id = os.environ.get(PROBE_WORKSPACE_ENV, "").strip()
    if not workspace_id:
        print(json.dumps({
            "status": "blocked",
            "reason": "director_workspace_configuration_required",
            "expected_setting": PROBE_WORKSPACE_ENV,
            "dispatch_triggered": False,
        }))
        return 2

    try:
        result = run_director_workload_session_renewal_probe(
            workspace_id=workspace_id
        )
    except DirectorWorkloadProbeConfigurationError as exc:
        # Configuration codes only name missing settings or the identity
        # contract; they never carry secret values.
        print(json.dumps({
            "status": "blocked",
            "reason": str(exc),
            "dispatch_triggered": False,
        }))
        return 2

    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("status") in ("renewed", "not_due") else 1


if __name__ == "__main__":
    sys.exit(run())
