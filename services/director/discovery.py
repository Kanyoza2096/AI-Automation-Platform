"""Safe declarative capability discovery.

Discovery is not trust.  This module reads declarative JSON manifests from
conventional directories.  It never imports, calls or executes plugin,
extension or connector code.  A manifest found here is reported as
``unverified`` until an independent validation/trust process promotes it.

Manifest convention
-------------------
One JSON file per discovered item.  No central list has to be edited when a
new sector, engine, feature/capability, connector or action contract is added.

Scanned roots (relative to the repository root):

``plugins/industries/<pack>/sector_manifest.json``
    Sector pack metadata next to an existing ``plugin.py``.
``plugins/industries/<pack>/manifest.json``
    Same, when the manifest declares ``"kind": "sector"``.
``extensions/<name>/manifest.json``
    General extension manifest (``kind`` selects the group).
``extensions/<kind>/<name>/manifest.json``
    Kind-scoped variant of the same convention.
``services/connectors/manifests/<name>/manifest.json``
    Connector type metadata (never tenant connections or credentials).

Extra roots may be supplied programmatically or with the
``KDO_CAPABILITY_MANIFEST_ROOTS`` environment variable (``os.pathsep``
separated).

Manifest schema (``kdo.discovery.manifest.v1``)::

    {
      "schema": "kdo.discovery.manifest.v1",
      "kind": "sector|engine|feature|connector|action",
      "id": "lowercase.dotted.id",
      "version": "1.2.3",
      "owner": "team-or-principal",
      "display_name": "Human readable name",
      "dependencies": ["other-id"],
      "capabilities": ["capability-id"],
      "resources": ["resource"],
      "policies": ["policy-id"],
      "workflows": ["workflow-id"],
      "events": ["event.id"],
      "webhooks": ["/webhooks/path"],
      "external_actions": ["action.type"],
      "action_contract": {
        "risk_level": "low|medium|high|critical",
        "required_parameters": ["param"],
        "irreversible": false,
        "requires_approval": false
      },
      "execution_authority": false
    }

``owner`` is required for a well-formed declaration.  A display label is
never used as owner identity.  A manifest that claims execution authority is
reported as untrusted.  A connector manifest must not contain tenant
connections, credentials or a workspace identifier; that would turn a global
type declaration into tenant inventory.

Deliberate boundary
-------------------
Python entry-point metadata is not resolved here: resolving an entry point
imports the target module.  Packages that want discovery must publish one of
the declarative files above.  Metadata inferred by running plugin methods
(``get_manifest``, ``get_commands``, ``get_webhooks``) is likewise not read
from the reconciliation path.
"""
from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

MANIFEST_SCHEMA = "kdo.discovery.manifest.v1"
MANIFEST_KINDS = frozenset({"sector", "engine", "feature", "connector", "action"})
MANIFEST_FILENAMES = frozenset(
    {
        "manifest.json",
        "sector_manifest.json",
        "engine_manifest.json",
        "feature_manifest.json",
        "connector_manifest.json",
        "action_manifest.json",
    }
)
_SKIP_PARTS = frozenset(
    {"__pycache__", ".git", ".hg", ".svn", "node_modules", ".venv", "venv", ".mypy_cache"}
)
_CONNECTOR_FORBIDDEN_KEYS = frozenset(
    {
        "connections",
        "connection",
        "credentials",
        "credential",
        "secrets",
        "secret",
        "access_token",
        "refresh_token",
        "workspace_id",
        "tenant_connections",
    }
)
_SCAN_LIMITATION_PREFIXES = (
    "manifest_root_unreadable:",
    "manifest_directory_unreadable:",
    "manifest_entry_unreadable:",
    "manifest_unreadable:",
    "sector_package_root_unreadable:",
    "sector_package_unreadable:",
)


class ManifestError(ValueError):
    """A manifest file could not be read as declarative metadata."""


