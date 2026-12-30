"""Static import-reachability audit.

Retirement decisions in this repository kept failing on one question: is this
module actually reachable? Answering it by grepping for top-level ``import``
statements under-reports usage, because the publishing fallbacks and the
container resolvers import their dependencies *inside functions*.

This tool resolves every import in the repository, including nested ones, and
reports what each entrypoint can reach. It is a static analysis: it cannot see
code that is only reached by name at runtime (``main.py`` mounts routers from
string literals, which is why those literals are collected as entrypoints).

Usage::

    python scripts/audit_import_reachability.py                 # summary
    python scripts/audit_import_reachability.py --explain NAME  # why is it reachable
    python scripts/audit_import_reachability.py --json          # machine readable
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent

EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "tests",
    "docs",
    "migrations",
    "deploy",
    "templates",
    "static",
    "plugins",
}

# Processes and modules that a real deployment starts. Keep in sync with the
# Procfile and with services/scheduler_registry.py.
STATIC_ENTRYPOINTS: Tuple[str, ...] = (
    "main",
    "lifecycle",
    "gunicorn_config",
    "service_container",
    "services.kdo_process_launcher",
    "workers.automation_worker",
    "workers.runtime",
    "workers.scheduler_worker",
    "workers.brain",
    "workers.task_queue",
)


@dataclass(frozen=True)
class Module:
    name: str
    path: Path
    is_package: bool
    imports: Tuple[str, ...] = ()


def _module_name(root: Path, path: Path) -> Optional[str]:
    try:
        rel = path.relative_to(root)
    except ValueError:
        return None
    parts = list(rel.parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][: -len(".py")]
    if not parts:
        return None
    return ".".join(parts)


def _iter_source_files(root: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in EXCLUDED_DIRS and not d.startswith(".")
        )
        for filename in sorted(filenames):
            if filename.endswith(".py"):
                yield Path(dirpath) / filename


def _resolve_relative(module_name: str, is_package: bool, level: int, node: ast.ImportFrom) -> Optional[str]:
    """Turn ``from ..x import y`` into an absolute module name."""
    if level == 0:
        return node.module

    base = module_name.split(".")
    if not is_package:
        base = base[:-1]
    # level 1 means "the package this module lives in"
    drop = level - 1
    if drop > len(base):
        return None
    if drop:
        base = base[: len(base) - drop]
    prefix = ".".join(base)
    if node.module:
        return f"{prefix}.{node.module}" if prefix else node.module
    return prefix or None


def _collect_imports(tree: ast.AST, module_name: str, is_package: bool) -> Tuple[str, ...]:
    """Every import in the file, including imports nested inside functions.

    Nested imports are the reason this tool exists: ``services/image_engine.py`` and
    ``services/content_engine.py`` both import the card renderer inside a
    function body, so a top-level-only scan reports zero importers.
    """
    found: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_relative(module_name, is_package, node.level, node)
            if not base:
                continue
            found.append(base)
            for alias in node.names:
                if alias.name == "*":
                    continue
                found.append(f"{base}.{alias.name}")
    return tuple(found)


def build_graph(root: Path = REPO_ROOT) -> Dict[str, Module]:
    modules: Dict[str, Module] = {}
    for path in _iter_source_files(root):
        name = _module_name(root, path)
        if not name:
            continue
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=str(path))
        except (SyntaxError, OSError):
            continue
        modules[name] = Module(
            name=name,
            path=path,
            is_package=path.name == "__init__.py",
            imports=_collect_imports(tree, name, path.name == "__init__.py"),
        )
    return modules


def _dynamic_entrypoint_strings(root: Path) -> Set[str]:
    """Module paths that only appear as string literals (the router mount table)."""
    found: Set[str] = set()
    main_py = root / "main.py"
    if not main_py.exists():
        return found
    try:
        tree = ast.parse(main_py.read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, OSError):
        return found
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            if "." in value and " " not in value and "/" not in value:
                found.add(value)
    return found


def _resolve_edge(name: str, modules: Dict[str, Module]) -> Optional[str]:
    """Map a written import to the deepest module that actually exists."""
    if name in modules:
        return name
    parts = name.split(".")
    while len(parts) > 1:
        parts.pop()
        candidate = ".".join(parts)
        if candidate in modules:
            return candidate
    return None


def entrypoints(modules: Dict[str, Module], root: Path = REPO_ROOT) -> List[str]:
    declared = [name for name in STATIC_ENTRYPOINTS if name in modules]
    dynamic = sorted(
        name for name in _dynamic_entrypoint_strings(root) if name in modules
    )
    seen: Set[str] = set()
    ordered: List[str] = []
    for name in declared + dynamic:
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def reachable_from(modules: Dict[str, Module], roots: Sequence[str]) -> Tuple[Set[str], Dict[str, Optional[str]]]:
    """Breadth-first closure. Returns (reachable set, parent map for path tracing)."""
    parent: Dict[str, Optional[str]] = {root: None for root in roots if root in modules}
    queue = deque(parent.keys())
    while queue:
        current = queue.popleft()
        module = modules[current]
        for written in module.imports:
            target = _resolve_edge(written, modules)
            if target is None or target in parent:
                continue
            parent[target] = current
            queue.append(target)
    return set(parent), parent


def path_to(module: str, parent: Dict[str, Optional[str]]) -> Optional[List[str]]:
    if module not in parent:
        return None
    chain: List[str] = []
    cursor: Optional[str] = module
    while cursor is not None:
        chain.append(cursor)
        cursor = parent[cursor]
    return list(reversed(chain))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--explain", action="append", default=[], help="module to trace")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument("--root", default=str(REPO_ROOT))
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    modules = build_graph(root)
    roots = entrypoints(modules, root)
    reachable, parent = reachable_from(modules, roots)

    # Package shims are imported implicitly; counting them proves nothing.
    non_package = {n for n, m in modules.items() if not m.is_package}
    unreachable = sorted(non_package - reachable)
    unreachable_lines = sum(
        len(modules[n].path.read_text(encoding="utf-8", errors="replace").splitlines())
        for n in unreachable
    )

    if args.json:
        payload = {
            "root": str(root),
            "modules": len(modules),
            "entrypoints": roots,
            "reachable": len(reachable),
            "unreachable_count": len(unreachable),
            "unreachable_lines": unreachable_lines,
            "unreachable": unreachable,
            "paths": {name: path_to(name, parent) for name in args.explain},
        }
        print(json.dumps(payload, indent=2))
        return 0

    print(f"modules parsed        : {len(modules)}")
    print(f"entrypoints           : {len(roots)}")
    print(f"reachable             : {len(reachable)}")
    print(f"unreachable (non-pkg) : {len(unreachable)} ({unreachable_lines} lines)")
    for name in args.explain:
        if name not in modules:
            # A retired module is not "unreachable"; it is absent, and saying so
            # keeps a deletion from reading like a live-but-orphaned module.
            print(f"\n{name}: NOT IN THE MODULE GRAPH (absent or retired)")
            continue
        chain = path_to(name, parent)
        if chain is None:
            print(f"\n{name}: UNREACHABLE from every entrypoint")
        else:
            print(f"\n{name}: reachable in {len(chain) - 1} edge(s)")
            for index, step in enumerate(chain):
                print(f"  {'  ' * index}{step}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
