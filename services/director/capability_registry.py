"""Read-only capability registry projection.

This module is a *projection*, not a registry store. It does not own a
capability list, it does not persist anything and it has no execution path.
Each call derives a fresh inventory from existing canonical sources plus safe
declarative manifests:

* engine graph          -> ``core.engine_topology.CANONICAL_ENGINE_DEPENDENCIES``
* engine capabilities   -> ``core.engine_topology.CANONICAL_ENGINE_CAPABILITIES``
* observed engines      -> ``services.director.analysis.ENGINE_REGISTRY``
* sector packs          -> already-materialised ``SectorPackManifest`` objects
* director capabilities -> ``Director.capability_catalog()``
* connector types       -> ``services.vnext_connector_fabric_read_model``
* action contracts      -> ``services.action_kernel.ActionKernel``
* declarative manifests -> ``services.director.discovery`` (no code execution)

Truth is about *evidence freshness*, never about health: a capability whose
wiring is static is reported ``UNKNOWN``, and a sector whose metadata is
declared but never observed is reported ``UNAVAILABLE``. Static metadata is
never promoted to ``AVAILABLE`` and never treated as runtime health.

An extension/sector manifest that claims execution authority, that is missing
required fields, or that is only *discovered* (not validated) is classified
``untrusted``/``malformed``/``unverified`` and is excluded from anything that
could look routable. Nothing here grants permission, activates a connector,
executes plugin code or imports plugin modules.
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
TRUST_UNVERIFIED = "unverified"
TRUST_UNTRUSTED = "untrusted"
TRUST_MALFORMED = "malformed"
TRUST_LEVELS = (TRUST_TRUSTED, TRUST_UNVERIFIED, TRUST_UNTRUSTED, TRUST_MALFORMED)

GROUPS = ("engines", "sectors", "capabilities", "connectors", "actions")

_VERSION_RE = re.compile(r"^\d+\.\d+(\.\d+)?$")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.\-]*$")
_HARD_ISSUES = frozenset(
    {
        "invalid_id",
        "invalid_version",
        "owner_missing",
        "dependencies_invalid",
        "invalid_manifest_kind",
        "unsupported_manifest_schema",
    }
)
_VOLATILE_ENTRY_FIELDS = frozenset({"age_seconds"})

_NOT_DISCOVERABLE = (
    "tenant connector connections, credentials and provider state require a declared connector manifest or a supported lifecycle provider",
    "runtime health for an item that has never been observed remains UNKNOWN/UNAVAILABLE",
    "feature metadata that is neither in a canonical catalog nor in a declarative manifest",
    "webhooks or capabilities inferred only by running plugin methods are not discovered; declare them statically or in a manifest",
    "Python entry-point targets are not resolved because resolving one imports code; publish a declarative manifest instead",
)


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


def _field(manifest: Any, key: str, default: Any = None) -> Any:
    if isinstance(manifest, Mapping):
        return manifest.get(key, default)
    return getattr(manifest, key, default)


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    try:
        return [str(item) for item in value]
    except TypeError:
        return []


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
    if any(issue in _HARD_ISSUES for issue in issues):
        return TRUST_MALFORMED, issues
    if "declares_execution_authority" in issues:
        return TRUST_UNTRUSTED, issues
    return TRUST_TRUSTED, issues


def _declaration_trust(
    *,
    identifier: str,
    version: Any,
    owner: Any,
    dependencies: Any,
    claims_execution_authority: bool,
    discovered: bool = False,
    extra_issues: Sequence[str] = (),
) -> tuple[str, list[str]]:
    trust, issues = _validate_declaration(
        identifier=identifier,
        version=version,
        owner=owner,
        dependencies=dependencies,
        claims_execution_authority=claims_execution_authority,
    )
    issues = list(extra_issues) + issues
    if any(
        issue in _HARD_ISSUES or issue.startswith("tenant_inventory_not_allowed")
        for issue in extra_issues
    ):
        return TRUST_MALFORMED, issues
    if claims_execution_authority or "declares_execution_authority" in issues:
        return TRUST_UNTRUSTED, issues
    if trust == TRUST_MALFORMED:
        return TRUST_MALFORMED, issues
    if discovered:
        return TRUST_UNVERIFIED, issues
    return TRUST_TRUSTED, issues


def _claims_execution_authority(manifest: Any) -> bool:
    if bool(_field(manifest, "execution_authority", False)):
        return True
    return str(_field(manifest, "sector_pack_execution", "NONE") or "NONE").upper() != "NONE"


def _declared_manifest_payload(manifest: Any) -> dict[str, Any]:
    """Stable metadata from a declarative manifest attached to a trusted entry.

    Keeping this on the trusted entry means a manifest version/owner/
    dependency/capability/action-contract update changes the fingerprint even
    when the item's trust/truth/health status is unchanged.
    """
    payload = {
        "version": _field(manifest, "version"),
        "owner": _field(manifest, "owner"),
        "dependencies": _as_list(_field(manifest, "dependencies", ())),
        "source": _field(manifest, "source"),
        "action_contract": _field(manifest, "action_contract"),
    }
    payload.update(_manifest_metadata(manifest))
    return payload


def _attach_declared_manifest(entry: dict[str, Any], manifest: Any) -> None:
    entry["declared_manifest"] = _declared_manifest_payload(manifest)
    entry["manifest_declared"] = True


def _collision_conflict(kind: str, identifier: str, manifest_trust: str) -> str:
    return f"manifest_id_collision:{kind}:{identifier}:{manifest_trust}"


def _attach_colliding_manifest(
    entry: dict[str, Any],
    manifest: Any,
    *,
    kind: str,
) -> list[str]:
    """Validate a discovered manifest before attaching it to a canonical entry.

    A canonical entry is trusted because of its canonical source, not because of
    an untrusted declarative file that happens to reuse the same id. The
    canonical trust is preserved as ``canonical_trust`` and the manifest's own
    independently computed trust is reported as ``manifest_trust``. Untrusted or
    malformed metadata cannot elevate the entry; the collision is surfaced as an
    explicit conflict instead of being silently merged into the trusted entry.
    """
    extra = [str(item) for item in (_field(manifest, "_issues", ()) or ())]
    manifest_trust, issues = _declaration_trust(
        identifier=str(_field(manifest, "id", "") or ""),
        version=_field(manifest, "version"),
        owner=_field(manifest, "owner"),
        dependencies=_field(manifest, "dependencies", ()),
        claims_execution_authority=_claims_execution_authority(manifest),
        discovered=True,
        extra_issues=extra,
    )
    if "canonical_trust" not in entry:
        entry["canonical_trust"] = entry.get("trust")
    conflict = manifest_trust in (TRUST_UNTRUSTED, TRUST_MALFORMED)
    entry["manifest_trust"] = manifest_trust
    entry["manifest_issues"] = list(issues)
    entry["conflict"] = bool(entry.get("conflict")) or conflict
    entry["collision"] = {
        "kind": kind,
        "id": entry.get("id"),
        "canonical_trust": entry.get("canonical_trust"),
        "manifest_trust": manifest_trust,
        "conflict": conflict,
    }
    # Attach stable metadata so a metadata-only manifest update still changes
    # the fingerprint. The entry's ``trust`` stays canonical.
    _attach_declared_manifest(entry, manifest)
    if conflict:
        return [_collision_conflict(kind, str(entry.get("id", "")), manifest_trust)]
    return []


def _manifest_metadata(manifest: Any) -> dict[str, Any]:
    return {
        "display_name": _field(manifest, "display_name"),
        "capabilities": _as_list(_field(manifest, "capabilities", ())),
        "resources": _as_list(_field(manifest, "resources", ())),
        "policies": _as_list(_field(manifest, "policies", ())),
        "workflows": _as_list(_field(manifest, "workflows", ())),
        "events": _as_list(_field(manifest, "events", ())),
        "webhooks": _as_list(_field(manifest, "webhooks", ())),
        "external_actions": _as_list(_field(manifest, "external_actions", ())),
    }


def _health_of(observation: Any) -> str:
    status = getattr(observation, "status", None)
    if status is None:
        return "unknown"
    value = getattr(status, "value", status)
    return str(value).lower()


def _observation_for(
    observations: Mapping[str, Any] | None,
    name: str,
) -> Any:
    if not isinstance(observations, Mapping):
        return None
    observation = observations.get(name)
    if observation is not None:
        return observation
    for key, candidate in observations.items():
        source = str(getattr(candidate, "source", "") or key)
        if source == name:
            return candidate
    return None


def _engine_entry(
    *,
    name: str,
    dependencies: Sequence[str],
    declared_by: str,
    observations: Mapping[str, Any],
    now: datetime,
    max_age_seconds: int,
    trust: str = TRUST_TRUSTED,
    version: Any = None,
    owner: Any = None,
    source: str | None = None,
    issues: Sequence[str] = (),
) -> dict[str, Any]:
    obs = _observation_for(observations, name)
    truth, age, reason = classify_freshness(
        getattr(obs, "timestamp", None) if obs is not None else None,
        now=now,
        max_age_seconds=max_age_seconds,
        present=obs is not None,
    )
    if trust == TRUST_UNVERIFIED:
        truth, reason = "UNKNOWN", "declaration_unverified"
    elif trust != TRUST_TRUSTED:
        truth, reason = "UNAVAILABLE", "declaration_" + trust
    return {
        "id": name,
        "kind": "engine",
        "declared_by": declared_by,
        "version": str(version) if version is not None else None,
        "owner": str(owner) if owner is not None else None,
        "dependencies": list(dependencies or ()),
        "trust": trust,
        "truth": truth,
        "age_seconds": age,
        "reason": reason,
        "health": _health_of(obs) if obs is not None else "unknown",
        "observed": obs is not None,
        "source": source,
        "issues": list(issues),
    }


def _engine_entries(
    *,
    topology: Mapping[str, Sequence[str]] | None,
    engine_registry: Sequence[tuple],
    discovered: Sequence[Mapping[str, Any]],
    observations: Mapping[str, Any],
    now: datetime,
    max_age_seconds: int,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    entries: dict[str, dict[str, Any]] = {}
    conflicts: list[str] = []

    if isinstance(topology, Mapping):
        for name, deps in topology.items():
            entries[str(name)] = _engine_entry(
                name=str(name),
                dependencies=tuple(deps or ()),
                declared_by="core.engine_topology",
                observations=observations,
                now=now,
                max_age_seconds=max_age_seconds,
            )
    for row in engine_registry or ():
        try:
            _module, _attr, display_name, _sector = row
        except (TypeError, ValueError):
            continue
        name = str(display_name)
        if name in entries:
            continue
        entries[name] = _engine_entry(
            name=name,
            dependencies=(),
            declared_by="services.director.analysis.ENGINE_REGISTRY",
            observations=observations,
            now=now,
            max_age_seconds=max_age_seconds,
        )

    for manifest in discovered:
        identifier = str(_field(manifest, "id", "") or "")
        if not identifier:
            continue
        if identifier in entries:
            conflicts.extend(
                _attach_colliding_manifest(entries[identifier], manifest, kind="engine")
            )
            continue
        extra = [str(item) for item in (_field(manifest, "_issues", ()) or ())]
        trust, issues = _declaration_trust(
            identifier=identifier,
            version=_field(manifest, "version"),
            owner=_field(manifest, "owner"),
            dependencies=_field(manifest, "dependencies", ()),
            claims_execution_authority=_claims_execution_authority(manifest),
            discovered=True,
            extra_issues=extra,
        )
        entries[identifier] = _engine_entry(
            name=identifier,
            dependencies=_as_list(_field(manifest, "dependencies", ())),
            declared_by="declarative_manifest",
            observations=observations,
            now=now,
            max_age_seconds=max_age_seconds,
            trust=trust,
            version=_field(manifest, "version"),
            owner=_field(manifest, "owner"),
            source=str(_field(manifest, "source", "") or ""),
            issues=issues,
        )
        entries[identifier].update(_manifest_metadata(manifest))
    return entries, conflicts


def _sector_entries(
    *,
    sector_manifests: Mapping[str, Any],
    discovered: Sequence[Mapping[str, Any]],
    observations: Mapping[str, Any],
    now: datetime,
    max_age_seconds: int,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    entries: dict[str, dict[str, Any]] = {}
    conflicts: list[str] = []

    for name, manifest in (sector_manifests or {}).items():
        identifier = str(_field(manifest, "pack_id", "") or name)
        version = _field(manifest, "version")
        # Owner is explicit metadata only. A display label or registry key is
        # never used to manufacture an owner identity.
        owner = _field(manifest, "owner")
        dependencies = _field(manifest, "dependencies", ()) or ()
        trust, issues = _declaration_trust(
            identifier=identifier,
            version=version,
            owner=owner,
            dependencies=dependencies,
            claims_execution_authority=_claims_execution_authority(manifest),
            discovered=False,
        )
        obs = _observation_for(observations, str(name))
        truth, age, reason = classify_freshness(
            getattr(obs, "timestamp", None) if obs is not None else None,
            now=now,
            max_age_seconds=max_age_seconds,
            present=obs is not None,
        )
        if trust != TRUST_TRUSTED:
            truth = "UNAVAILABLE"
            reason = "declaration_" + trust
        entries[identifier] = {
            "id": identifier,
            "kind": "sector",
            "declared_by": "plugins.industries.base.SectorPackManifest",
            "version": str(version) if version is not None else None,
            "owner": str(owner) if owner is not None else None,
            "dependencies": _as_list(dependencies),
            "trust": trust,
            "truth": truth,
            "age_seconds": age,
            "reason": reason,
            "health": _health_of(obs) if obs is not None else "unknown",
            "observed": obs is not None,
            "source": None,
            "issues": issues,
            **_manifest_metadata(manifest),
        }

    for manifest in discovered:
        identifier = str(_field(manifest, "id", "") or "")
        if not identifier:
            continue
        extra = [str(item) for item in (_field(manifest, "_issues", ()) or ())]
        if identifier in entries:
            # A materialised trusted manifest already covers this package.
            # Attach the declaration so metadata-only manifest updates are
            # detected; a directory-only discovery record adds nothing.
            if "manifest_missing" not in extra:
                conflicts.extend(
                    _attach_colliding_manifest(entries[identifier], manifest, kind="sector")
                )
            continue
        if "manifest_missing" in extra:
            # A plugin package was found by directory scan, but no safe
            # declarative metadata exists. Report discovery without importing it.
            entries[identifier] = {
                "id": identifier,
                "kind": "sector",
                "declared_by": "declarative_manifest",
                "version": None,
                "owner": None,
                "dependencies": [],
                "trust": TRUST_UNVERIFIED,
                "truth": "UNKNOWN",
                "age_seconds": None,
                "reason": "manifest_missing",
                "health": "unknown",
                "observed": False,
                "source": str(_field(manifest, "source", "") or ""),
                "issues": ["manifest_missing"],
                **_manifest_metadata(manifest),
            }
            continue
        trust, issues = _declaration_trust(
            identifier=identifier,
            version=_field(manifest, "version"),
            owner=_field(manifest, "owner"),
            dependencies=_field(manifest, "dependencies", ()),
            claims_execution_authority=_claims_execution_authority(manifest),
            discovered=True,
            extra_issues=extra,
        )
        obs = _observation_for(observations, identifier)
        truth, age, reason = classify_freshness(
            getattr(obs, "timestamp", None) if obs is not None else None,
            now=now,
            max_age_seconds=max_age_seconds,
            present=obs is not None,
        )
        if trust == TRUST_UNVERIFIED:
            truth, reason = "UNKNOWN", "declaration_unverified"
        elif trust != TRUST_TRUSTED:
            truth, reason = "UNAVAILABLE", "declaration_" + trust
        entries[identifier] = {
            "id": identifier,
            "kind": "sector",
            "declared_by": "declarative_manifest",
            "version": str(_field(manifest, "version")) if _field(manifest, "version") is not None else None,
            "owner": str(_field(manifest, "owner")) if _field(manifest, "owner") is not None else None,
            "dependencies": _as_list(_field(manifest, "dependencies", ())),
            "trust": trust,
            "truth": truth,
            "age_seconds": age,
            "reason": reason,
            "health": _health_of(obs) if obs is not None else "unknown",
            "observed": obs is not None,
            "source": str(_field(manifest, "source", "") or ""),
            "issues": issues,
            **_manifest_metadata(manifest),
        }
    return entries, conflicts


def _capability_entries(
    *,
    capability_catalog: Mapping[str, Mapping[str, Any]],
    engine_capabilities: Mapping[str, Sequence[str]] | None,
    discovered: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    entries: dict[str, dict[str, Any]] = {}
    conflicts: list[str] = []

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
            "provided_by_engines": [],
            "trust": TRUST_TRUSTED,
            "truth": truth,
            "age_seconds": None,
            "reason": "runtime_verified" if verified else "static_wiring_only",
            "health": "unknown",
            "observed": False,
            "source": None,
            "issues": list(item.get("issues") or ()),
        }

    for engine, capabilities in (engine_capabilities or {}).items():
        for capability in capabilities or ():
            identifier = str(capability)
            if identifier in entries:
                entries[identifier]["provided_by_engines"] = sorted(
                    set(entries[identifier].get("provided_by_engines") or []) | {str(engine)}
                )
                continue
            entries[identifier] = {
                "id": identifier,
                "kind": "capability",
                "declared_by": "core.engine_topology.CANONICAL_ENGINE_CAPABILITIES",
                "provided_by_engines": [str(engine)],
                "trust": TRUST_TRUSTED,
                "truth": "UNKNOWN",
                "age_seconds": None,
                "reason": "static_wiring_only",
                "health": "unknown",
                "observed": False,
                "source": None,
                "issues": [],
            }

    for manifest in discovered:
        identifier = str(_field(manifest, "id", "") or "")
        if not identifier:
            continue
        if identifier in entries:
            conflicts.extend(
                _attach_colliding_manifest(entries[identifier], manifest, kind="feature")
            )
            continue
        extra = [str(item) for item in (_field(manifest, "_issues", ()) or ())]
        trust, issues = _declaration_trust(
            identifier=identifier,
            version=_field(manifest, "version"),
            owner=_field(manifest, "owner"),
            dependencies=_field(manifest, "dependencies", ()),
            claims_execution_authority=_claims_execution_authority(manifest),
            discovered=True,
            extra_issues=extra,
        )
        truth = "UNKNOWN" if trust == TRUST_UNVERIFIED else "UNAVAILABLE"
        entries[identifier] = {
            "id": identifier,
            "kind": "capability",
            "declared_by": "declarative_manifest",
            "version": str(_field(manifest, "version")) if _field(manifest, "version") is not None else None,
            "owner": str(_field(manifest, "owner")) if _field(manifest, "owner") is not None else None,
            "dependencies": _as_list(_field(manifest, "dependencies", ())),
            "provided_by_engines": [],
            "trust": trust,
            "truth": truth,
            "age_seconds": None,
            "reason": "declaration_unverified" if trust == TRUST_UNVERIFIED else "declaration_" + trust,
            "health": "unknown",
            "observed": False,
            "source": str(_field(manifest, "source", "") or ""),
            "issues": issues,
            **_manifest_metadata(manifest),
        }
    return entries, conflicts


def _connector_entries(
    *,
    connector_catalog: Sequence[Any],
    discovered: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    entries: dict[str, dict[str, Any]] = {}
    conflicts: list[str] = []

    for record in connector_catalog or ():
        if isinstance(record, Mapping):
            key = str(record.get("connector_key") or record.get("id") or "")
            provider = record.get("provider")
            capabilities = _as_list(record.get("capabilities", ()))
            action_contracts = list(record.get("action_contracts") or ())
            adapter_module = record.get("adapter_module")
            adapter_class = record.get("adapter_class")
            version = record.get("connector_version")
        else:
            key = str(getattr(record, "connector_key", "") or "")
            provider = getattr(record, "provider", None)
            capabilities = _as_list(getattr(record, "capabilities", ()))
            action_contracts = list(getattr(record, "action_contracts", ()) or ())
            adapter_module = getattr(record, "adapter_module", None)
            adapter_class = getattr(record, "adapter_class", None)
            version = getattr(record, "connector_version", None)
        if not key:
            continue
        entries[key] = {
            "id": key,
            "kind": "connector",
            "declared_by": "services.vnext_connector_fabric_read_model",
            "provider": str(provider) if provider is not None else None,
            "version": str(version) if version is not None else None,
            "owner": None,
            "dependencies": [],
            "capabilities": capabilities,
            "adapter_module": adapter_module,
            "adapter_class": adapter_class,
            "action_contracts": [
                _action_contract_payload(item)
                for item in action_contracts
                if isinstance(item, Mapping) or hasattr(item, "action_type")
            ],
            "tenant_scope": "global_type_catalog",
            "trust": TRUST_TRUSTED,
            "truth": "UNKNOWN",
            "age_seconds": None,
            "reason": "canonical_type_catalog",
            "health": "unknown",
            "observed": False,
            "source": None,
            "issues": [],
        }

    for manifest in discovered:
        identifier = str(_field(manifest, "id", "") or "")
        if not identifier:
            continue
        if identifier in entries:
            conflicts.extend(
                _attach_colliding_manifest(entries[identifier], manifest, kind="connector")
            )
            continue
        extra = [str(item) for item in (_field(manifest, "_issues", ()) or ())]
        trust, issues = _declaration_trust(
            identifier=identifier,
            version=_field(manifest, "version"),
            owner=_field(manifest, "owner"),
            dependencies=_field(manifest, "dependencies", ()),
            claims_execution_authority=_claims_execution_authority(manifest),
            discovered=True,
            extra_issues=extra,
        )
        truth = "UNKNOWN" if trust == TRUST_UNVERIFIED else "UNAVAILABLE"
        entries[identifier] = {
            "id": identifier,
            "kind": "connector",
            "declared_by": "declarative_manifest",
            "provider": _field(manifest, "provider"),
            "version": str(_field(manifest, "version")) if _field(manifest, "version") is not None else None,
            "owner": str(_field(manifest, "owner")) if _field(manifest, "owner") is not None else None,
            "dependencies": _as_list(_field(manifest, "dependencies", ())),
            "capabilities": _as_list(_field(manifest, "capabilities", ())),
            "action_contracts": [],
            "tenant_scope": "global_type_catalog",
            "trust": trust,
            "truth": truth,
            "age_seconds": None,
            "reason": "declaration_unverified" if trust == TRUST_UNVERIFIED else "declaration_" + trust,
            "health": "unknown",
            "observed": False,
            "source": str(_field(manifest, "source", "") or ""),
            "issues": issues,
        }
    return entries, conflicts


def _action_contract_payload(contract: Any) -> dict[str, Any]:
    if isinstance(contract, Mapping):
        return {
            "action_type": contract.get("action_type") or contract.get("action"),
            "risk_level": contract.get("risk_level") or contract.get("risk"),
            "required_parameters": list(
                contract.get("required_parameters")
                or contract.get("requiredParameters")
                or ()
            ),
            "irreversible": bool(contract.get("irreversible", False)),
            "requires_approval": bool(
                contract.get("requires_approval", contract.get("requiresApproval", False))
            ),
            "reconciliation_strategy": contract.get("reconciliation_strategy")
            or contract.get("reconciliation"),
            "verification_strategy": contract.get("verification_strategy")
            or contract.get("verification"),
        }
    return {
        "action_type": getattr(contract, "action_type", None),
        "risk_level": getattr(contract, "risk_level", None),
        "required_parameters": list(getattr(contract, "required_parameters", ()) or ()),
        "irreversible": bool(getattr(contract, "irreversible", False)),
        "requires_approval": bool(getattr(contract, "requires_approval", False)),
        "reconciliation_strategy": getattr(contract, "reconciliation_strategy", None),
        "verification_strategy": getattr(contract, "verification_strategy", None),
    }


def _action_entries(
    *,
    action_ids: Sequence[str],
    action_contract_lookup: Callable[[str], Mapping[str, Any] | None] | None,
    connector_action_contracts: Sequence[Mapping[str, Any]],
    discovered: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    entries: dict[str, dict[str, Any]] = {}
    conflicts: list[str] = []
    registered = {str(action) for action in (action_ids or ())}

    for action in registered:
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
            "action_contract": dict(contract) if bound else None,
            "trust": TRUST_TRUSTED,
            "truth": "UNKNOWN",
            "age_seconds": None,
            "reason": "contract_declared" if bound else "contract_missing",
            "health": "unknown",
            "observed": False,
            "source": None,
            "issues": [] if bound else ["not_bound"],
        }

    for contract in connector_action_contracts or ():
        payload = _action_contract_payload(contract)
        identifier = str(payload.get("action_type") or "")
        if not identifier or identifier in entries:
            continue
        entries[identifier] = {
            "id": identifier,
            "kind": "action",
            "declared_by": "services.vnext_connector_fabric_read_model",
            "execution_binding": "CONNECTOR_FABRIC_CONTRACT",
            "action_contract": payload,
            "trust": TRUST_TRUSTED,
            "truth": "UNKNOWN",
            "age_seconds": None,
            "reason": "connector_contract_declared",
            "health": "unknown",
            "observed": False,
            "source": None,
            "issues": [],
        }

    for manifest in discovered:
        identifier = str(_field(manifest, "id", "") or "")
        if not identifier:
            continue
        if identifier in entries:
            conflicts.extend(
                _attach_colliding_manifest(entries[identifier], manifest, kind="action")
            )
            continue
        extra = [str(item) for item in (_field(manifest, "_issues", ()) or ())]
        trust, issues = _declaration_trust(
            identifier=identifier,
            version=_field(manifest, "version"),
            owner=_field(manifest, "owner"),
            dependencies=_field(manifest, "dependencies", ()),
            claims_execution_authority=_claims_execution_authority(manifest),
            discovered=True,
            extra_issues=extra,
        )
        contract = _field(manifest, "action_contract")
        contract_payload = dict(contract) if isinstance(contract, Mapping) else None
        truth = "UNKNOWN" if trust == TRUST_UNVERIFIED else "UNAVAILABLE"
        entries[identifier] = {
            "id": identifier,
            "kind": "action",
            "declared_by": "declarative_manifest",
            "execution_binding": "ACTION_KERNEL" if identifier in registered else "DECLARED_NOT_BOUND",
            "action_contract": contract_payload,
            "version": str(_field(manifest, "version")) if _field(manifest, "version") is not None else None,
            "owner": str(_field(manifest, "owner")) if _field(manifest, "owner") is not None else None,
            "dependencies": _as_list(_field(manifest, "dependencies", ())),
            "trust": trust,
            "truth": truth,
            "age_seconds": None,
            "reason": "declaration_unverified" if trust == TRUST_UNVERIFIED else "declaration_" + trust,
            "health": "unknown",
            "observed": False,
            "source": str(_field(manifest, "source", "") or ""),
            "issues": issues,
        }
    return entries, conflicts


def _fingerprint(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _stable_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Return the stable public metadata used for fingerprint/diff.

    Only genuinely volatile fields are removed. Version, owner, dependencies,
    capability metadata, action contracts, truth, trust and health all remain,
    so a metadata-only change is never silently missed.
    """
    return {
        key: value
        for key, value in entry.items()
        if key not in _VOLATILE_ENTRY_FIELDS
    }