@dataclass(frozen=True)
class DiscoveryResult:
    """Read-only discovery output.  No code was imported or executed."""

    manifests: tuple[dict[str, Any], ...] = ()
    unverified_packages: tuple[dict[str, Any], ...] = ()
    limitations: tuple[str, ...] = ()
    scanned_roots: tuple[str, ...] = ()

    @property
    def scan_complete(self) -> bool:
        """False when a filesystem error made part of the inventory unreadable.

        An incomplete scan must never be reported as a clean, empty inventory.
        """
        return not any(
            item.startswith(_SCAN_LIMITATION_PREFIXES) for item in self.limitations
        )

    def by_kind(self) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {kind: [] for kind in MANIFEST_KINDS}
        for manifest in self.manifests:
            grouped.setdefault(str(manifest.get("kind")), []).append(manifest)
        return grouped

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": MANIFEST_SCHEMA,
            "scanned_roots": list(self.scanned_roots),
            "manifest_count": len(self.manifests),
            "unverified_package_count": len(self.unverified_packages),
            "limitations": list(self.limitations),
            "scan_complete": self.scan_complete,
            "read_only": True,
            "imports_executed": False,
        }


def repository_root() -> Path:
    """Return the repository root without importing project code."""
    return Path(__file__).resolve().parents[2]


