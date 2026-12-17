"""Capability discovery, matching and explicit gap detection.

Discovery answers "is this capability observable in a trusted source?".
It never answers "may this workspace use it?". Workspace policy grants are a
separate input and are reported separately from registration. A capability
that is registered but not granted is a policy gap, not a missing capability.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .contracts import (
    CapabilityDescriptor,
    CapabilityGap,
    CapabilityMatch,
    CapabilityRequirement,
    WorkforceContractError,
)

_GAP_STEPS = {
    "capability_not_registered": (
        "Register an existing engine capability or add a declarative capability manifest.",
        "Re-plan the mission against the registered catalogue; do not invent a tool or permission.",
    ),
    "capability_not_executable": (
        "Verify the specialist has a native adapter and is registered for execution.",
    ),
    "capability_manifest_unverified": (
        "Complete manifest validation and registration before selecting this specialist.",
    ),
    "capability_policy_denied": (
        "Request an explicit workspace admission policy grant from an authorized operator.",
        "Do not widen the policy automatically from the mission runtime.",
    ),
    "capability_scope_mismatch": (
        "Select a specialist registered for this mission scope, or admit a mission with the correct scope.",
    ),
    "capability_tool_unavailable": (
        "Remove the unavailable tool requirement or have an operator provision an approved tool.",
    ),
    "capability_authority_required": (
        "Route the requirement through the existing approval and execution-authority boundary.",
    ),
    "capability_internal_write_requires_governed_execution": (
        "Route the internal-write capability through the existing governed execution path.",
    ),
    "capability_external_action_requires_decision_gate": (
        "Route the external action through the Decision Gate and Action Kernel.",
        "Advisory workforce roles cannot perform external actions.",
    ),
    "capability_budget_exhausted": (
        "Stop the wave and request a reviewed budget increase or reduce mission scope.",
    ),
    "capability_capacity_deferred": (
        "Run a later bounded wave after current agents complete.",
    ),
}


@dataclass(frozen=True)
class CataloguePolicy:
    """Explicit workspace admission policy projected into the catalogue."""

    workspace_id: str
    enabled: bool
    allowed_pairs: frozenset[tuple[str, str]]
    revision: int | None = None
    updated_at: str | None = None

    @classmethod
    def from_record(cls, workspace_id: str, record: Mapping[str, Any] | None) -> CataloguePolicy | None:
        if record is None:
            return None
        if not isinstance(record, Mapping):
            raise WorkforceContractError("catalogue_policy_record_invalid")
        raw = record.get("policy", record)
        if not isinstance(raw, Mapping):
            raise WorkforceContractError("catalogue_policy_record_invalid")
        enabled = raw.get("enabled")
        if not isinstance(enabled, bool):
            raise WorkforceContractError("catalogue_policy_enabled_invalid")
        specialists = raw.get("allowed_specialists")
        if not isinstance(specialists, list):
            raise WorkforceContractError("catalogue_policy_specialists_invalid")
        pairs: set[tuple[str, str]] = set()
        for item in specialists:
            if not isinstance(item, Mapping):
                raise WorkforceContractError("catalogue_policy_specialist_invalid")
            engine_id = str(item.get("engine_id") or "").strip()
            capability = str(item.get("capability") or "").strip()
            if not engine_id or not capability:
                raise WorkforceContractError("catalogue_policy_specialist_invalid")
            pairs.add((engine_id, capability))
        revision = record.get("revision")
        if revision is not None and (isinstance(revision, bool) or not isinstance(revision, int)):
            raise WorkforceContractError("catalogue_policy_revision_invalid")
        return cls(
            workspace_id=str(workspace_id or "").strip(),
            enabled=enabled,
            allowed_pairs=frozenset(pairs),
            revision=revision,
            updated_at=str(record.get("updated_at")) if record.get("updated_at") else None,
        )

    def allows(self, engine_id: str, capability: str) -> bool:
        return self.enabled and (str(engine_id), str(capability)) in self.allowed_pairs

    def fingerprint(self) -> str:
        payload = {
            "workspace_id": self.workspace_id,
            "enabled": self.enabled,
            "allowed_pairs": sorted(self.allowed_pairs),
            "revision": self.revision,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _manifest_trust(manifest: Any) -> str:
    if manifest is None:
        return "trusted"
    lifecycle = str(getattr(manifest, "lifecycle", "") or "").upper()
    if lifecycle in {"REGISTERED", "VALIDATED"}:
        return "trusted"
    if lifecycle == "DRAFT":
        return "unverified"
    if lifecycle in {"DEPRECATED", "RETIRED"}:
        return "retired"
    return "unverified"


def _descriptor_confidence(trust: str, policy_allowed: bool | None) -> float:
    if trust != "trusted":
        return 0.25 if trust == "unverified" else 0.05
    if policy_allowed is True:
        return 0.95
    if policy_allowed is None:
        return 0.8
    return 0.55


class CapabilityCatalogue:
    """A read-only view of capabilities from registered adapters and manifests."""

    def __init__(
        self,
        descriptors: Iterable[CapabilityDescriptor],
        *,
        policy: CataloguePolicy | None = None,
        scope_type: str = "workspace",
    ) -> None:
        if scope_type not in {"workspace", "platform"}:
            raise WorkforceContractError("catalogue_scope_type_invalid")
        if policy is not None and scope_type == "workspace" and not str(policy.workspace_id or "").strip():
            raise WorkforceContractError("catalogue_policy_workspace_invalid")
        self.policy = policy
        self.scope_type = scope_type
        self._descriptors = tuple(descriptors)
        if any(not isinstance(item, CapabilityDescriptor) for item in self._descriptors):
            raise WorkforceContractError("catalogue_descriptors_invalid")

    @classmethod
    def from_adapter_registry(
        cls,
        registry: Any,
        *,
        policy: CataloguePolicy | None = None,
        scope_type: str | None = None,
        allowed_tools_by_engine: Mapping[str, Sequence[str]] | None = None,
        require_manifest: bool = True,
    ) -> CapabilityCatalogue:
        """Build a catalogue without importing, invoking or activating any engine.

        ``registry`` is the existing explicit ``AdapterRegistry``. Its
        ``describe`` and ``manifest_for`` methods are read only. No plugin code
        is imported and no capability is promoted by fuzzy name matching.
        """
        describe = getattr(registry, "describe", None)
        if not callable(describe):
            raise WorkforceContractError("catalogue_registry_describe_unavailable")
        manifest_for = getattr(registry, "manifest_for", None)
        descriptions = describe()
        if not isinstance(descriptions, (list, tuple)):
            raise WorkforceContractError("catalogue_registry_description_invalid")
        tools_by_engine = {
            str(engine): tuple(str(tool).strip() for tool in tools if str(tool).strip())
            for engine, tools in (allowed_tools_by_engine or {}).items()
        }
        descriptors: list[CapabilityDescriptor] = []
        for description in descriptions:
            if not isinstance(description, Mapping):
                raise WorkforceContractError("catalogue_registry_entry_invalid")
            engine_id = str(description.get("engine_id") or "").strip()
            capabilities = description.get("capabilities")
            if not engine_id or not isinstance(capabilities, (list, tuple)):
                raise WorkforceContractError("catalogue_registry_entry_invalid")
            adapter_scope = str(description.get("scope_type") or "unclassified")
            manifest = None
            if callable(manifest_for):
                try:
                    manifest = manifest_for(engine_id)
                except Exception:  # noqa: BLE001 - a malformed manifest must degrade to unverified
                    manifest = None
            trust = _manifest_trust(manifest) if manifest is not None else (
                "unverified" if require_manifest else "trusted"
            )
            side_effect_class = str(getattr(manifest, "side_effect_class", "advisory_only") or "advisory_only")
            risk_class = str(getattr(manifest, "risk_class", "LOW") or "LOW")
            for capability in capabilities:
                capability_id = str(capability or "").strip()
                if not capability_id:
                    continue
                policy_allowed = (
                    None
                    if policy is None
                    else (policy.enabled and (engine_id, capability_id) in policy.allowed_pairs)
                )
                descriptors.append(
                    CapabilityDescriptor(
                        capability=capability_id,
                        engine_id=engine_id,
                        source="adapter_registry",
                        scope_type=adapter_scope,
                        registered=True,
                        executable=True,
                        trust_level=trust,
                        policy_allowed=policy_allowed,
                        side_effect_class=side_effect_class,
                        risk_class=risk_class,
                        allowed_tools=tools_by_engine.get(engine_id, ()),
                        evidence_refs=(f"adapter:{engine_id}:{capability_id}",),
                        confidence=_descriptor_confidence(trust, policy_allowed),
                    )
                )
        return cls(descriptors, policy=policy, scope_type=scope_type or "workspace")

    @property
    def descriptors(self) -> tuple[CapabilityDescriptor, ...]:
        return self._descriptors

    def fingerprint(self) -> str:
        payload = {
            "scope_type": self.scope_type,
            "policy": self.policy.fingerprint() if self.policy else None,
            "descriptors": [
                {
                    "capability": item.capability,
                    "engine_id": item.engine_id,
                    "scope_type": item.scope_type,
                    "trust_level": item.trust_level,
                    "policy_allowed": item.policy_allowed,
                    "side_effect_class": item.side_effect_class,
                    "allowed_tools": list(item.allowed_tools),
                }
                for item in sorted(self._descriptors, key=lambda value: (value.capability, value.engine_id))
            ],
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def descriptors_for(self, capability: str) -> tuple[CapabilityDescriptor, ...]:
        values = [item for item in self._descriptors if item.capability == capability]
        values.sort(
            key=lambda item: (
                0 if item.selectable else 1,
                0 if item.policy_allowed is True else 1,
                0 if item.trust_level == "trusted" else 1,
                -item.confidence,
                item.engine_id,
            )
        )
        return tuple(values)

    def has_selectable_capability(self, capability: str) -> bool:
        return any(item.selectable for item in self.descriptors_for(capability))

    def discover(self, requirements: Sequence[CapabilityRequirement]) -> tuple[tuple[CapabilityMatch, ...], tuple[CapabilityGap, ...]]:
        if not isinstance(requirements, (list, tuple)):
            raise WorkforceContractError("catalogue_requirements_invalid")
        matches: list[CapabilityMatch] = []
        gaps: list[CapabilityGap] = []
        for requirement in requirements:
            if not isinstance(requirement, CapabilityRequirement):
                raise WorkforceContractError("catalogue_requirement_type_invalid")
            descriptors = (
                ()
                if requirement.capability.startswith("proposed.")
                else self.descriptors_for(requirement.capability)
            )
            eligible = [item for item in descriptors if self._eligible(requirement, item)]
            if eligible:
                best = eligible[0]
                matches.append(
                    CapabilityMatch(
                        capability=requirement.capability,
                        support="full",
                        descriptors=tuple(eligible),
                        confidence=min(requirement.confidence, best.confidence),
                        reason_codes=("capability_registered_and_selectable",),
                        policy_allowed=best.policy_allowed,
                    )
                )
                continue
            kind, reason_codes = self._gap_kind(requirement, descriptors)
            blocking = requirement.blocking and kind in {
                "capability_not_registered",
                "capability_not_executable",
                "capability_manifest_unverified",
                "capability_policy_denied",
                "capability_scope_mismatch",
                "capability_tool_unavailable",
                "capability_authority_required",
                "capability_internal_write_requires_governed_execution",
                "capability_external_action_requires_decision_gate",
                "capability_budget_exhausted",
            }
            # With no descriptor at all, the trusted catalogue is the evidence
            # that the capability is absent. Report the requirement's confidence
            # rather than zero, which would look like an unknown result.
            confidence = min(
                requirement.confidence,
                max((item.confidence for item in descriptors), default=0.85),
            )
            gaps.append(
                CapabilityGap(
                    capability=requirement.capability,
                    necessity=requirement.necessity,
                    kind=kind,
                    blocking=blocking,
                    confidence=confidence,
                    evidence_refs=tuple(
                        dict.fromkeys(
                            list(requirement.evidence_refs)
                            + [ref for item in descriptors for ref in item.evidence_refs]
                        )
                    ),
                    reason_codes=reason_codes,
                    safe_next_steps=_GAP_STEPS.get(kind, ()),
                    task_ids=requirement.task_ids,
                    origin=requirement.origin,
                )
            )
            matches.append(
                CapabilityMatch(
                    capability=requirement.capability,
                    support="none",
                    descriptors=tuple(descriptors),
                    confidence=confidence,
                    reason_codes=reason_codes,
                    policy_allowed=(
                        None
                        if not descriptors
                        else any(item.policy_allowed is True for item in descriptors)
                    ),
                )
            )
        return tuple(matches), tuple(gaps)

    def _eligible(self, requirement: CapabilityRequirement, descriptor: CapabilityDescriptor) -> bool:
        if not descriptor.selectable:
            return False
        if descriptor.scope_type != self.scope_type:
            return False
        return not requirement.requested_tools or set(requirement.requested_tools).issubset(
            set(descriptor.allowed_tools)
        )

    def _gap_kind(
        self, requirement: CapabilityRequirement, descriptors: Sequence[CapabilityDescriptor]
    ) -> tuple[str, tuple[str, ...]]:
        if not descriptors:
            return "capability_not_registered", ("capability_not_registered",)
        if any(item.side_effect_class == "external_action" for item in descriptors):
            return (
                "capability_external_action_requires_decision_gate",
                ("capability_external_action_requires_decision_gate",),
            )
        if any(item.side_effect_class == "internal_write" for item in descriptors):
            return (
                "capability_internal_write_requires_governed_execution",
                ("capability_internal_write_requires_governed_execution",),
            )
        if all(item.policy_allowed is False for item in descriptors):
            return "capability_policy_denied", ("workspace_policy_not_granted",)
        if any(item.trust_level == "unverified" for item in descriptors):
            return "capability_manifest_unverified", ("specialist_manifest_unverified",)
        if any(item.trust_level == "retired" for item in descriptors):
            return "capability_not_executable", ("specialist_retired",)
        if all(item.scope_type != self.scope_type for item in descriptors):
            return "capability_scope_mismatch", ("specialist_scope_mismatch",)
        if requirement.requested_tools and not any(
            set(requirement.requested_tools).issubset(set(item.allowed_tools))
            for item in descriptors
        ):
            return "capability_tool_unavailable", ("requested_tool_not_available",)
        if not any(item.executable for item in descriptors):
            return "capability_not_executable", ("capability_not_executable",)
        return "capability_not_executable", ("capability_not_selectable",)


__all__ = ["CapabilityCatalogue", "CataloguePolicy"]