def build_capability_registry(
    *,
    engine_topology: Mapping[str, Sequence[str]] | None = None,
    engine_registry: Sequence[tuple] = (),
    engine_capabilities: Mapping[str, Sequence[str]] | None = None,
    sector_manifests: Mapping[str, Any] | None = None,
    capability_catalog: Mapping[str, Mapping[str, Any]] | None = None,
    connector_catalog: Sequence[Any] = (),
    action_ids: Sequence[str] = (),
    action_contract_lookup: Callable[[str], Mapping[str, Any] | None] | None = None,
    discovered_manifests: Sequence[Mapping[str, Any]] = (),
    discovery_limitations: Sequence[str] = (),
    discovery_roots: Sequence[str] = (),
    observations: Mapping[str, Any] | None = None,
    now: Callable[[], datetime] | None = None,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Derive the read-only capability registry from existing sources."""
    clock = now or (lambda: datetime.now(timezone.utc))
    current = clock()
    observations = observations or {}

    discovered = list(discovered_manifests or ())
    by_kind: dict[str, list[Mapping[str, Any]]] = {
        kind: [] for kind in ("sector", "engine", "feature", "connector", "action")
    }
    for manifest in discovered:
        kind = str(_field(manifest, "kind", "") or "")
        by_kind.setdefault(kind, []).append(manifest)

    engines, engine_conflicts = _engine_entries(
        topology=engine_topology,
        engine_registry=engine_registry,
        discovered=by_kind.get("engine", []),
        observations=observations,
        now=current,
        max_age_seconds=max_age_seconds,
    )
    sectors, sector_conflicts = _sector_entries(
        sector_manifests=sector_manifests or {},
        discovered=by_kind.get("sector", []),
        observations=observations,
        now=current,
        max_age_seconds=max_age_seconds,
    )
    capabilities, capability_conflicts = _capability_entries(
        capability_catalog=capability_catalog or {},
        engine_capabilities=engine_capabilities,
        discovered=by_kind.get("feature", []),
    )
    connectors, connector_conflicts = _connector_entries(
        connector_catalog=connector_catalog,
        discovered=by_kind.get("connector", []),
    )

    connector_action_contracts: list[Mapping[str, Any]] = []
    for entry in connectors.values():
        for contract in entry.get("action_contracts") or ():
            if isinstance(contract, Mapping):
                connector_action_contracts.append(contract)
    actions, action_conflicts = _action_entries(
        action_ids=action_ids,
        action_contract_lookup=action_contract_lookup,
        connector_action_contracts=connector_action_contracts,
        discovered=by_kind.get("action", []),
    )

    all_entries: dict[str, dict[str, dict[str, Any]]] = {
        "engines": engines,
        "sectors": sectors,
        "capabilities": capabilities,
        "connectors": connectors,
        "actions": actions,
    }
    counts: dict[str, int] = {}
    truth_counts = {state: 0 for state in sorted(TRUTH_STATES)}
    trust_counts = {level: 0 for level in TRUST_LEVELS}
    for group, entries in all_entries.items():
        counts[group] = len(entries)
        for entry in entries.values():
            truth_counts[entry["truth"]] = truth_counts.get(entry["truth"], 0) + 1
            trust_counts[entry["trust"]] = trust_counts.get(entry["trust"], 0) + 1

    fingerprint_source = {
        group: {key: _stable_entry(entry) for key, entry in entries.items()}
        for group, entries in all_entries.items()
    }

    conflicts = sorted(
        set(
            engine_conflicts
            + sector_conflicts
            + capability_conflicts
            + connector_conflicts
            + action_conflicts
        )
    )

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
        "discovery": {
            "mode": "canonical_sources_plus_safe_declarative_manifests",
            "manifest_count": len(discovered),
            "manifest_roots": list(discovery_roots),
            "limitations": list(discovery_limitations),
            "conflicts": conflicts,
            "sources": {
                "engines": [
                    "core.engine_topology.CANONICAL_ENGINE_DEPENDENCIES",
                    "services.director.analysis.ENGINE_REGISTRY",
                    "declarative engine manifests",
                ],
                "capabilities": [
                    "Director.capability_catalog",
                    "core.engine_topology.CANONICAL_ENGINE_CAPABILITIES",
                    "declarative feature manifests",
                ],
                "sectors": [
                    "already-materialised SectorPackManifest objects",
                    "declarative sector manifests",
                    "plugin package directory scan (unverified, no import)",
                ],
                "connectors": [
                    "services.vnext_connector_fabric_read_model",
                    "declarative connector manifests (global types only)",
                ],
                "actions": [
                    "services.action_kernel.ActionKernel registered contracts",
                    "services.vnext_connector_fabric_read_model action contracts",
                    "declarative action manifests",
                ],
            },
            "not_discoverable": list(_NOT_DISCOVERABLE),
            "read_only": True,
            "imports_executed": False,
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
        for group in GROUPS:
            result["added"][group] = sorted((current.get(group) or {}).keys())
        return result
    for group in GROUPS:
        prev = previous.get(group) or {}
        curr = current.get(group) or {}
        added = sorted(set(curr) - set(prev))
        removed = sorted(set(prev) - set(curr))
        updated = sorted(
            key
            for key in set(prev) & set(curr)
            if _stable_entry(prev[key]) != _stable_entry(curr[key])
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
    "GROUPS",
    "TRUST_LEVELS",
    "TRUST_TRUSTED",
    "TRUST_UNVERIFIED",
    "TRUST_UNTRUSTED",
    "TRUST_MALFORMED",
    "build_capability_registry",
    "classify_freshness",
    "diff_registries",
]
