"""Deterministic validation of a skill manifest against its live bindings.

Validation answers one narrow question: if this exact version were transitioned
to ``VALIDATED``, would every declared binding resolve to something real that the
skill runtime can execute? It is deterministic (no model, no network, no clock
dependence beyond the recorded timestamp), read-only and it never changes
lifecycle.

Passing validation is a precondition, not an authorisation. An operator must
still request the audited ``DRAFT -> VALIDATED`` transition explicitly, and
``ACTIVE`` execution remains separately guarded by the worker-wave and Action
Kernel boundaries. Validation never grants execution or publishing authority.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .contracts import (
    ADAPTER_IN_PROCESS,
    ADAPTER_KINDS,
    ADAPTER_NATIVE,
    EXECUTABLE_SIDE_EFFECTS,
    HANDOFF_SIDE_EFFECTS,
    LIFECYCLE_STATES,
    TRUST_THIRD_PARTY,
    TRUST_UNVERIFIED,
    SkillContractError,
    SkillManifest,
    utcnow,
)
from .library import IN_PROCESS_SKILLS

CHECK_MANIFEST_CONTRACT = "manifest_contract"
CHECK_RUNTIME_COMPATIBILITY = "runtime_compatibility"
CHECK_TRUST_ACTIVATABLE = "trust_activatable"
CHECK_BINDING_KIND = "binding_kind"
CHECK_BINDING_AVAILABLE = "binding_available"
CHECK_EXECUTION_CONTRACT = "execution_contract"

REASON_ADAPTER_REGISTRY_UNAVAILABLE = "binding_adapter_registry_unavailable"
REASON_ENGINE_UNREGISTERED = "binding_engine_unregistered"
REASON_CAPABILITY_UNREGISTERED = "binding_capability_unregistered"
REASON_IN_PROCESS_MISSING = "binding_in_process_callable_missing"
REASON_GOVERNED_HANDOFF = "governed_handoff_not_skill_executable"


@dataclass(frozen=True)
class SkillCheck:
    """One deterministic validation outcome."""

    check: str
    ok: bool
    reason: str = ""
    detail: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "ok": self.ok,
            "reason": self.reason,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class SkillValidationResult:
    """The immutable verdict of validating one skill version.

    ``valid`` means ``VALIDATED`` is technically justified right now. It is never
    a lifecycle change and never evidence of execution or publish authority.
    """

    skill_id: str
    version: str
    workspace_id: str | None
    lifecycle: str
    runtime_version: str
    checks: tuple[SkillCheck, ...]
    validated_at: str = field(default_factory=utcnow)

    @property
    def valid(self) -> bool:
        return all(check.ok for check in self.checks)

    @property
    def blocked_reasons(self) -> tuple[str, ...]:
        return tuple(check.reason for check in self.checks if not check.ok and check.reason)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "version": self.version,
            "workspace_id": self.workspace_id,
            "lifecycle": self.lifecycle,
            "runtime_version": self.runtime_version,
            "valid": self.valid,
            "deterministic": True,
            "automatically_validated": False,
            "blocked_reasons": list(self.blocked_reasons),
            "checks": [check.to_dict() for check in self.checks],
            "validated_at": self.validated_at,
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "publish_permitted": False,
        }


def _manifest_contract_check(manifest: SkillManifest) -> SkillCheck:
    if not isinstance(manifest, SkillManifest):
        return SkillCheck(CHECK_MANIFEST_CONTRACT, False, "skill_manifest_type_invalid")
    try:
        recomputed = manifest.compute_fingerprint()
    except SkillContractError as exc:
        return SkillCheck(CHECK_MANIFEST_CONTRACT, False, str(exc)[:160])
    if recomputed != manifest.fingerprint:
        return SkillCheck(CHECK_MANIFEST_CONTRACT, False, "skill_fingerprint_mismatch")
    if manifest.binding.capability != manifest.capability:
        return SkillCheck(CHECK_MANIFEST_CONTRACT, False, "skill_binding_capability_mismatch")
    if manifest.lifecycle not in LIFECYCLE_STATES:
        return SkillCheck(CHECK_MANIFEST_CONTRACT, False, "skill_lifecycle_invalid")
    if manifest.requires_governed_handoff:
        if manifest.side_effect_class not in HANDOFF_SIDE_EFFECTS or manifest.advisory_only:
            return SkillCheck(CHECK_MANIFEST_CONTRACT, False, "governed_handoff_contract_invalid")
    elif manifest.side_effect_class not in EXECUTABLE_SIDE_EFFECTS or not manifest.advisory_only:
        return SkillCheck(CHECK_MANIFEST_CONTRACT, False, "executable_skill_contract_invalid")
    return SkillCheck(CHECK_MANIFEST_CONTRACT, True)


def _runtime_check(manifest: SkillManifest, runtime_version: str) -> SkillCheck:
    if manifest.compatibility.supports(runtime_version):
        return SkillCheck(
            CHECK_RUNTIME_COMPATIBILITY,
            True,
            detail={"runtime_version": runtime_version},
        )
    return SkillCheck(
        CHECK_RUNTIME_COMPATIBILITY,
        False,
        "skill_runtime_incompatible",
        detail={"runtime_version": runtime_version},
    )


def _trust_check(manifest: SkillManifest, allow_third_party_execution: bool) -> SkillCheck:
    if manifest.trust_level == TRUST_UNVERIFIED:
        return SkillCheck(CHECK_TRUST_ACTIVATABLE, False, "unverified_skill_cannot_activate")
    if manifest.trust_level == TRUST_THIRD_PARTY and not allow_third_party_execution:
        return SkillCheck(CHECK_TRUST_ACTIVATABLE, False, "third_party_skill_execution_disabled")
    return SkillCheck(CHECK_TRUST_ACTIVATABLE, True, detail={"trust_level": manifest.trust_level})


def _binding_kind_check(manifest: SkillManifest) -> SkillCheck:
    binding = manifest.binding
    if binding.adapter_kind not in ADAPTER_KINDS:
        return SkillCheck(CHECK_BINDING_KIND, False, "skill_binding_adapter_kind_invalid")
    if not binding.executable_by_skill_runtime:
        return SkillCheck(
            CHECK_BINDING_KIND,
            False,
            REASON_GOVERNED_HANDOFF,
            detail={"adapter_kind": binding.adapter_kind},
        )
    return SkillCheck(CHECK_BINDING_KIND, True, detail={"adapter_kind": binding.adapter_kind})


def _engine_capabilities(adapter_registry: Any) -> dict[str, frozenset[str]] | None:
    describe = getattr(adapter_registry, "describe", None)
    if not callable(describe):
        return None
    try:
        rows = describe()
    except Exception:  # noqa: BLE001 - an unreadable catalogue cannot prove a binding
        return None
    engines: dict[str, frozenset[str]] = {}
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        engine_id = str(row.get("engine_id") or "").strip()
        if not engine_id:
            continue
        raw = row.get("capabilities")
        capabilities = frozenset(str(item) for item in (raw or ()) if str(item))
        engines[engine_id] = capabilities
    return engines


def _binding_available_check(
    manifest: SkillManifest,
    *,
    adapter_registry: Any | None,
    in_process: Mapping[str, Any] | None,
) -> SkillCheck:
    binding = manifest.binding
    if binding.adapter_kind == ADAPTER_NATIVE:
        engines = _engine_capabilities(adapter_registry) if adapter_registry is not None else None
        if engines is None:
            return SkillCheck(
                CHECK_BINDING_AVAILABLE,
                False,
                REASON_ADAPTER_REGISTRY_UNAVAILABLE,
                detail={"engine_id": binding.engine_id},
            )
        if binding.engine_id not in engines:
            return SkillCheck(
                CHECK_BINDING_AVAILABLE,
                False,
                REASON_ENGINE_UNREGISTERED,
                detail={"engine_id": binding.engine_id},
            )
        declared = engines[binding.engine_id]
        # An empty declared set proves nothing: AdapterRegistry.invoke rejects any
        # capability outside the adapter's own set, so an engine that declares no
        # capabilities can never execute this binding. Treat it as unregistered
        # rather than skipping the check.
        if binding.capability not in declared:
            return SkillCheck(
                CHECK_BINDING_AVAILABLE,
                False,
                REASON_CAPABILITY_UNREGISTERED,
                detail={
                    "engine_id": binding.engine_id,
                    "capability": binding.capability,
                    "declared_capabilities": sorted(declared),
                    "engine_declares_no_capabilities": not declared,
                },
            )
        return SkillCheck(
            CHECK_BINDING_AVAILABLE,
            True,
            detail={"engine_id": binding.engine_id, "adapter_kind": binding.adapter_kind},
        )
    if binding.adapter_kind == ADAPTER_IN_PROCESS:
        callables = in_process if in_process is not None else IN_PROCESS_SKILLS
        if binding.engine_id not in callables:
            return SkillCheck(
                CHECK_BINDING_AVAILABLE,
                False,
                REASON_IN_PROCESS_MISSING,
                detail={"engine_id": binding.engine_id},
            )
        return SkillCheck(
            CHECK_BINDING_AVAILABLE,
            True,
            detail={"engine_id": binding.engine_id, "adapter_kind": binding.adapter_kind},
        )
    # A governed handoff is intentionally not skill-runtime executable; the
    # binding-kind check reports that, and availability does not apply.
    return SkillCheck(
        CHECK_BINDING_AVAILABLE,
        True,
        detail={"adapter_kind": binding.adapter_kind, "applicable": False},
    )


def _execution_contract_check(manifest: SkillManifest) -> SkillCheck:
    if not manifest.binding.executable_by_skill_runtime:
        return SkillCheck(CHECK_EXECUTION_CONTRACT, False, REASON_GOVERNED_HANDOFF)
    if manifest.side_effect_class not in EXECUTABLE_SIDE_EFFECTS:
        return SkillCheck(CHECK_EXECUTION_CONTRACT, False, "skill_side_effect_not_executable")
    if not manifest.advisory_only:
        return SkillCheck(CHECK_EXECUTION_CONTRACT, False, "executable_skill_must_be_advisory_only")
    return SkillCheck(CHECK_EXECUTION_CONTRACT, True)


def validate_skill_manifest(
    manifest: SkillManifest,
    *,
    adapter_registry: Any | None = None,
    in_process: Mapping[str, Any] | None = None,
    runtime_version: str = "1.0.0",
    allow_third_party_execution: bool = False,
) -> SkillValidationResult:
    """Validate one manifest deterministically and non-destructively."""
    checks = (
        _manifest_contract_check(manifest),
        _runtime_check(manifest, runtime_version),
        _trust_check(manifest, allow_third_party_execution),
        _binding_kind_check(manifest),
        _binding_available_check(manifest, adapter_registry=adapter_registry, in_process=in_process),
        _execution_contract_check(manifest),
    )
    return SkillValidationResult(
        skill_id=getattr(manifest, "skill_id", ""),
        version=getattr(manifest, "version", ""),
        workspace_id=getattr(manifest, "workspace_id", None),
        lifecycle=getattr(manifest, "lifecycle", ""),
        runtime_version=str(runtime_version),
        checks=checks,
    )


__all__ = [
    "CHECK_BINDING_AVAILABLE",
    "CHECK_BINDING_KIND",
    "CHECK_EXECUTION_CONTRACT",
    "CHECK_MANIFEST_CONTRACT",
    "CHECK_RUNTIME_COMPATIBILITY",
    "CHECK_TRUST_ACTIVATABLE",
    "REASON_ADAPTER_REGISTRY_UNAVAILABLE",
    "REASON_CAPABILITY_UNREGISTERED",
    "REASON_ENGINE_UNREGISTERED",
    "REASON_GOVERNED_HANDOFF",
    "REASON_IN_PROCESS_MISSING",
    "SkillCheck",
    "SkillValidationResult",
    "validate_skill_manifest",
]
