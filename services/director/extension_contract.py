"""Versioned ecosystem extension contracts and admission.

An extension declares capabilities, an optional Action Kernel contract and a
runtime compatibility range. Registration validates and records the
declaration; it never grants workspace access or execution authority. An
invocation must still pass the Action Kernel boundary.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import asdict, dataclass, replace
from typing import Any, Mapping


EXTENSION_SCHEMA = "kdo.extension-contract.v1"
SUPPORTED_CONTRACT_VERSIONS = frozenset({1, 2})
EXTENSION_STATES = frozenset(
    {"DRAFT", "VALIDATED", "REGISTERED", "DEPRECATED", "RETIRED"}
)
SIDE_EFFECT_CLASSES = frozenset({"advisory_only", "internal_write", "external_action"})
TENANT_GLOBAL = "global"
_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_EXTENSION_ID = re.compile(r"^[a-z][a-z0-9_.:-]{1,127}$")


class ExtensionContractError(ValueError):
    pass


@dataclass(frozen=True)
class RuntimeRange:
    min_runtime: str
    max_runtime: str


@dataclass(frozen=True)
class ExtensionManifest:
    schema: str
    extension_id: str
    version: str
    contract_version: int
    capabilities: tuple[str, ...]
    side_effect_class: str
    runtime: RuntimeRange
    signer: str
    tenant_scope: str = TENANT_GLOBAL
    action_contract_refs: tuple[str, ...] = ()
    lifecycle: str = "DRAFT"
    signature: str = ""


@dataclass(frozen=True)
class ExtensionAdmission:
    allowed: bool
    reason: str
    extension_id: str
    version: str
    capability: str
    tenant_id: str
    workspace_id: str
    action_contract_ref: str | None = None
    requires_action_kernel: bool = False
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "extension_id": self.extension_id,
            "version": self.version,
            "capability": self.capability,
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "action_contract_ref": self.action_contract_ref,
            "requires_action_kernel": self.requires_action_kernel,
            "execution_authority_granted": False,
        }


def _version(value: Any, name: str) -> tuple[int, int, int]:
    if not isinstance(value, str) or not _SEMVER.fullmatch(value):
        raise ExtensionContractError(f"invalid_semver:{name}")
    return tuple(int(part) for part in value.split("."))


def _canonical_payload(manifest: ExtensionManifest) -> bytes:
    payload = asdict(manifest)
    payload.pop("signature", None)
    payload.pop("lifecycle", None)
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def extension_fingerprint(manifest: ExtensionManifest) -> str:
    """Content-integrity fingerprint; it is not signer identity or authority."""
    return "sha256:" + hashlib.sha256(_canonical_payload(manifest)).hexdigest()


def sign_extension(manifest: ExtensionManifest, signing_key: bytes) -> ExtensionManifest:
    if not isinstance(signing_key, (bytes, bytearray)) or not signing_key:
        raise ExtensionContractError("extension_signing_key_required")
    digest = hmac.new(signing_key, _canonical_payload(manifest), hashlib.sha256).hexdigest()
    return replace(manifest, signature=f"hmac-sha256:{digest}")


def _verify_signature(manifest: ExtensionManifest, signing_key: bytes) -> bool:
    expected = sign_extension(replace(manifest, signature=""), signing_key).signature
    return hmac.compare_digest(str(manifest.signature or ""), expected)


def validate_extension(
    manifest: ExtensionManifest,
    *,
    runtime_version: str,
    signing_key: bytes,
    action_contracts: Mapping[str, Any] | None = None,
) -> ExtensionManifest:
    if not isinstance(manifest, ExtensionManifest):
        raise ExtensionContractError("extension_manifest_type_required")
    errors: list[str] = []
    if manifest.schema != EXTENSION_SCHEMA:
        errors.append("unsupported_extension_schema")
    if not _EXTENSION_ID.fullmatch(str(manifest.extension_id or "")):
        errors.append("invalid_extension_id")
    if not str(manifest.signer or "").strip():
        errors.append("extension_signer_required")
    if manifest.contract_version not in SUPPORTED_CONTRACT_VERSIONS:
        errors.append("unsupported_extension_contract_version")
    if manifest.side_effect_class not in SIDE_EFFECT_CLASSES:
        errors.append("invalid_extension_side_effect_class")
    if manifest.lifecycle not in EXTENSION_STATES:
        errors.append("invalid_extension_lifecycle")
    elif manifest.lifecycle not in {"DRAFT", "VALIDATED"}:
        errors.append("extension_not_validatable_in_current_state")
    if not isinstance(manifest.capabilities, tuple) or not manifest.capabilities:
        errors.append("extension_capabilities_required")
    elif len(set(manifest.capabilities)) != len(manifest.capabilities):
        errors.append("duplicate_extension_capability")
    elif any(
        not isinstance(item, str) or not _EXTENSION_ID.fullmatch(item)
        for item in manifest.capabilities
    ):
        errors.append("invalid_extension_capability")
    if not isinstance(manifest.action_contract_refs, tuple):
        errors.append("invalid_extension_action_contract_refs")
    elif len(set(manifest.action_contract_refs)) != len(manifest.action_contract_refs):
        errors.append("duplicate_extension_action_contract")

    try:
        _version(manifest.version, "version")
        minimum = _version(manifest.runtime.min_runtime, "min_runtime")
        maximum = _version(manifest.runtime.max_runtime, "max_runtime")
        current = _version(runtime_version, "runtime_version")
        if minimum > maximum:
            errors.append("extension_runtime_min_exceeds_max")
        elif not minimum <= current <= maximum:
            errors.append("extension_runtime_incompatible")
    except (AttributeError, ExtensionContractError) as exc:
        errors.append(str(exc))

    if manifest.tenant_scope != TENANT_GLOBAL and not str(manifest.tenant_scope or "").strip():
        errors.append("extension_tenant_scope_required")

    if manifest.side_effect_class == "external_action":
        if not manifest.action_contract_refs:
            errors.append("external_extension_requires_action_contract")
        for reference in manifest.action_contract_refs:
            contract = (action_contracts or {}).get(reference)
            if contract is None:
                errors.append(f"action_kernel_contract_not_found:{reference}")
            elif (
                str(getattr(contract, "action_type", "")) != reference
                or not callable(getattr(contract, "validate", None))
            ):
                errors.append(f"invalid_action_kernel_contract:{reference}")
    elif manifest.action_contract_refs:
        errors.append("advisory_extension_cannot_declare_action_contract")

    if not str(manifest.signature or "").strip():
        errors.append("extension_signature_required")
    elif not _verify_signature(manifest, signing_key):
        errors.append("extension_signature_invalid")

    if errors:
        raise ExtensionContractError(";".join(errors))
    return replace(manifest, lifecycle="VALIDATED")


class ExtensionRegistry:
    """In-process extension catalogue. Registration is not authorization."""

    def __init__(
        self,
        *,
        signing_key: bytes,
        runtime_version: str,
        action_contracts: Mapping[str, Any] | None = None,
    ) -> None:
        if not isinstance(signing_key, (bytes, bytearray)) or not signing_key:
            raise ExtensionContractError("extension_signing_key_required")
        self._signing_key = bytes(signing_key)
        self._runtime_version = runtime_version
        self._action_contracts = dict(action_contracts or {})
        self._entries: dict[tuple[str, str], ExtensionManifest] = {}

    def register(self, manifest: ExtensionManifest) -> ExtensionManifest:
        validated = validate_extension(
            manifest,
            runtime_version=self._runtime_version,
            signing_key=self._signing_key,
            action_contracts=self._action_contracts,
        )
        key = (validated.extension_id, validated.version)
        if key in self._entries:
            raise ExtensionContractError("extension_version_already_registered")
        registered = replace(validated, lifecycle="REGISTERED")
        self._entries[key] = registered
        return registered

    def get(self, extension_id: str, version: str) -> ExtensionManifest | None:
        return self._entries.get((str(extension_id), str(version)))

    def deprecate(self, extension_id: str, version: str) -> ExtensionManifest:
        return self._transition(extension_id, version, "DEPRECATED")

    def retire(self, extension_id: str, version: str) -> ExtensionManifest:
        return self._transition(extension_id, version, "RETIRED")

    def _transition(self, extension_id: str, version: str, target: str) -> ExtensionManifest:
        key = (str(extension_id), str(version))
        current = self._entries.get(key)
        if current is None:
            raise ExtensionContractError("extension_not_registered")
        allowed = {
            "REGISTERED": frozenset({"DEPRECATED"}),
            "DEPRECATED": frozenset({"RETIRED"}),
        }
        if target not in allowed.get(current.lifecycle, frozenset()):
            raise ExtensionContractError(
                f"invalid_extension_transition:{current.lifecycle}:{target}"
            )
        updated = replace(current, lifecycle=target)
        self._entries[key] = updated
        return updated

    def admit(
        self,
        *,
        extension_id: str,
        version: str,
        capability: str,
        tenant_id: str,
        workspace_id: str,
        action_contract_ref: str | None = None,
    ) -> ExtensionAdmission:
        def deny(reason: str) -> ExtensionAdmission:
            return ExtensionAdmission(
                False,
                reason,
                str(extension_id),
                str(version),
                str(capability),
                str(tenant_id),
                str(workspace_id),
                action_contract_ref,
            )

        if not str(tenant_id or "").strip() or not str(workspace_id or "").strip():
            return deny("extension_tenant_or_workspace_missing")
        manifest = self.get(extension_id, version)
        if manifest is None:
            return deny("extension_not_registered")
        if manifest.lifecycle != "REGISTERED":
            return deny("extension_not_active")
        if manifest.tenant_scope not in {TENANT_GLOBAL, str(tenant_id)}:
            return deny("extension_tenant_mismatch")
        if capability not in manifest.capabilities:
            return deny("extension_capability_not_declared")
        if manifest.side_effect_class == "external_action":
            if not action_contract_ref:
                return deny("extension_action_contract_required")
            if action_contract_ref not in manifest.action_contract_refs:
                return deny("extension_action_contract_not_declared")
            return ExtensionAdmission(
                True,
                "extension_admitted_to_action_kernel",
                manifest.extension_id,
                manifest.version,
                str(capability),
                str(tenant_id),
                str(workspace_id),
                action_contract_ref,
                requires_action_kernel=True,
            )
        return ExtensionAdmission(
            True,
            "extension_admitted",
            manifest.extension_id,
            manifest.version,
            str(capability),
            str(tenant_id),
            str(workspace_id),
        )


__all__ = [
    "EXTENSION_SCHEMA",
    "EXTENSION_STATES",
    "ExtensionAdmission",
    "ExtensionContractError",
    "ExtensionManifest",
    "ExtensionRegistry",
    "RuntimeRange",
    "SUPPORTED_CONTRACT_VERSIONS",
    "TENANT_GLOBAL",
    "extension_fingerprint",
    "sign_extension",
    "validate_extension",
]
