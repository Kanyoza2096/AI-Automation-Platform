"""Read-only capability registry projection.

This module is a *projection*, not a registry store. It does not own a
capability list, it does not persist anything and it has no execution path.
Each call derives a fresh inventory from existing sources of truth:

* engine graph          -> ``core.engine_topology.CANONICAL_ENGINE_DEPENDENCIES``
* observed engines      -> ``services.director.analysis.ENGINE_REGISTRY``
* sector packs          -> ``plugins.industries.base.SectorPackManifest``
* director capabilities -> ``Director.capability_catalog()``
* action contracts      -> ``services.action_kernel.ActionKernel``

Truth is about *evidence freshness*, never about health: a capability whose
wiring is static is reported ``UNKNOWN``, and a sector whose metadata is
declared but never observed is reported ``UNAVAILABLE``. Static metadata is
never promoted to ``AVAILABLE`` and never treated as runtime health.

An extension/sector manifest that claims execution authority, or that is
missing required fields, is classified ``untrusted``/``malformed`` and is
excluded from anything that could look routable. Nothing here grants
permission, activates execution or trusts plugin code.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

from .command_center_truth import TRUTH_STATES

SCHEMA = "kdo.capability-registry.v1"
DEFAULT_MAX_AGE_SECONDS = 300

TRUST_TRUSTED = "trusted"
TRUST_UNTRUSTED = "untrusted"
TRUST_MALFORMED = "malformed"

_VERSION_RE = re.compile(r"^\d+\.\d+(\.\d+)?$")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.\-]*$")


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _parse(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def classify_freshness(
    observed_at: Any,
    *,
    now: datetime,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
    present: bool = True,
) -> tuple[str, int | None, str]:
    """Return ``(truth_state, age_seconds, reason)`` for one evidence source.

    ``AVAILABLE`` only when evidence is present, timestamped and fresh.
    ``STALE`` when present but older than the window. ``UNKNOWN`` when present
    but untimestamped. ``UNAVAILABLE`` when absent.
    """
    if not present:
        return "UNAVAILABLE", None, "no_observation"
    parsed = _parse(observed_at)
    if parsed is None:
        return "UNKNOWN", None, "observed_at_missing"
    age = max(0, int((now - parsed).total_seconds()))
    if age > max_age_seconds:
        return "STALE", age, "evidence_stale"
    return "AVAILABLE", age, "evidence_fresh"


def _validate_declaration(
    *,
    identifier: str,
    version: Any,
    owner: Any,
    dependencies: Any,
    claims_execution_authority: bool,
) -> tuple[str, list[str]]:
    """Validate a declared sector/extension manifest. Never trusts plugin code."""
    issues: list[str] = []
    if not isinstance(identifier, str) or not _ID_RE.match(identifier):
        issues.append("invalid_id")
    if not isinstance(version, str) or not _VERSION_RE.match(version.strip()):
        issues.append("invalid_version")
    if not isinstance(owner, str) or not owner.strip():
        issues.append("owner_missing")
    if dependencies is None:
        dependencies = ()
    if not isinstance(dependencies, (list, tuple)) or not all(
        isinstance(dep, str) and dep.strip() for dep in dependencies
    ):
        issues.append("dependencies_invalid")
    if claims_execution_authority:
        issues.append("declares_execution_authority")
    if "invalid_id" in issues or "invalid_version" in issues or "owner_missing" in issues or "dependencies_invalid" in issues:
        return TRUST_MALFORMED, issues
    if "declares_execution_authority" in issues:
        return TRUST_UNTRUSTED, issues
    return TRUST_TRUSTED, issues


def _health_of(observation: Any) -> str:
    status = getattr(observation, "status", None)
    if status is None:
        return "unknown"
    value = getattr(status, "value", status)
    return str(value).lower()


def _engine_entries(
    *,
    topology: Mapping[str, Sequence[str]] | None,
    engine_registry: Sequence[tuple],
    observations: Mapping[str, Any],
    now: datetime,
    max_age_seconds: int,
) -> dict[str, dict[str, Any]]:
    observed_names = {
        str(getattr(obs, "source", "") or name)
        for name, obs in (observations or {}).items()
    }
    entries: dict[str, dict[str, Any]] = {}

    def _add(name: str, dependencies: Sequence[str], declared_by: str) -> None:
        obs = observations.get(name) if isinstance(observations, Mapping) else None
        truth, age, reason = classify_freshness(
            getattr(obs, "timestamp", None) if obs is not None else None,
            now=now,
            max_age_seconds=max_age_seconds,
            present=obs is not None,
        )
        entries[name] = {
            "id": name,
            "kind": "engine",
            "declared_by": declared_by,
            "dependencies": list(dependencies or ()),
            "trust": TRUST_TRUSTED,
            "truth": truth,
            "age_seconds": age,
            "reason": reason,
            "health": _health_of(obs) if obs is not None else "unknown",
            "observed": name in observed_names,
            "issues": [],
        }

    if isinstance(topology, Mapping):
        for name, deps in topology.items():
            _add(str(name), tuple(deps or ()), "core.engine_topology")
    for row in engine_registry or ():
        try:
            _module, _attr, display_name, _sector = row
        except (TypeError, ValueError):
            continue
        _add(str(display_name), (), "services.director.analysis.ENGINE_REGISTRY")
    return entries


def _sector_entries(
    *,
    sector_manifests: Mapping[str, Any],
    observations: Mapping[str, Any],
    now: datetime,
    max_age_seconds: int,
) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for name, manifest in (sector_manifests or {}).items():
        identifier = str(getattr(manifest, "pack_id", "") or name)
        version = getattr(manifest, "version", None)
        owner = getattr(manifest, "owner", None) or getattr(manifest, "display_name", None) or name
        dependencies = getattr(manifest, "dependencies", ()) or ()
        claims = bool(
            getattr(manifest, "execution_authority", False)
            or str(getattr(manifest, "sector_pack_execution", "NONE")).upper() != "NONE"
        )
        trust, issues = _validate_declaration(
            identifier=identifier,
            version=version,
            owner=owner,
            dependencies=dependencies,
            claims_execution_authority=claims,
        )
        obs = observations.get(str(name))
        present = obs is not None
        truth, age, reason = classify_freshness(
            getattr(obs, "timestamp", None) if present else None,
            now=now,
            max_age_seconds=max_age_seconds,
            present=present,
        )
        if trust != TRUST_TRUSTED:
            # Untrusted/malformed declarations are never available.
            truth = "UNAVAILABLE"
            reason = "declaration_" + trust
        entries[identifier] = {
            "id": identifier,
            "kind": "sector",
            "declared_by": "plugins.industries.base.SectorPackManifest",
            "version": str(version) if version is not None else None,
            "owner": str(owner) if owner is not None else None,
            "dependencies": list(dependencies),
            "trust": trust,
            "truth": truth,
            "age_seconds": age,
            "reason": reason,
            "health": _health_of(obs) if present else "unknown",
            "observed": present,
            "issues": issues,
        }
    return entries


def _capability_entries(
    *,
    capability_catalog: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for name, item in (capability_catalog or {}).items():
        item = item or {}
        # Static wiring is not runtime health: capabilities are UNKNOWN unless
        # the catalog itself ever reports verified runtime dependencies.
        verified = bool(item.get("runtime_dependencies_verified"))
        truth = "AVAILABLE" if verified else "UNKNOWN"
        entries[str(name)] = {
            "id": str(name),
            "kind": "capability",
            "declared_by": "Director.capability_catalog",
            "governance_mode": item.get("governance_mode"),
            "execution_path": item.get("execution_path"),
            "execution_boundary": item.get("execution_boundary"),
            "handler_bound": bool(item.get("handler_bound")),
            "governed_handoff_bound": bool(item.get("governed_handoff_bound")),
            "action_kernel_handler_bound": bool(item.get("action_kernel_handler_bound")),
            "canonical_receipt_expected": bool(item.get("canonical_receipt_expected")),
            "trust": TRUST_TRUSTED,
            "truth": truth,
            "age_seconds": None,
            "reason": "runtime_verified" if verified else "static_wiring_only",
            "health": "unknown",
            "observed": False,
            "issues": list(item.get("issues") or ()),
        }
    return entries


def _action_entries(
    *,
    action_ids: Sequence[str],
    action_contract_lookup: Callable[[str], Mapping[str, Any] | None] | None,
) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for action in action_ids or ():
        contract = None
        if callable(action_contract_lookup):
            try:
                contract = action_contract_lookup(str(action))
            except Exception:  # pragma: no cover - lookup must never break the projection
                contract = None
        bound = isinstance(contract, Mapping)
        entries[str(action)] = {
            "id": str(action),
            "kind": "action",
            "declared_by": "services.action_kernel.ActionKernel",
            "execution_binding": "ACTION_KERNEL" if bound else "NOT_BOUND",
            "trust": TRUST_TRUSTED,
            "truth": "UNKNOWN",
            "age_seconds": None,
            "reason": "contract_declared" if bound else "contract_missing",
            "health": "unknown",
            "observed": False,
            "issues": [] if bound else ["not_bound"],
        }
    return entries


def _fingerprint(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_capability_registry(
    *,
    engine_topology: Mapping[str, Sequence[str]] | None = None,
    engine_registry: Sequence[tuple] = (),
    sector_manifests: Mapping[str, Any] | None = None,
    capability_catalog: Mapping[str, Mapping[str, Any]] | None = None,
    action_ids: Sequence[str] = (),
    action_contract_lookup: Callable[[str], Mapping[str, Any] | None] | None = None,
    observations: Mapping[str, Any] | None = None,
    now: Callable[[], datetime] | None = None,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Derive the read-only capability registry from existing sources."""
    clock = now or (lambda: datetime.now(timezone.utc))
    current = clock()
    observations = observations or {}

    engines = _engine_entries(
        topology=engine_topology,
        engine_registry=engine_registry,
        observations=observations,
        now=current,
        max_age_seconds=max_age_seconds,
    )
    sectors = _sector_entries(
        sector_manifests=sector_manifests or {},
        observations=observations,
        now=current,
        max_age_seconds=max_age_seconds,
    )
    capabilities = _capability_entries(capability_catalog=capability_catalog or {})
    actions = _action_entries(
        action_ids=action_ids, action_contract_lookup=action_contract_lookup
    )

    all_entries: dict[str, dict[str, dict[str, Any]]] = {
        "engines": engines,
        "sectors": sectors,
        "capabilities": capabilities,
        "actions": actions,
    }
    counts: dict[str, int] = {}
    truth_counts = {state: 0 for state in sorted(TRUTH_STATES)}
    trust_counts = {TRUST_TRUSTED: 0, TRUST_UNTRUSTED: 0, TRUST_MALFORMED: 0}
    for group, entries in all_entries.items():
        counts[group] = len(entries)
        for entry in entries.values():
            truth_counts[entry["truth"]] = truth_counts.get(entry["truth"], 0) + 1
            trust_counts[entry["trust"]] = trust_counts.get(entry["trust"], 0) + 1

    fingerprint_source = {
        group: {k: (v.get("truth"), v.get("trust"), v.get("health")) for k, v in entries.items()}
        for group, entries in all_entries.items()
    }

    return {
        "schema": SCHEMA,
        "generated_at": _iso(current),
        "max_age_seconds": int(max_age_seconds),
        "fingerprint": _fingerprint(fingerprint_source),
        "read_only": True,
        "execution_authority_granted": False,
        "can_execute": False,
        "counts": {
            **counts,
            "total": sum(counts.values()),
            "by_truth": truth_counts,
            "by_trust": trust_counts,
        },
        **all_entries,
    }


