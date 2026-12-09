#!/usr/bin/env python3
"""Read-only KDO programme status and resume helper.

This does not schedule, dispatch or execute work. It reads the checked-in
manifest and local git state, then prints the next eligible tasks and their
exact proof commands for a human or agent to run.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "docs" / "kdo_programme_manifest.json"


def _git(*args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", *args], cwd=ROOT, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:
        return "unknown"


def main() -> int:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    tasks = manifest["tasks"]
    done = {task["id"] for task in tasks if task.get("status") == "done"}

    print(f"branch: {_git('branch', '--show-current')}")
    print(f"head:   {_git('rev-parse', 'HEAD')}")
    status = _git("status", "--porcelain")
    print(f"tree:   {'clean' if not status else 'dirty'}")
    print()

    print("status:")
    for state in ("done", "local_implementation_review_pending", "in_progress", "todo", "blocked"):
        ids = [task["id"] for task in tasks if task.get("status") == state]
        if ids:
            print(f"  {state}: {', '.join(ids)}")
    print()

    eligible = []
    for task in tasks:
        if task.get("status") != "todo":
            continue
        if all(dep in done for dep in task.get("depends_on", [])):
            eligible.append(task)
    print("next eligible:")
    if not eligible:
        print("  none")
    for task in eligible:
        print(f"  {task['id']}: {task['title']}")
        if task.get("branch"):
            print(f"    branch: {task['branch']}")
        if task.get("acceptance"):
            print(f"    acceptance: {task['acceptance']}")
    print()

    print("baselines:")
    for name, base in manifest.get("baselines", {}).items():
        print(f"  {name}: {base.get('head')} ({base.get('branch')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
