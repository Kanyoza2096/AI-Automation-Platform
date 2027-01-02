#!/usr/bin/env python3
"""Ratchet static analysis onto files a change actually touches.

Why a ratchet and not a repo-wide gate: this codebase is 2,229 Python files with
2,8xx broad ``except Exception`` clauses and ~66% return annotation coverage. A
repo-wide gate fails on day one, gets an allowlist, and then the allowlist rots.
A changed-file ratchet has the opposite property - it is green on day one and
every new line is held to the standard.

Usage:
    python scripts/quality_gate.py                  # changed vs origin/staging
    python scripts/quality_gate.py --base HEAD~1
    python scripts/quality_gate.py --staged         # only staged changes
    python scripts/quality_gate.py --all            # report-only, whole repo
    python scripts/quality_gate.py --json out.json

Exit codes:
    0  no new violations in changed files (or the tools are not installed)
    1  new violations found
    2  bad invocation

A missing tool is a skip, not a failure: the gate must never block a developer
whose environment lacks ruff or mypy. CI installs them; local runs may not.
"""
from __future__ import annotations

import re

import argparse
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BASELINE_PATH = REPO_ROOT / ".quality-gate-baseline.json"
DEFAULT_BASE = "origin/staging"
# Vendored, generated and migration trees are not Python source we own.
SKIP_PREFIXES = (
    "migrations/",
    "node_modules/",
    "venv/",
    ".venv/",
    "__pycache__/",
)


@dataclass
class ToolResult:
    tool: str
    status: str  # "ok" | "violations" | "skipped"
    detail: str = ""
    violations: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "tool": self.tool,
            "status": self.status,
            "detail": self.detail,
            "violations": self.violations,
        }


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def changed_python_files(base: str, staged_only: bool) -> list[str]:
    """Modified and added ``.py`` files, relative to the repository root.

    The set is the union of what the branch added on top of ``base`` and what is
    still uncommitted, because "files this change touches" includes work in
    progress. A shallow clone or missing remote ref degrades to uncommitted only.
    """
    raw_parts: list[str] = []
    if staged_only:
        raw_parts.append(_git("diff", "--cached", "--name-only", "--diff-filter=ACMR"))
    else:
        try:
            raw_parts.append(_git("diff", "--name-only", "--diff-filter=ACMR", f"{base}...HEAD"))
        except subprocess.CalledProcessError:
            pass
        raw_parts.append(_git("diff", "--name-only", "--diff-filter=ACMR", "HEAD"))
        # A brand-new file is untracked, so `git diff` never reports it. Without
        # this a new module could carry any number of violations and pass.
        raw_parts.append(_git("ls-files", "--others", "--exclude-standard"))
    files = []
    for part in raw_parts:
        for line in part.splitlines():
            name = line.strip()
            if not name.endswith(".py"):
                continue
            if name.startswith(SKIP_PREFIXES):
                continue
            if (REPO_ROOT / name).is_file():
                files.append(name)
    return sorted(set(files))


def all_python_files() -> list[str]:
    return sorted(
        str(path.relative_to(REPO_ROOT))
        for path in REPO_ROOT.rglob("*.py")
        if not str(path.relative_to(REPO_ROOT)).startswith(SKIP_PREFIXES)
    )


def _resolve(tool: str) -> list[str] | None:
    """Command prefix for a tool, preferring the console script.

    Falls back to ``python -m <tool>`` because pip often installs into a user bin
    directory that is not on PATH inside containers and CI images.
    """
    if shutil.which(tool):
        return [tool]
    try:
        subprocess.run(
            [sys.executable, "-m", tool, "--version"],
            capture_output=True,
            check=True,
        )
    except (subprocess.CalledProcessError, OSError):
        return None
    return [sys.executable, "-m", tool]


RUFF_FINDING = re.compile(r"^.+?:\d+:\d+: [A-Z]+[0-9]+ ")
MYPY_FINDING = re.compile(r"^.+?:\d+: error: ")


