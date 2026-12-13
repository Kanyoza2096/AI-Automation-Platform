"""Versioned specialist manifests and validation for the Director adapter surface.

Manifest registration describes what a specialist declares. It does not grant
workspace access, mission authority, or permission to execute external actions.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from typing import Any, Mapping


SPECIALIST_MANIFEST_SCHEMA = "kdo.specialist-manifest.v1"
RUNTIME_VERSION = "1.0.0"
MANIFEST_STATES = frozenset({"DRAFT", "VALIDATED", "REGISTERED", "DEPRECATED", "RETIRED"})
RISK_CLASSES = frozenset({"LOW", "MEDIUM", "HIGH", "CRITICAL"})
SIDE_EFFECT_CLASSES = frozenset({"advisory_only", "internal_write", "external_action"})
ISOLATION_MODES = frozenset({"process", "container", "sandbox"})
NETWORK_MODES = frozenset({"none", "allowlist"})
FILESYSTEM_MODES = frozenset({"read_only", "workspace"})
_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_CAPABILITY = re.compile(r"^[a-z][a-z0-9_.:-]{1,127}$")


class ManifestValidationError(ValueError):
    """Raised when a specialist manifest fails its declared contract."""


@dataclass(frozen=True)
class SpecialistIsolation:
    mode: str
    network: str
    filesystem: str


@dataclass(frozen=True)
class SpecialistResources:
    max_tokens: int
    max_seconds: int
    max_concurrency: int


@dataclass(frozen=True)
class RuntimeCompatibility:
    min_runtime: str
    max_runtime: str


@dataclass(frozen=True)
class SpecialistManifest:
    schema: str
    specialist_id: str
    version: str
    display_name: str
    engine_id: str
    capabilities: tuple[str, ...]
    input_contract: str
    output_contract: str
    risk_class: str
    side_effect_class: str
    isolation: SpecialistIsolation
    resource_class: SpecialistResources
    evidence_contract: str
    compatibility: RuntimeCompatibility
    lifecycle: str = "DRAFT"
    action_contract_ref: str | None = None
    signature: str = ""


def _version(value: str, field_name: str) -> tuple[int, int, int]:
    if not isinstance(value, str) or not _SEMVER.fullmatch(value):
        raise ManifestValidationError(f"invalid_semver:{field_name}")
    return tuple(int(part) for part in value.split("."))


def _canonical_payload(manifest: SpecialistManifest) -> str:
    payload = asdict(manifest)
    payload.pop("signature", None)
    payload.pop("lifecycle", None)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def manifest_fingerprint(manifest: SpecialistManifest) -> str:
    """Return a content-integrity fingerprint, not signer identity or authority."""
    digest = hashlib.sha256(_canonical_payload(manifest).encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def seal_manifest(manifest: SpecialistManifest) -> SpecialistManifest:
    """Attach a deterministic content fingerprint to an immutable manifest version."""
    return replace(manifest, signature=manifest_fingerprint(manifest))


def validate_specialist_manifest(
    manifest: SpecialistManifest,
    *,
    runtime_version: str = RUNTIME_VERSION,
    action_contracts: Mapping[str, Any] | set[str] | frozenset[str] = frozenset(),
) -> SpecialistManifest:
    errors: list[str] = []
    if not isinstance(manifest, SpecialistManifest):
        raise ManifestValidationError("specialist_manifest_type_required")
    if manifest.schema != SPECIALIST_MANIFEST_SCHEMA:
        errors.append("unsupported_specialist_manifest_schema")
    for field_name in ("specialist_id", "display_name", "engine_id", "input_contract", "output_contract", "evidence_contract"):
        value = getattr(manifest, field_name, None)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"manifest_{field_name}_required")
    try:
        _version(manifest.version, "version")
        minimum = _version(manifest.compatibility.min_runtime, "min_runtime")
        maximum = _version(manifest.compatibility.max_runtime, "max_runtime")
        current = _version(runtime_version, "runtime_version")
        if minimum > maximum:
            errors.append("runtime_compatibility_min_exceeds_max")
        if not minimum <= current <= maximum:
            errors.append("runtime_version_incompatible")
    except (AttributeError, ManifestValidationError) as exc:
        errors.append(str(exc))

    capabilities = manifest.capabilities
    if not isinstance(capabilities, tuple) or not capabilities:
        errors.append("manifest_capabilities_required")
    else:
        if len(set(capabilities)) != len(capabilities):
            errors.append("duplicate_capability_declaration")
        if any(not isinstance(item, str) or not _CAPABILITY.fullmatch(item) for item in capabilities):
            errors.append("invalid_capability_identifier")

    if manifest.risk_class not in RISK_CLASSES:
        errors.append("invalid_risk_class")
    if manifest.side_effect_class not in SIDE_EFFECT_CLASSES:
        errors.append("invalid_side_effect_class")
    if manifest.lifecycle not in MANIFEST_STATES:
        errors.append("invalid_manifest_lifecycle_state")
    elif manifest.lifecycle not in {"DRAFT", "VALIDATED"}:
        errors.append("manifest_not_validatable_in_current_state")

    try:
        isolation = manifest.isolation
        if isolation.mode not in ISOLATION_MODES:
            errors.append("invalid_isolation_mode")
        if isolation.network not in NETWORK_MODES:
            errors.append("invalid_network_mode")
        if isolation.filesystem not in FILESYSTEM_MODES:
            errors.append("invalid_filesystem_mode")
    except AttributeError:
        errors.append("manifest_isolation_contract_required")

    try:
        resources = manifest.resource_class
        bounds = {
            "max_tokens": (resources.max_tokens, 1, 1_000_000),
            "max_seconds": (resources.max_seconds, 1, 3_600),
            "max_concurrency": (resources.max_concurrency, 1, 64),
        }
        for name, (value, minimum_value, maximum_value) in bounds.items():
            if isinstance(value, bool) or not isinstance(value, int) or not minimum_value <= value <= maximum_value:
                errors.append(f"invalid_resource_bound:{name}")
    except AttributeError:
        errors.append("manifest_resource_contract_required")

    if manifest.side_effect_class == "external_action":
        reference = str(manifest.action_contract_ref or "").strip()
        if not reference:
            errors.append("external_action_requires_action_contract")
        elif isinstance(action_contracts, Mapping):
            contract = action_contracts.get(reference)
            if contract is None:
                errors.append("action_kernel_contract_not_found")
            elif (
                str(getattr(contract, "action_type", "")) != reference
                or not callable(getattr(contract, "validate", None))
            ):
                errors.append("invalid_action_kernel_contract")
        else:
            errors.append("action_kernel_contract_object_required")

    if manifest.signature:
        if manifest.signature != manifest_fingerprint(manifest):
            errors.append("manifest_signature_fingerprint_mismatch")

    if errors:
        raise ManifestValidationError(";".join(errors))
    return seal_manifest(replace(manifest, lifecycle="VALIDATED"))


_ALLOWED_TRANSITIONS = {
    "DRAFT": frozenset({"VALIDATED"}),
    "VALIDATED": frozenset({"REGISTERED"}),
    "REGISTERED": frozenset({"DEPRECATED"}),
    "DEPRECATED": frozenset({"RETIRED"}),
    "RETIRED": frozenset(),
}


def transition_manifest(manifest: SpecialistManifest, target_state: str) -> SpecialistManifest:
    if target_state not in MANIFEST_STATES:
        raise ManifestValidationError("invalid_manifest_lifecycle_state")
    if target_state not in _ALLOWED_TRANSITIONS.get(manifest.lifecycle, frozenset()):
        raise ManifestValidationError(
            f"invalid_manifest_state_transition:{manifest.lifecycle}:{target_state}"
        )
    return replace(manifest, lifecycle=target_state)
