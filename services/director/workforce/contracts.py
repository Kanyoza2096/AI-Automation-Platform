"""Immutable contracts for the Director adaptive workforce.

This module describes mission capability requirements, discovered capabilities,
synthesized temporary roles, pre-spawn validation, bounded replanning and
evidence-backed completion. It is a description layer only: nothing here
spawns an agent, grants workspace permission, invokes a tool, or crosses an
execution boundary. Runtime authority remains in the existing workspace
authorization gate, mission execution authority, Action Kernel and mission
runtime.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

REQUIREMENT_SCHEMA = "kdo.workforce.capability-requirement.v1"
PROFILE_SCHEMA = "kdo.workforce.mission-capability-profile.v1"
ROLE_SCHEMA = "kdo.workforce.role-manifest.v1"
DESIGN_SCHEMA = "kdo.workforce.design.v1"
COMPLETION_SCHEMA = "kdo.workforce.completion-assessment.v1"

NECESSITIES = frozenset({"required", "optional"})
REQUIREMENT_ORIGINS = frozenset(
    {"mission", "operator", "model_inference", "model_proposal", "policy"}
)
GAP_ORIGINS = frozenset(
    {"mission", "operator", "model_inference", "model_proposal", "policy", "catalogue", "synthesis"}
)
RISK_CLASSES = frozenset({"LOW", "MEDIUM", "HIGH", "CRITICAL"})
SIDE_EFFECT_CLASSES = frozenset({"advisory_only", "internal_write", "external_action"})
AUTHORITY_SCOPES = frozenset({"advisory", "read_only", "internal_record", "external_action"})
TRUST_LEVELS = frozenset({"trusted", "unverified", "untrusted", "malformed", "retired"})
SCOPE_TYPES = frozenset({"workspace", "platform"})

DESIGN_STATUSES = frozenset({"READY", "PARTIAL", "BLOCKED", "UNSUPPORTED", "NEEDS_REVIEW"})
VALIDATION_STATUSES = frozenset({"VALIDATED", "PARTIAL", "DENIED"})
OUTCOME_STATUSES = frozenset(
    {"completed", "partial", "failed", "unavailable", "outcome_unknown", "blocked"}
)
COMPLETION_STATUSES = frozenset({"COMPLETE", "PARTIAL", "BLOCKED", "UNSUPPORTED", "NEEDS_EVIDENCE"})
REPLAN_STATUSES = frozenset(
    {"NOT_REQUIRED", "REPLANNED", "BLOCKED", "UNSUPPORTED", "REPLAN_EXHAUSTED", "REQUIRES_OPERATOR"}
)

GAP_KINDS = frozenset(
    {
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
        "capability_capacity_deferred",
    }
)

REQUIRED_GAP_KINDS = frozenset(
    {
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
)

_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_.:-]{1,127}$")
_ROLE_ID_RE = re.compile(r"^role_[a-f0-9]{20}$")


class WorkforceContractError(ValueError):
    """An adaptive-workforce contract was malformed or inconsistent."""


def _text(value: Any, name: str, *, limit: int = 4000, allow_empty: bool = False) -> str:
    text = str(value or "").strip()
    if not text and not allow_empty:
        raise WorkforceContractError(f"{name}_required")
    if len(text) > limit:
        raise WorkforceContractError(f"{name}_too_long")
    return text


def _capability(value: Any, name: str = "capability") -> str:
    text = _text(value, name, limit=128)
    if not _CAPABILITY_RE.fullmatch(text):
        raise WorkforceContractError(f"{name}_invalid")
    return text


def _identifier(value: Any, name: str, *, limit: int = 128) -> str:
    return _text(value, name, limit=limit)


def _confidence(value: Any, name: str = "confidence") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WorkforceContractError(f"{name}_invalid")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise WorkforceContractError(f"{name}_invalid")
    return number


def _texts(value: Any, name: str, *, limit: int = 32, width: int = 500) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise WorkforceContractError(f"{name}_invalid")
    values = tuple(str(item).strip()[:width] for item in value if str(item).strip())
    if len(values) > limit:
        raise WorkforceContractError(f"{name}_too_many")
    return values


def _utcnow() -> str:
    return datetime.now(UTC).isoformat()


def _fingerprint(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CapabilityRequirement:
    """One capability the mission needs, with its evidence and confidence."""

    capability: str
    necessity: str = "required"
    rationale: str = ""
    confidence: float = 0.5
    evidence_refs: tuple[str, ...] = ()
    task_ids: tuple[str, ...] = ()
    requested_tools: tuple[str, ...] = ()
    risk_class: str = "LOW"
    side_effect_class: str = "advisory_only"
    origin: str = "mission"
    schema_version: str = REQUIREMENT_SCHEMA

    def __post_init__(self) -> None:
        object.__setattr__(self, "capability", _capability(self.capability))
        if self.necessity not in NECESSITIES:
            raise WorkforceContractError("capability_necessity_invalid")
        if self.origin not in REQUIREMENT_ORIGINS:
            raise WorkforceContractError("requirement_origin_invalid")
        object.__setattr__(self, "rationale", _text(self.rationale, "requirement_rationale", limit=1000))
        object.__setattr__(self, "confidence", _confidence(self.confidence))
        evidence = _texts(self.evidence_refs, "requirement_evidence_refs", limit=24, width=500)
        if not evidence:
            raise WorkforceContractError("requirement_evidence_required")
        object.__setattr__(self, "evidence_refs", evidence)
        object.__setattr__(self, "task_ids", _texts(self.task_ids, "requirement_task_ids", limit=24, width=128))
        object.__setattr__(self, "requested_tools", _texts(self.requested_tools, "requirement_tools", limit=24, width=128))
        if self.risk_class not in RISK_CLASSES:
            raise WorkforceContractError("requirement_risk_class_invalid")
        if self.side_effect_class not in SIDE_EFFECT_CLASSES:
            raise WorkforceContractError("requirement_side_effect_class_invalid")
        if self.schema_version != REQUIREMENT_SCHEMA:
            raise WorkforceContractError("requirement_schema_unsupported")

    @property
    def blocking(self) -> bool:
        return self.necessity == "required"

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "capability": self.capability,
            "necessity": self.necessity,
            "confidence": round(self.confidence, 3),
            "task_ids": list(self.task_ids),
            "risk_class": self.risk_class,
            "origin": self.origin,
        }


@dataclass(frozen=True)
class MissionCapabilityProfile:
    """Structured mission understanding: what expertise the mission requires."""

    mission_id: str
    scope_type: str
    workspace_id: str | None
    objective: str
    requirements: tuple[CapabilityRequirement, ...]
    success_criteria: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    confidence: float = 0.5
    evidence_refs: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()
    inference_provider: str = "deterministic"
    inference_model: str | None = None
    inference_used: bool = False
    advisory_only: bool = True
    authority_granted: bool = False
    schema_version: str = PROFILE_SCHEMA

    def __post_init__(self) -> None:
        object.__setattr__(self, "mission_id", _identifier(self.mission_id, "mission_id"))
        if self.scope_type not in SCOPE_TYPES:
            raise WorkforceContractError("profile_scope_type_invalid")
        if self.scope_type == "workspace" and not str(self.workspace_id or "").strip():
            raise WorkforceContractError("workspace_profile_requires_workspace_id")
        if self.scope_type == "platform" and self.workspace_id is not None:
            raise WorkforceContractError("platform_profile_cannot_have_workspace_id")
        object.__setattr__(self, "objective", _text(self.objective, "mission_objective", limit=4000))
        if not isinstance(self.requirements, tuple) or any(
            not isinstance(item, CapabilityRequirement) for item in self.requirements
        ):
            raise WorkforceContractError("profile_requirements_invalid")
        seen: set[str] = set()
        for item in self.requirements:
            if item.capability in seen:
                raise WorkforceContractError("duplicate_capability_requirement")
            seen.add(item.capability)
        object.__setattr__(
            self, "success_criteria",
            _texts(self.success_criteria, "success_criteria", limit=24, width=500),
        )
        object.__setattr__(
            self, "constraints",
            _texts(self.constraints, "mission_constraints", limit=24, width=500),
        )
        object.__setattr__(self, "confidence", _confidence(self.confidence))
        object.__setattr__(
            self, "evidence_refs",
            _texts(self.evidence_refs, "profile_evidence_refs", limit=48, width=500),
        )
        object.__setattr__(
            self, "reason_codes",
            _texts(self.reason_codes, "profile_reason_codes", limit=32, width=120),
        )
        object.__setattr__(
            self, "inference_provider",
            _text(self.inference_provider, "profile_inference_provider", limit=80),
        )
        if self.inference_model is not None:
            object.__setattr__(
                self, "inference_model",
                _text(self.inference_model, "profile_inference_model", limit=120),
            )
        if not isinstance(self.inference_used, bool):
            raise WorkforceContractError("profile_inference_used_invalid")
        if self.advisory_only is not True or self.authority_granted is not False:
            raise WorkforceContractError("profile_authority_contract_invalid")
        if self.schema_version != PROFILE_SCHEMA:
            raise WorkforceContractError("profile_schema_unsupported")

    @property
    def required_capabilities(self) -> tuple[str, ...]:
        return tuple(item.capability for item in self.requirements if item.necessity == "required")

    @property
    def optional_capabilities(self) -> tuple[str, ...]:
        return tuple(item.capability for item in self.requirements if item.necessity == "optional")

    def requirement(self, capability: str) -> CapabilityRequirement | None:
        return next((item for item in self.requirements if item.capability == capability), None)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "objective": self.objective[:240],
            "required_capabilities": list(self.required_capabilities),
            "optional_capabilities": list(self.optional_capabilities),
            "confidence": round(self.confidence, 3),
            "reason_codes": list(self.reason_codes),
            "inference": {
                "provider": self.inference_provider,
                "model": self.inference_model,
                "used": self.inference_used,
            },
            "authority": "advisory_only",
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class CapabilityDescriptor:
    """A capability observed in a trusted source; discovery is not permission."""

    capability: str
    engine_id: str
    source: str = "adapter_registry"
    scope_type: str = "unclassified"
    registered: bool = True
    executable: bool = True
    trust_level: str = "trusted"
    policy_allowed: bool | None = None
    side_effect_class: str = "advisory_only"
    risk_class: str = "LOW"
    allowed_tools: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    confidence: float = 0.8

    def __post_init__(self) -> None:
        object.__setattr__(self, "capability", _capability(self.capability))
        object.__setattr__(self, "engine_id", _identifier(self.engine_id, "engine_id", limit=100))
        object.__setattr__(self, "source", _text(self.source, "descriptor_source", limit=64))
        if self.scope_type not in SCOPE_TYPES | {"unclassified"}:
            raise WorkforceContractError("descriptor_scope_type_invalid")
        if self.trust_level not in TRUST_LEVELS:
            raise WorkforceContractError("descriptor_trust_level_invalid")
        if self.policy_allowed is not None and not isinstance(self.policy_allowed, bool):
            raise WorkforceContractError("descriptor_policy_allowed_invalid")
        if self.side_effect_class not in SIDE_EFFECT_CLASSES:
            raise WorkforceContractError("descriptor_side_effect_class_invalid")
        if self.risk_class not in RISK_CLASSES:
            raise WorkforceContractError("descriptor_risk_class_invalid")
        object.__setattr__(
            self, "allowed_tools",
            _texts(self.allowed_tools, "descriptor_allowed_tools", limit=32, width=128),
        )
        object.__setattr__(
            self, "evidence_refs",
            _texts(self.evidence_refs, "descriptor_evidence_refs", limit=24, width=500),
        )
        object.__setattr__(self, "confidence", _confidence(self.confidence))

    @property
    def selectable(self) -> bool:
        return (
            self.registered
            and self.executable
            and self.trust_level == "trusted"
            and self.policy_allowed is not False
            and self.side_effect_class == "advisory_only"
        )


@dataclass(frozen=True)
class CapabilityMatch:
    capability: str
    support: str
    descriptors: tuple[CapabilityDescriptor, ...] = ()
    confidence: float = 0.0
    reason_codes: tuple[str, ...] = ()
    policy_allowed: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "capability", _capability(self.capability))
        if self.support not in {"full", "none"}:
            raise WorkforceContractError("capability_match_support_invalid")
        if not isinstance(self.descriptors, tuple) or any(
            not isinstance(item, CapabilityDescriptor) for item in self.descriptors
        ):
            raise WorkforceContractError("capability_match_descriptors_invalid")
        object.__setattr__(self, "confidence", _confidence(self.confidence))
        object.__setattr__(
            self, "reason_codes",
            _texts(self.reason_codes, "match_reason_codes", limit=16, width=120),
        )

    @property
    def best_descriptor(self) -> CapabilityDescriptor | None:
        return self.descriptors[0] if self.descriptors else None


@dataclass(frozen=True)
class CapabilityGap:
    capability: str
    necessity: str
    kind: str
    blocking: bool
    confidence: float
    evidence_refs: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()
    safe_next_steps: tuple[str, ...] = ()
    task_ids: tuple[str, ...] = ()
    origin: str = "catalogue"

    def __post_init__(self) -> None:
        object.__setattr__(self, "capability", _capability(self.capability))
        if self.necessity not in NECESSITIES:
            raise WorkforceContractError("gap_necessity_invalid")
        if self.kind not in GAP_KINDS:
            raise WorkforceContractError("gap_kind_invalid")
        if self.origin not in GAP_ORIGINS:
            raise WorkforceContractError("gap_origin_invalid")
        if not isinstance(self.blocking, bool):
            raise WorkforceContractError("gap_blocking_invalid")
        object.__setattr__(self, "confidence", _confidence(self.confidence))
        object.__setattr__(
            self, "evidence_refs",
            _texts(self.evidence_refs, "gap_evidence_refs", limit=24, width=500),
        )
        object.__setattr__(
            self, "reason_codes",
            _texts(self.reason_codes, "gap_reason_codes", limit=16, width=120),
        )
        object.__setattr__(
            self, "safe_next_steps",
            _texts(self.safe_next_steps, "gap_safe_next_steps", limit=8, width=300),
        )
        object.__setattr__(self, "task_ids", _texts(self.task_ids, "gap_task_ids", limit=24, width=128))

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "capability": self.capability,
            "kind": self.kind,
            "necessity": self.necessity,
            "blocking": self.blocking,
            "confidence": round(self.confidence, 3),
            "task_ids": list(self.task_ids),
            "next_steps": list(self.safe_next_steps),
            "origin": self.origin,
        }


@dataclass(frozen=True)
class RoleManifest:
    """A temporary specialist role composed from an already-registered capability.

    This is a description, not an authorization. ``authority_scope`` is always
    advisory for synthesized roles; the runtime still re-checks registry,
    workspace policy and mission admission before spawning.
    """

    role_id: str
    mission_id: str
    workspace_id: str | None
    scope_type: str
    task_id: str
    name: str
    objective: str
    responsibilities: tuple[str, ...]
    primary_capability: str
    required_capabilities: tuple[str, ...]
    engine_id: str
    input_contract: str
    output_contract: str
    dependencies: tuple[str, ...] = ()
    supporting_capabilities: tuple[str, ...] = ()
    estimated_tokens: int = 1500
    max_seconds: int = 60
    risk_class: str = "LOW"
    side_effect_class: str = "advisory_only"
    allowed_tools: tuple[str, ...] = ()
    authority_scope: str = "advisory"
    trust_identity: str = ""
    source: str = "synthesized_from_registered_capability"
    evidence_refs: tuple[str, ...] = ()
    confidence: float = 0.5
    priority: int = 0
    advisory_only: bool = True
    authority_granted: bool = False
    schema_version: str = ROLE_SCHEMA
    fingerprint: str = ""

    def __post_init__(self) -> None:
        role_id = _text(self.role_id, "role_id", limit=128)
        if not _ROLE_ID_RE.fullmatch(role_id):
            raise WorkforceContractError("role_id_invalid")
        object.__setattr__(self, "role_id", role_id)
        object.__setattr__(self, "mission_id", _identifier(self.mission_id, "role_mission_id"))
        if self.scope_type not in SCOPE_TYPES:
            raise WorkforceContractError("role_scope_type_invalid")
        if self.scope_type == "workspace" and not str(self.workspace_id or "").strip():
            raise WorkforceContractError("workspace_role_requires_workspace_id")
        if self.scope_type == "platform" and self.workspace_id is not None:
            raise WorkforceContractError("platform_role_cannot_have_workspace_id")
        object.__setattr__(self, "task_id", _identifier(self.task_id, "role_task_id"))
        object.__setattr__(self, "name", _text(self.name, "role_name", limit=120))
        object.__setattr__(self, "objective", _text(self.objective, "role_objective", limit=2000))
        responsibilities = _texts(self.responsibilities, "role_responsibilities", limit=12, width=400)
        if not responsibilities:
            raise WorkforceContractError("role_responsibilities_required")
        object.__setattr__(self, "responsibilities", responsibilities)
        object.__setattr__(self, "primary_capability", _capability(self.primary_capability, "role_primary_capability"))
        required = tuple(_capability(item, "role_required_capability") for item in self.required_capabilities)
        if not required or self.primary_capability not in required:
            raise WorkforceContractError("role_required_capabilities_invalid")
        object.__setattr__(self, "required_capabilities", required)
        object.__setattr__(self, "engine_id", _identifier(self.engine_id, "role_engine_id", limit=100))
        object.__setattr__(self, "input_contract", _text(self.input_contract, "role_input_contract", limit=160))
        object.__setattr__(self, "output_contract", _text(self.output_contract, "role_output_contract", limit=160))
        object.__setattr__(
            self, "dependencies",
            _texts(self.dependencies, "role_dependencies", limit=24, width=128),
        )
        object.__setattr__(
            self, "supporting_capabilities",
            tuple(_capability(item, "role_supporting_capability") for item in self.supporting_capabilities),
        )
        if (
            isinstance(self.estimated_tokens, bool)
            or not isinstance(self.estimated_tokens, int)
            or not 100 <= self.estimated_tokens <= 3000
        ):
            raise WorkforceContractError("role_estimated_tokens_invalid")
        if (
            isinstance(self.max_seconds, bool)
            or not isinstance(self.max_seconds, int)
            or not 1 <= self.max_seconds <= 3600
        ):
            raise WorkforceContractError("role_max_seconds_invalid")
        if self.risk_class not in RISK_CLASSES:
            raise WorkforceContractError("role_risk_class_invalid")
        if self.side_effect_class not in SIDE_EFFECT_CLASSES:
            raise WorkforceContractError("role_side_effect_class_invalid")
        if self.side_effect_class != "advisory_only":
            raise WorkforceContractError("synthesized_role_must_be_advisory_only")
        object.__setattr__(
            self, "allowed_tools",
            _texts(self.allowed_tools, "role_allowed_tools", limit=32, width=128),
        )
        if self.authority_scope not in AUTHORITY_SCOPES:
            raise WorkforceContractError("role_authority_scope_invalid")
        if self.authority_scope != "advisory":
            raise WorkforceContractError("synthesized_role_authority_must_be_advisory")
        object.__setattr__(self, "trust_identity", _text(self.trust_identity or self.engine_id, "role_trust_identity", limit=100))
        object.__setattr__(self, "source", _text(self.source, "role_source", limit=80))
        object.__setattr__(
            self, "evidence_refs",
            _texts(self.evidence_refs, "role_evidence_refs", limit=24, width=500),
        )
        object.__setattr__(self, "confidence", _confidence(self.confidence))
        if isinstance(self.priority, bool) or not isinstance(self.priority, int):
            raise WorkforceContractError("role_priority_invalid")
        if self.advisory_only is not True or self.authority_granted is not False:
            raise WorkforceContractError("role_authority_contract_invalid")
        if self.schema_version != ROLE_SCHEMA:
            raise WorkforceContractError("role_schema_unsupported")
        computed = self.compute_fingerprint()
        if self.fingerprint and self.fingerprint != computed:
            raise WorkforceContractError("role_fingerprint_mismatch")
        object.__setattr__(self, "fingerprint", computed)

    def compute_fingerprint(self) -> str:
        return _fingerprint(
            {
                "role_id": self.role_id,
                "mission_id": self.mission_id,
                "workspace_id": self.workspace_id,
                "scope_type": self.scope_type,
                "task_id": self.task_id,
                "name": self.name,
                "objective": self.objective,
                "responsibilities": list(self.responsibilities),
                "primary_capability": self.primary_capability,
                "required_capabilities": list(self.required_capabilities),
                "supporting_capabilities": list(self.supporting_capabilities),
                "engine_id": self.engine_id,
                "input_contract": self.input_contract,
                "output_contract": self.output_contract,
                "dependencies": list(self.dependencies),
                "estimated_tokens": self.estimated_tokens,
                "max_seconds": self.max_seconds,
                "risk_class": self.risk_class,
                "side_effect_class": self.side_effect_class,
                "allowed_tools": list(self.allowed_tools),
                "authority_scope": self.authority_scope,
                "trust_identity": self.trust_identity,
                "source": self.source,
                "evidence_refs": list(self.evidence_refs),
                "confidence": round(self.confidence, 6),
                "priority": self.priority,
            }
        )

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "role_id": self.role_id,
            "name": self.name,
            "task_id": self.task_id,
            "engine_id": self.engine_id,
            "capability": self.primary_capability,
            "responsibilities": list(self.responsibilities),
            "estimated_tokens": self.estimated_tokens,
            "risk_class": self.risk_class,
            "authority": "advisory",
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class WorkforceDesign:
    design_id: str
    profile: MissionCapabilityProfile
    roles: tuple[RoleManifest, ...]
    gaps: tuple[CapabilityGap, ...]
    status: str
    catalogue_fingerprint: str
    reason_codes: tuple[str, ...] = ()
    deferred_roles: tuple[RoleManifest, ...] = ()
    estimated_tokens: int = 0
    confidence: float = 0.0
    replans_used: int = 0
    max_replans: int = 1
    created_at: str = field(default_factory=_utcnow)
    advisory_only: bool = True
    authority_granted: bool = False
    execution_requested: bool = False
    schema_version: str = DESIGN_SCHEMA

    def __post_init__(self) -> None:
        object.__setattr__(self, "design_id", _text(self.design_id, "design_id", limit=128))
        if not isinstance(self.profile, MissionCapabilityProfile):
            raise WorkforceContractError("design_profile_required")
        for name in ("roles", "deferred_roles", "gaps"):
            value = getattr(self, name)
            if not isinstance(value, tuple):
                raise WorkforceContractError(f"design_{name}_invalid")
        if any(not isinstance(item, RoleManifest) for item in self.roles + self.deferred_roles):
            raise WorkforceContractError("design_roles_invalid")
        if any(not isinstance(item, CapabilityGap) for item in self.gaps):
            raise WorkforceContractError("design_gaps_invalid")
        if self.status not in DESIGN_STATUSES:
            raise WorkforceContractError("design_status_invalid")
        object.__setattr__(self, "catalogue_fingerprint", _text(self.catalogue_fingerprint, "catalogue_fingerprint", limit=80))
        object.__setattr__(
            self, "reason_codes",
            _texts(self.reason_codes, "design_reason_codes", limit=32, width=120),
        )
        if (
            isinstance(self.estimated_tokens, bool)
            or not isinstance(self.estimated_tokens, int)
            or self.estimated_tokens < 0
        ):
            raise WorkforceContractError("design_estimated_tokens_invalid")
        object.__setattr__(self, "confidence", _confidence(self.confidence))
        if (
            isinstance(self.replans_used, bool)
            or not isinstance(self.replans_used, int)
            or not 0 <= self.replans_used <= 3
        ):
            raise WorkforceContractError("design_replans_used_invalid")
        if (
            isinstance(self.max_replans, bool)
            or not isinstance(self.max_replans, int)
            or not 0 <= self.max_replans <= 3
        ):
            raise WorkforceContractError("design_max_replans_invalid")
        if self.advisory_only is not True or self.authority_granted is not False:
            raise WorkforceContractError("design_authority_contract_invalid")
        if self.execution_requested is not False:
            raise WorkforceContractError("design_cannot_request_execution")
        if self.schema_version != DESIGN_SCHEMA:
            raise WorkforceContractError("design_schema_unsupported")

    @property
    def all_roles(self) -> tuple[RoleManifest, ...]:
        return self.roles + self.deferred_roles

    @property
    def blocking_gaps(self) -> tuple[CapabilityGap, ...]:
        return tuple(item for item in self.gaps if item.blocking)

    def to_operator_view(self) -> dict[str, Any]:
        headline = {
            "READY": f"Workforce ready: {len(self.roles)} specialist role(s)",
            "PARTIAL": f"Workforce partially ready: {len(self.roles)} role(s), {len(self.blocking_gaps)} blocking gap(s)",
            "BLOCKED": "Workforce blocked by policy, authority, tool or budget constraints",
            "UNSUPPORTED": "Mission requires a capability that is not registered",
            "NEEDS_REVIEW": "Mission capability requirements could not be resolved",
        }[self.status]
        return {
            "status": self.status,
            "headline": headline,
            "design_id": self.design_id,
            "mission_id": self.profile.mission_id,
            "required_capabilities": list(self.profile.required_capabilities),
            # Preserve the full advisory understanding envelope so operators can
            # distinguish deterministic fallback, model inference, and unresolved
            # or rejected capability proposals without inspecting internal logs.
            "understanding": self.profile.to_operator_view(),
            "capability_requirements": [
                item.to_operator_view() for item in self.profile.requirements
            ],
            "evidence_refs": list(self.profile.evidence_refs),
            "role_count": len(self.roles),
            "deferred_role_count": len(self.deferred_roles),
            "roles": [item.to_operator_view() for item in self.roles],
            "gaps": [item.to_operator_view() for item in self.gaps],
            "reason_codes": list(self.reason_codes),
            "estimated_tokens": self.estimated_tokens,
            "confidence": round(self.confidence, 3),
            "replans_used": self.replans_used,
            "max_replans": self.max_replans,
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "execution_started": False,
        }


@dataclass(frozen=True)
class RoleValidation:
    role_id: str
    allowed: bool
    reason_codes: tuple[str, ...] = ()
    checks: Mapping[str, bool] = field(default_factory=dict)
    detail: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "role_id", _text(self.role_id, "role_validation_role_id", limit=128))
        if not isinstance(self.allowed, bool):
            raise WorkforceContractError("role_validation_allowed_invalid")
        object.__setattr__(
            self, "reason_codes",
            _texts(self.reason_codes, "role_validation_reason_codes", limit=16, width=120),
        )
        if not isinstance(self.checks, Mapping):
            raise WorkforceContractError("role_validation_checks_invalid")
        object.__setattr__(self, "detail", _text(self.detail, "role_validation_detail", limit=500, allow_empty=True))

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "role_id": self.role_id,
            "allowed": self.allowed,
            "reason_codes": list(self.reason_codes),
            "failed_checks": [key for key, value in self.checks.items() if not value],
        }


@dataclass(frozen=True)
class WorkforceValidation:
    allowed: bool
    status: str
    validated_roles: tuple[RoleManifest, ...]
    blocked_roles: tuple[RoleValidation, ...]
    reason_codes: tuple[str, ...] = ()
    budget_remaining_tokens: int = 0
    checked_at: str = field(default_factory=_utcnow)
    advisory_only: bool = True
    authority_granted: bool = False
    execution_requested: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise WorkforceContractError("validation_allowed_invalid")
        if self.status not in VALIDATION_STATUSES:
            raise WorkforceContractError("validation_status_invalid")
        if not isinstance(self.validated_roles, tuple) or any(
            not isinstance(item, RoleManifest) for item in self.validated_roles
        ):
            raise WorkforceContractError("validation_roles_invalid")
        if not isinstance(self.blocked_roles, tuple) or any(
            not isinstance(item, RoleValidation) for item in self.blocked_roles
        ):
            raise WorkforceContractError("validation_blocked_roles_invalid")
        object.__setattr__(
            self, "reason_codes",
            _texts(self.reason_codes, "validation_reason_codes", limit=32, width=120),
        )
        if (
            isinstance(self.budget_remaining_tokens, bool)
            or not isinstance(self.budget_remaining_tokens, int)
        ):
            raise WorkforceContractError("validation_budget_remaining_invalid")
        if self.advisory_only is not True or self.authority_granted is not False:
            raise WorkforceContractError("validation_authority_contract_invalid")
        if self.execution_requested is not False:
            raise WorkforceContractError("validation_cannot_request_execution")

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "allowed": self.allowed,
            "validated_role_count": len(self.validated_roles),
            "blocked_role_count": len(self.blocked_roles),
            "blocked_roles": [item.to_operator_view() for item in self.blocked_roles],
            "reason_codes": list(self.reason_codes),
            "budget_remaining_tokens": self.budget_remaining_tokens,
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "execution_started": False,
        }


@dataclass(frozen=True)
class WorkforceOutcome:
    role_id: str
    task_id: str
    capability: str
    engine_id: str
    agent_id: str
    status: str
    summary: str = ""
    evidence_refs: tuple[str, ...] = ()
    confidence: float | None = None

    def __post_init__(self) -> None:
        for name in ("role_id", "task_id", "engine_id", "agent_id"):
            object.__setattr__(self, name, _identifier(getattr(self, name), f"outcome_{name}"))
        object.__setattr__(self, "capability", _capability(self.capability))
        if self.status not in OUTCOME_STATUSES:
            raise WorkforceContractError("outcome_status_invalid")
        object.__setattr__(self, "summary", _text(self.summary, "outcome_summary", limit=2000, allow_empty=True))
        object.__setattr__(
            self, "evidence_refs",
            _texts(self.evidence_refs, "outcome_evidence_refs", limit=24, width=500),
        )
        if self.confidence is not None:
            object.__setattr__(self, "confidence", _confidence(self.confidence, "outcome_confidence"))

    @property
    def evidence_backed(self) -> bool:
        return self.status in {"completed", "partial"} and bool(self.evidence_refs)

    @classmethod
    def from_agent_record(cls, agent_id: str, record: Mapping[str, Any]) -> WorkforceOutcome:
        contribution = record.get("contribution") or {}
        if not isinstance(contribution, Mapping):
            contribution = {}
        evidence = tuple(
            str(item.get("ref") or "").strip()
            for item in (contribution.get("evidence") or ())
            if isinstance(item, Mapping) and str(item.get("ref") or "").strip()
        )
        status = str(contribution.get("status") or record.get("status") or "unavailable")
        if status not in OUTCOME_STATUSES:
            status = "outcome_unknown"
        confidence = contribution.get("confidence")
        if confidence is not None:
            try:
                confidence = _confidence(confidence, "outcome_confidence")
            except WorkforceContractError:
                confidence = None
        return cls(
            role_id=str(agent_id),
            task_id=str(record.get("task_id") or ""),
            capability=str(record.get("capability") or ""),
            engine_id=str(record.get("engine_id") or ""),
            agent_id=str(agent_id),
            status=status,
            summary=str(contribution.get("summary") or "")[:2000],
            evidence_refs=evidence,
            confidence=confidence,
        )

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "role_id": self.role_id,
            "task_id": self.task_id,
            "capability": self.capability,
            "status": self.status,
            "evidence_count": len(self.evidence_refs),
            "confidence": round(self.confidence, 3) if self.confidence is not None else None,
        }


@dataclass(frozen=True)
class CompletionAssessment:
    mission_id: str
    status: str
    required_capabilities: tuple[str, ...]
    satisfied_capabilities: tuple[str, ...]
    missing_capabilities: tuple[str, ...]
    unsupported_capabilities: tuple[str, ...]
    blocked_capabilities: tuple[str, ...]
    reason_codes: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    confidence: float = 0.0
    advisory_only: bool = True
    authority_granted: bool = False
    schema_version: str = COMPLETION_SCHEMA

    def __post_init__(self) -> None:
        object.__setattr__(self, "mission_id", _identifier(self.mission_id, "completion_mission_id"))
        if self.status not in COMPLETION_STATUSES:
            raise WorkforceContractError("completion_status_invalid")
        for name in (
            "required_capabilities", "satisfied_capabilities", "missing_capabilities",
            "unsupported_capabilities", "blocked_capabilities", "reason_codes",
            "evidence_refs",
        ):
            object.__setattr__(
                self, name,
                _texts(getattr(self, name), f"completion_{name}", limit=48, width=500),
            )
        object.__setattr__(self, "confidence", _confidence(self.confidence))
        if self.advisory_only is not True or self.authority_granted is not False:
            raise WorkforceContractError("completion_authority_contract_invalid")
        if self.schema_version != COMPLETION_SCHEMA:
            raise WorkforceContractError("completion_schema_unsupported")

    def to_operator_view(self) -> dict[str, Any]:
        headline = {
            "COMPLETE": "Mission evidence covers every required capability",
            "PARTIAL": "Some required capabilities are not yet evidence-backed",
            "BLOCKED": "Mission is blocked by policy, authority, tool or budget constraints",
            "UNSUPPORTED": "Mission requires a capability that is not registered",
            "NEEDS_EVIDENCE": "No evidence-backed capability outcome is available yet",
        }[self.status]
        return {
            "status": self.status,
            "headline": headline,
            "mission_id": self.mission_id,
            "required_capabilities": list(self.required_capabilities),
            "satisfied_capabilities": list(self.satisfied_capabilities),
            "missing_capabilities": list(self.missing_capabilities),
            "unsupported_capabilities": list(self.unsupported_capabilities),
            "blocked_capabilities": list(self.blocked_capabilities),
            "reason_codes": list(self.reason_codes),
            "evidence_count": len(self.evidence_refs),
            "confidence": round(self.confidence, 3),
            "authority": "advisory_only",
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class WorkforceReplanDecision:
    allowed: bool
    status: str
    reason: str
    reason_codes: tuple[str, ...] = ()
    added_roles: tuple[RoleManifest, ...] = ()
    removed_roles: tuple[RoleManifest, ...] = ()
    gaps: tuple[CapabilityGap, ...] = ()
    replans_used: int = 0
    max_replans: int = 1
    requires_operator: bool = False
    evidence_refs: tuple[str, ...] = ()
    next_design: WorkforceDesign | None = None
    advisory_only: bool = True
    authority_granted: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise WorkforceContractError("replan_allowed_invalid")
        if self.status not in REPLAN_STATUSES:
            raise WorkforceContractError("replan_status_invalid")
        object.__setattr__(self, "reason", _text(self.reason, "replan_reason", limit=500))
        object.__setattr__(
            self, "reason_codes",
            _texts(self.reason_codes, "replan_reason_codes", limit=32, width=120),
        )
        if not isinstance(self.added_roles, tuple) or any(
            not isinstance(item, RoleManifest) for item in self.added_roles
        ):
            raise WorkforceContractError("replan_added_roles_invalid")
        if not isinstance(self.removed_roles, tuple) or any(
            not isinstance(item, RoleManifest) for item in self.removed_roles
        ):
            raise WorkforceContractError("replan_removed_roles_invalid")
        if not isinstance(self.gaps, tuple) or any(
            not isinstance(item, CapabilityGap) for item in self.gaps
        ):
            raise WorkforceContractError("replan_gaps_invalid")
        if (
            isinstance(self.replans_used, bool)
            or not isinstance(self.replans_used, int)
            or not 0 <= self.replans_used <= 3
        ):
            raise WorkforceContractError("replan_replans_used_invalid")
        if (
            isinstance(self.max_replans, bool)
            or not isinstance(self.max_replans, int)
            or not 0 <= self.max_replans <= 3
        ):
            raise WorkforceContractError("replan_max_replans_invalid")
        object.__setattr__(
            self, "evidence_refs",
            _texts(self.evidence_refs, "replan_evidence_refs", limit=32, width=500),
        )
        if self.next_design is not None and not isinstance(self.next_design, WorkforceDesign):
            raise WorkforceContractError("replan_next_design_invalid")
        if self.advisory_only is not True or self.authority_granted is not False:
            raise WorkforceContractError("replan_authority_contract_invalid")

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "allowed": self.allowed,
            "reason": self.reason,
            "reason_codes": list(self.reason_codes),
            "added_role_count": len(self.added_roles),
            "added_roles": [item.to_operator_view() for item in self.added_roles],
            "gaps": [item.to_operator_view() for item in self.gaps],
            "replans_used": self.replans_used,
            "max_replans": self.max_replans,
            "requires_operator": self.requires_operator,
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "execution_started": False,
        }


__all__ = [
    "AUTHORITY_SCOPES",
    "COMPLETION_SCHEMA",
    "COMPLETION_STATUSES",
    "DESIGN_SCHEMA",
    "DESIGN_STATUSES",
    "GAP_KINDS",
    "NECESSITIES",
    "OUTCOME_STATUSES",
    "PROFILE_SCHEMA",
    "REPLAN_STATUSES",
    "REQUIRED_GAP_KINDS",
    "REQUIREMENT_SCHEMA",
    "RISK_CLASSES",
    "ROLE_SCHEMA",
    "SCOPE_TYPES",
    "SIDE_EFFECT_CLASSES",
    "TRUST_LEVELS",
    "VALIDATION_STATUSES",
    "CapabilityDescriptor",
    "CapabilityGap",
    "CapabilityMatch",
    "CapabilityRequirement",
    "CompletionAssessment",
    "MissionCapabilityProfile",
    "RoleManifest",
    "RoleValidation",
    "WorkforceContractError",
    "WorkforceDesign",
    "WorkforceOutcome",
    "WorkforceReplanDecision",
    "WorkforceValidation",
]
