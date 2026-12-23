#!/usr/bin/env python3
"""Fail-closed local entrypoint for the KDO compose stack.

The compose app must never start if the effective environment is not provably
local-only. This runs before uvicorn is imported and refuses any remote
database, real Supabase project, or real provider/social/model credential.

Usage:
    python scripts/local_entrypoint.py --check-only
    python scripts/local_entrypoint.py -- --host 0.0.0.0 --port 10000
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services import local_environment_guard as guard  # noqa: E402

EXIT_REFUSED = 3


def preflight() -> None:
    try:
        report = guard.require_local_boot(os.environ)
    except guard.EnvironmentViolation as exc:
        print("local_entrypoint: REFUSING TO START", file=sys.stderr)
        for violation in exc.violations:
            print(f"  - {violation}", file=sys.stderr)
        raise SystemExit(EXIT_REFUSED) from exc
    # Flush before exec: execvp replaces this process and would discard a
    # buffered stdout (docker logs is a pipe, so print is block-buffered).
    print(
        f"local_entrypoint: preflight OK ({', '.join(report.checked)})", flush=True
    )


def main(argv: list[str]) -> int:
    check_only = "--check-only" in argv
    preflight()
    if check_only:
        return 0

    forwarded = [arg for arg in argv if arg != "--check-only"]
    if "--" in forwarded:
        forwarded = forwarded[forwarded.index("--") + 1 :]

    argv = ["uvicorn", "main:app", *forwarded]
    os.execvp(argv[0], argv)
    return 0  # unreachable


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