def diff_registries(previous: Mapping[str, Any] | None, current: Mapping[str, Any]) -> dict[str, Any]:
    """Compare two registry snapshots by id per group. Read-only."""
    result: dict[str, Any] = {
        "changed": bool(previous is None or previous.get("fingerprint") != current.get("fingerprint")),
        "added": {},
        "removed": {},
        "updated": {},
    }
    if previous is None:
        for group in ("engines", "sectors", "capabilities", "actions"):
            result["added"][group] = sorted((current.get(group) or {}).keys())
        return result
    for group in ("engines", "sectors", "capabilities", "actions"):
        prev = previous.get(group) or {}
        curr = current.get(group) or {}
        added = sorted(set(curr) - set(prev))
        removed = sorted(set(prev) - set(curr))
        updated = sorted(
            key
            for key in set(prev) & set(curr)
            if (prev[key].get("truth"), prev[key].get("trust"), prev[key].get("health"))
            != (curr[key].get("truth"), curr[key].get("trust"), curr[key].get("health"))
        )
        if added:
            result["added"][group] = added
        if removed:
            result["removed"][group] = removed
        if updated:
            result["updated"][group] = updated
    return result


__all__ = [
    "SCHEMA",
    "DEFAULT_MAX_AGE_SECONDS",
    "TRUST_TRUSTED",
    "TRUST_UNTRUSTED",
    "TRUST_MALFORMED",
    "build_capability_registry",
    "classify_freshness",
    "diff_registries",
]