def default_manifest_roots(repo_root: Path | None = None) -> tuple[Path, ...]:
    """Return the conventional manifest roots plus any environment overrides."""
    root = Path(repo_root) if repo_root is not None else repository_root()
    roots: list[Path] = [
        root / "plugins" / "industries",
        root / "extensions",
        root / "services" / "connectors" / "manifests",
    ]
    raw = (os.getenv("KDO_CAPABILITY_MANIFEST_ROOTS", "") or "").strip()
    if raw:
        for item in raw.split(os.pathsep):
            value = item.strip()
            if value:
                roots.append(Path(value).expanduser())
    # De-duplicate while preserving order. ``realpath`` canonicalises without
    # requiring the path to exist, so it never disguises an unreadable root as
    # missing; the guarded scan below reports that separately.
    seen: set[str] = set()
    unique: list[Path] = []
    for path in roots:
        key = os.path.realpath(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return tuple(unique)


def _stat_path(path: Path) -> os.stat_result | None:
    """Return ``os.stat(path)``, or ``None`` when the path is genuinely absent.

    ``Path.is_dir()``/``is_file()``/``exists()`` catch ``OSError`` and report
    ``False``, so an unreadable path looks like a clean miss.  Only
    ``FileNotFoundError`` and ``NotADirectoryError`` mean "absent / not
    applicable"; every other ``OSError`` propagates so callers can record an
    unreadable-path limitation instead of hiding it.
    """
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _entry_kind(entry: os.DirEntry[str]) -> str:
    """Classify a directory entry without hiding filesystem errors.

    Symlinked directories are never traversed: they can escape the configured
    root or form cycles.  Symlinked files keep their historical behaviour and
    are read as declarative JSON only.  An entry whose metadata cannot be read
    is reported as ``unreadable`` so the caller records a scan limitation.
    """
    try:
        if entry.is_symlink():
            if entry.is_dir(follow_symlinks=True):
                return "symlink_directory"
            if entry.is_file(follow_symlinks=True):
                return "file"
            return "other"
        if entry.is_dir(follow_symlinks=False):
            return "directory"
        if entry.is_file(follow_symlinks=False):
            return "file"
        return "other"
    except OSError:
        return "unreadable"


def _scan_directory(
    root: Path,
    files: list[Path],
    limitations: list[str],
) -> None:
    """Depth-first manifest scan with explicit error reporting.

    ``Path.rglob`` silently swallows ``OSError`` while walking, so an
    unreadable nested directory can vanish from the result and the scan still
    looks complete.  ``os.scandir`` is used directly here so permission and I/O
    failures become explicit limitations while readable siblings are retained.
    The traversal uses an explicit stack so a deeply nested tree cannot exhaust
    the interpreter recursion limit, and directory identities are tracked so a
    cycle cannot loop forever.
    """
    visited: set[tuple[int, int]] = set()
    pending: list[tuple[Path, str]] = [(root, "directory")]
    while pending:
        directory, kind = pending.pop()
        if kind == "unreadable":
            limitations.append(f"manifest_entry_unreadable:{directory}")
            continue
        if kind == "file":
            files.append(directory)
            continue
        if kind != "directory":
            continue

        try:
            directory_stat = os.stat(directory)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            limitations.append(f"manifest_directory_unreadable:{directory}")
            continue
        if not stat.S_ISDIR(directory_stat.st_mode):
            continue
        identity = (directory_stat.st_dev, directory_stat.st_ino)
        if identity in visited:
            continue
        visited.add(identity)

        entries: list[tuple[str, str]] = []
        try:
            with os.scandir(directory) as iterator:
                for entry in iterator:
                    entries.append((entry.name, _entry_kind(entry)))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            limitations.append(f"manifest_directory_unreadable:{directory}")
            continue
        entries.sort(key=lambda item: item[0])

        # Push in reverse so the stack pops names in deterministic sorted order.
        for name, entry_kind in reversed(entries):
            if name in _SKIP_PARTS:
                continue
            child = directory / name
            if entry_kind == "directory":
                pending.append((child, "directory"))
            elif entry_kind == "file" and name in MANIFEST_FILENAMES:
                pending.append((child, "file"))
            elif entry_kind == "unreadable":
                pending.append((child, "unreadable"))


def _iter_manifest_files(root: Path) -> tuple[tuple[Path, ...], tuple[str, ...]]:
    """Return manifest files below ``root`` plus traversal limitations.

    A genuinely absent or non-directory root yields nothing without a
    limitation.  An unreadable root raises ``OSError`` so the caller can report
    it as ``manifest_root_unreadable``.  Unreadable nested subtrees are
    returned as limitations instead of aborting the whole scan.  A root that is
    itself a symlink is scanned because it was explicitly configured; symlinked
    directories below it are never traversed.
    """
    root_stat = _stat_path(root)
    if root_stat is None:
        return (), ()
    if stat.S_ISREG(root_stat.st_mode):
        return (root,), ()
    if not stat.S_ISDIR(root_stat.st_mode):
        return (), ()
    files: list[Path] = []
    limitations: list[str] = []
    _scan_directory(root, files, limitations)
    return tuple(files), tuple(limitations)


def _normalise_manifest(path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = dict(payload)
    record["source"] = str(path)
    issues: list[str] = []

    schema = record.get("schema")
    if schema is not None and str(schema) != MANIFEST_SCHEMA:
        issues.append("unsupported_manifest_schema")

    kind = str(record.get("kind") or "").strip().lower()
    if not kind:
        # A ``<kind>_manifest.json`` filename declares the kind; a plain
        # ``manifest.json`` must declare it explicitly.
        for candidate in MANIFEST_KINDS:
            if path.name == f"{candidate}_manifest.json":
                kind = candidate
                break
    if kind not in MANIFEST_KINDS:
        issues.append("invalid_manifest_kind")
    record["kind"] = kind

    identifier = record.get("id")
    if not isinstance(identifier, str) or not identifier.strip():
        issues.append("invalid_id")
    else:
        record["id"] = identifier.strip()

    if kind == "connector":
        forbidden = sorted(_CONNECTOR_FORBIDDEN_KEYS.intersection(record))
        if forbidden:
            issues.extend(f"tenant_inventory_not_allowed:{key}" for key in forbidden)

    record["_issues"] = issues
    record["_discovered"] = True
    return record


def read_manifest(path: Path | str) -> dict[str, Any]:
    """Read one declarative manifest without executing any code."""
    manifest_path = Path(path)
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ManifestError(f"manifest_unreadable:{manifest_path}") from exc
    try:
        payload = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ManifestError(f"manifest_invalid_json:{manifest_path}") from exc
    if not isinstance(payload, Mapping):
        raise ManifestError(f"manifest_not_object:{manifest_path}")
    return _normalise_manifest(manifest_path, payload)


def _unverified_sector_packages(
    industries_root: Path,
    discovered_sources: set[str],
) -> tuple[tuple[dict[str, Any], ...], tuple[str, ...]]:
    """Report plugin packages that exist but have no declarative manifest.

    Directory and file listing is safe: no plugin module is imported. Filesystem
    errors are returned as limitations rather than swallowed, so a partial scan
    can never be mistaken for a clean, empty inventory.
    """
    try:
        root_stat = _stat_path(industries_root)
    except OSError:
        return (), (f"sector_package_root_unreadable:{industries_root}",)
    if root_stat is None or not stat.S_ISDIR(root_stat.st_mode):
        return (), ()
    packages: list[dict[str, Any]] = []
    limitations: list[str] = []
    try:
        children = sorted(industries_root.iterdir())
    except OSError:
        return (), (f"sector_package_root_unreadable:{industries_root}",)
    for child in children:
        try:
            child_stat = _stat_path(child)
            if child_stat is None or not stat.S_ISDIR(child_stat.st_mode):
                continue
            if child.name.startswith("_") or child.name in _SKIP_PARTS:
                continue
            plugin_file = child / "plugin.py"
            plugin_stat = _stat_path(plugin_file)
            if plugin_stat is None or not stat.S_ISREG(plugin_stat.st_mode):
                continue
            manifest_files = [
                child / "sector_manifest.json",
                child / "manifest.json",
                child / "plugin_manifest.json",
            ]
            has_manifest_file = False
            for manifest_file in manifest_files:
                if _stat_path(manifest_file) is not None:
                    has_manifest_file = True
                    break
        except OSError:
            limitations.append(f"sector_package_unreadable:{child}")
            continue
        has_discovered_manifest = any(
            Path(source).parent == child for source in discovered_sources
        )
        if has_manifest_file and has_discovered_manifest:
            continue
        if has_manifest_file:
            reason, issues = "manifest_unreadable", ["manifest_unreadable"]
        else:
            reason, issues = "manifest_missing", ["manifest_missing"]
        packages.append(
            {
                "kind": "sector",
                "id": child.name,
                "owner": None,
                "version": None,
                "source": str(plugin_file),
                "reason": reason,
                "_discovered": True,
                "_issues": issues,
            }
        )
    return tuple(packages), tuple(limitations)


def discover_manifests(
    roots: Sequence[Path | str] | None = None,
    *,
    repo_root: Path | str | None = None,
) -> DiscoveryResult:
    """Discover declarative manifests from safe filesystem sources.

    This function performs filesystem reads only.  It deliberately does not
    import plugin packages, call ``get_manifest()`` or invoke any callable.
    """
    root = Path(repo_root) if repo_root is not None else repository_root()
    if roots is None:
        scan_roots = default_manifest_roots(root)
    elif isinstance(roots, (str, Path)):
        scan_roots = (Path(roots),)
    else:
        scan_roots = tuple(Path(item) for item in roots)

    manifests: list[dict[str, Any]] = []
    limitations: list[str] = []
    scanned: list[str] = []
    seen_ids: set[tuple[str, str]] = set()

    for scan_root in scan_roots:
        scanned.append(str(scan_root))
        # ``Path.exists()`` swallows OSError and returns False, which would hide
        # an unreadable root as a clean skip. Stat directly so a permission or
        # I/O error is reported as an incomplete scan instead.
        try:
            root_stat = _stat_path(scan_root)
        except OSError:
            limitations.append(f"manifest_root_unreadable:{scan_root}")
            continue
        if root_stat is None:
            continue
        try:
            manifest_files, traversal_limitations = _iter_manifest_files(scan_root)
        except OSError:
            limitations.append(f"manifest_root_unreadable:{scan_root}")
            continue
        limitations.extend(traversal_limitations)
        for path in manifest_files:
            try:
                record = read_manifest(path)
            except ManifestError as exc:
                limitations.append(str(exc))
                continue
            if record.get("kind") not in MANIFEST_KINDS:
                limitations.append(f"invalid_manifest_kind:{path}")
                continue
            key = (str(record.get("kind")), str(record.get("id")))
            if key in seen_ids:
                limitations.append(f"duplicate_manifest:{key[0]}:{key[1]}:{path}")
                continue
            seen_ids.add(key)
            manifests.append(record)

    industries_root = root / "plugins" / "industries"
    unverified, sector_limitations = _unverified_sector_packages(
        industries_root, {str(manifest.get("source", "")) for manifest in manifests}
    )
    limitations.extend(sector_limitations)
    for package in unverified:
        key = ("sector", str(package.get("id")))
        if key in seen_ids:
            continue
        seen_ids.add(key)
        manifests.append(dict(package))

    return DiscoveryResult(
        manifests=tuple(manifests),
        unverified_packages=unverified,
        limitations=tuple(limitations),
        scanned_roots=tuple(scanned),
    )


__all__ = [
    "DiscoveryResult",
    "MANIFEST_KINDS",
    "MANIFEST_SCHEMA",
    "ManifestError",
    "default_manifest_roots",
    "discover_manifests",
    "read_manifest",
    "repository_root",
]