def run_ruff(files: list[str]) -> ToolResult:
    command = _resolve("ruff")
    if command is None:
        return ToolResult("ruff", "skipped", "ruff not installed")
    if not files:
        return ToolResult("ruff", "ok", "no changed Python files")
    proc = subprocess.run(
        [*command, "check", "--no-cache", "--output-format=concise", *files],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    # ruff appends "Found N errors." and a "--fix" hint. Counting those as
    # findings would make the numbers meaningless and inflate the baseline.
    lines = [line for line in proc.stdout.splitlines() if RUFF_FINDING.match(line)]
    if proc.returncode == 0:
        return ToolResult("ruff", "ok", f"{len(files)} file(s) clean")
    return ToolResult(
        "ruff",
        "violations",
        f"{len(lines)} finding(s) in {len(files)} file(s)",
        violations=lines,
    )


def run_mypy(files: list[str]) -> ToolResult:
    command = _resolve("mypy")
    if command is None:
        return ToolResult("mypy", "skipped", "mypy not installed")
    if not files:
        return ToolResult("mypy", "ok", "no changed Python files")
    # --follow-imports=skip keeps the check to the changed file. Without it, one
    # changed file pulls in its whole import graph and reports legacy errors the
    # author did not touch.
    proc = subprocess.run(
        [*command, "--follow-imports=skip", "--no-incremental", "--show-error-codes", *files],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    lines = [
        line
        for line in (proc.stdout + proc.stderr).splitlines()
        if MYPY_FINDING.match(line)
    ]
    if proc.returncode == 0:
        return ToolResult("mypy", "ok", f"{len(files)} file(s) clean")
    return ToolResult(
        "mypy",
        "violations",
        f"{len(lines)} finding(s) in {len(files)} file(s)",
        violations=lines,
    )


def _file_of(line: str) -> str:
    return line.split(":", 1)[0].strip()


def _counts_by_file(violations: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in violations:
        name = _file_of(line)
        counts[name] = counts.get(name, 0) + 1
    return counts


def _load_baseline() -> dict[str, int]:
    if not BASELINE_PATH.is_file():
        return {}
    try:
        data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    return {str(key): int(value) for key, value in data.items() if isinstance(value, int)}


def _apply_baseline(violations: list[str], allowed: dict[str, int]) -> tuple[list[str], int]:
    """Absorb up to the baselined count per file; everything beyond is new.

    This is the ratchet. A file with 200 legacy findings and a baseline of 200
    passes; the 201st fails. A file with no baseline entry must be clean.
    """
    remaining = dict(allowed)
    new_findings: list[str] = []
    absorbed = 0
    for line in violations:
        name = _file_of(line)
        if remaining.get(name, 0) > 0:
            remaining[name] -= 1
            absorbed += 1
            continue
        new_findings.append(line)
    return new_findings, absorbed


def _print(result: ToolResult) -> None:
    icon = {"ok": "ok  ", "violations": "FAIL", "skipped": "skip"}[result.status]
    print(f"[{icon}] {result.tool}: {result.detail}")
    for line in result.violations[:40]:
        print(f"       {line}")
    if len(result.violations) > 40:
        print(f"       ... {len(result.violations) - 40} more")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=DEFAULT_BASE, help="git ref to diff against")
    parser.add_argument("--staged", action="store_true", help="only staged changes")
    parser.add_argument("--all", action="store_true", help="whole repo, report-only")
    parser.add_argument("--json", metavar="PATH", help="write machine-readable results")
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="record current per-file finding counts as the new baseline",
    )
    args = parser.parse_args(argv)

    files = all_python_files() if args.all else changed_python_files(args.base, args.staged)
    scope = f"whole repo ({len(files)} files)" if args.all else f"{len(files)} changed file(s)"
    print(f"quality gate: {scope}")

    results = [run_ruff(files), run_mypy(files)]

    if args.write_baseline:
        baseline = _load_baseline()
        for result in results:
            for name, count in _counts_by_file(result.violations).items():
                baseline[f"{result.tool}:{name}"] = count
        BASELINE_PATH.write_text(json.dumps(baseline, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"baseline written: {len(baseline)} file/tool entries -> {BASELINE_PATH.name}")
        for result in results:
            _print(result)
        return 0

    baseline = _load_baseline()
    regressions: list[str] = []
    for result in results:
        allowed = {
            name: count
            for (tool, name), count in (
                (key.split(":", 1), value) for key, value in baseline.items() if ":" in key
            )
            if tool == result.tool
        }
        new_findings, absorbed = _apply_baseline(result.violations, allowed)
        result.violations = new_findings
        regressions.extend(new_findings)
        if result.status == "violations":
            if new_findings:
                result.detail = f"{len(new_findings)} new finding(s), {absorbed} baselined"
            else:
                result.status = "ok"
                result.detail = f"no regression ({absorbed} baselined)"

    for result in results:
        _print(result)

    if args.json:
        Path(args.json).write_text(
            json.dumps(
                {
                    "scope": "all" if args.all else "changed",
                    "base": None if args.all else args.base,
                    "file_count": len(files),
                    "results": [result.as_dict() for result in results],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    if args.all:
        # Report-only: the whole-repo numbers exist to show the burn-down, not to
        # block. Exit 0 so a scheduled job can record them.
        return 0

    if regressions:
        print(
            f"\n{len(regressions)} new finding(s) in changed files.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
