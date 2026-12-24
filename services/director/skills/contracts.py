"""Immutable contracts for the Director Dynamic Skill Ecosystem.

A skill is a versioned, reusable capability procedure bound to a real native
engine, an explicitly registered in-process function, or a governed handoff.
Nothing in this module spawns an agent, grants workspace permission, invokes a
tool, executes code or authorises publishing. Every contract here is a
description layer over the existing execution and authority boundaries.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

SKILL_MANIFEST_SCHEMA = "kdo.skill-manifest.v1"
# Bounded ceiling for a skill-bound worker wave. A multi-step chain whose
# declared per-step timeouts exceed the legacy 120s wave budget may run up to
# this ceiling. It never truncates a step timeout below its declaration; a chain
# that cannot fit is an explicit hold, never a silent fallback.
MAX_SKILL_WAVE_SECONDS = 300.0
SKILL_WAVE_BUDGET_MARGIN_SECONDS = 5.0
SKILL_PLAN_SCHEMA = "kdo.skill-plan.v1"
SKILL_EXECUTION_SCHEMA = "kdo.skill-execution.v1"
SKILL_OUTCOME_SCHEMA = "kdo.skill-outcome.v1"
SKILL_GAP_SCHEMA = "kdo.skill-gap.v1"

LIFECYCLE_STATES = ("DRAFT", "VALIDATED", "ACTIVE", "DEPRECATED", "DISABLED")
LIFECYCLE_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "DRAFT": frozenset({"VALIDATED", "DISABLED"}),
    "VALIDATED": frozenset({"ACTIVE", "DEPRECATED", "DISABLED"}),
    "ACTIVE": frozenset({"DEPRECATED", "DISABLED"}),
    "DEPRECATED": frozenset({"ACTIVE", "DISABLED"}),
    "DISABLED": frozenset({"VALIDATED", "DEPRECATED"}),
}

TRUST_BUILTIN = "builtin"
TRUST_TENANT = "tenant_verified"
TRUST_UNVERIFIED = "unverified"
TRUST_THIRD_PARTY = "third_party"
TRUST_LEVELS = (TRUST_BUILTIN, TRUST_TENANT, TRUST_UNVERIFIED, TRUST_THIRD_PARTY)
TRUSTED_LEVELS = frozenset({TRUST_BUILTIN, TRUST_TENANT})

ADAPTER_NATIVE = "native_adapter"
ADAPTER_IN_PROCESS = "in_process"
ADAPTER_GOVERNED_HANDOFF = "governed_handoff"
ADAPTER_KINDS = (ADAPTER_NATIVE, ADAPTER_IN_PROCESS, ADAPTER_GOVERNED_HANDOFF)

SIDE_EFFECT_ADVISORY = "advisory_only"
SIDE_EFFECT_READ_ONLY = "read_only"
SIDE_EFFECT_EXTERNAL_READ_ONLY = "external_read_only"
SIDE_EFFECT_INTERNAL_WRITE = "internal_write"
SIDE_EFFECT_EXTERNAL_ACTION = "external_action"
SIDE_EFFECT_CLASSES = (
    SIDE_EFFECT_ADVISORY,
    SIDE_EFFECT_READ_ONLY,
    SIDE_EFFECT_EXTERNAL_READ_ONLY,
    SIDE_EFFECT_INTERNAL_WRITE,
    SIDE_EFFECT_EXTERNAL_ACTION,
)
EXECUTABLE_SIDE_EFFECTS = frozenset(
    {SIDE_EFFECT_ADVISORY, SIDE_EFFECT_READ_ONLY, SIDE_EFFECT_EXTERNAL_READ_ONLY}
)
HANDOFF_SIDE_EFFECTS = frozenset({SIDE_EFFECT_INTERNAL_WRITE, SIDE_EFFECT_EXTERNAL_ACTION})

RISK_CLASSES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
FIELD_TYPES = ("string", "integer", "number", "boolean", "object", "array")

PLAN_READY = "READY"
PLAN_PARTIAL = "PARTIAL"
PLAN_BLOCKED = "BLOCKED"
PLAN_UNSUPPORTED = "UNSUPPORTED"
PLAN_STATUSES = (PLAN_READY, PLAN_PARTIAL, PLAN_BLOCKED, PLAN_UNSUPPORTED)

STEP_COMPLETED = "completed"
STEP_PARTIAL = "partial"
STEP_UNAVAILABLE = "unavailable"
STEP_FAILED = "failed"
STEP_OUTCOME_UNKNOWN = "outcome_unknown"
STEP_BLOCKED = "blocked"
STEP_SKIPPED = "skipped"
STEP_CANCELLED = "cancelled"
STEP_HANDOFF_REQUIRED = "handoff_required"

EXECUTION_COMPLETED = "completed"
EXECUTION_PARTIAL = "partial"
EXECUTION_FAILED = "failed"
EXECUTION_BLOCKED = "blocked"
EXECUTION_CANCELLED = "cancelled"
EXECUTION_OUTCOME_UNKNOWN = "outcome_unknown"

GAP_NO_ACTIVE_SKILL = "no_active_skill"
GAP_SKILL_DISABLED = "skill_disabled"
GAP_SKILL_UNTRUSTED = "skill_untrusted"
GAP_VERSION_INCOMPATIBLE = "skill_version_incompatible"
GAP_DEPENDENCY_MISSING = "skill_dependency_missing"
GAP_BINDING_UNAVAILABLE = "skill_binding_unavailable"
GAP_SIDE_EFFECT_NOT_EXECUTABLE = "skill_side_effect_not_executable"
GAP_DEADLINE_EXCEEDED = "skill_deadline_exceeded"
GAP_DEPENDENCY_CYCLE = "skill_dependency_cycle"
GAP_CONSTRAINT_VIOLATION = "skill_constraint_violation"
GAP_WORKSPACE_MISMATCH = "skill_workspace_mismatch"
GAP_KINDS = (
    GAP_NO_ACTIVE_SKILL,
    GAP_SKILL_DISABLED,
    GAP_SKILL_UNTRUSTED,
    GAP_VERSION_INCOMPATIBLE,
    GAP_DEPENDENCY_MISSING,
    GAP_BINDING_UNAVAILABLE,
    GAP_SIDE_EFFECT_NOT_EXECUTABLE,
    GAP_DEADLINE_EXCEEDED,
    GAP_DEPENDENCY_CYCLE,
    GAP_CONSTRAINT_VIOLATION,
    GAP_WORKSPACE_MISMATCH,
)

_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_SKILL_ID = re.compile(r"^[a-z][a-z0-9_.-]{2,127}$")
_CAPABILITY = re.compile(r"^[a-z][a-z0-9_.:-]{1,127}$")
_FIELD_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class SkillContractError(ValueError):
    """A skill contract was malformed or internally inconsistent."""


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


def _text(value: Any, name: str, *, limit: int = 4000, allow_empty: bool = False) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw and not allow_empty:
        raise SkillContractError(f"{name}_required")
    if len(raw) > limit:
        raise SkillContractError(f"{name}_too_long")
    return raw


def _identifier(value: Any, name: str, *, pattern: re.Pattern[str], limit: int = 128) -> str:
    raw = _text(value, name, limit=limit)
    if not pattern.fullmatch(raw):
        raise SkillContractError(f"{name}_invalid")
    return raw


def _capability(value: Any, name: str = "capability") -> str:
    return _identifier(value, name, pattern=_CAPABILITY)


def _semver(value: Any, name: str) -> str:
    raw = _text(value, name, limit=32)
    if not _SEMVER.fullmatch(raw):
        raise SkillContractError(f"{name}_invalid")
    return raw


def version_tuple(value: str) -> tuple[int, int, int]:
    match = _SEMVER.fullmatch(str(value or ""))
    if not match:
        raise SkillContractError("semver_invalid")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def version_satisfies(version: str, constraint: str) -> bool:
    """Return True when ``version`` satisfies ``constraint``.

    ``constraint`` is a comma-separated set of ``>=``, ``<=``, ``>``, ``<``,
    ``==`` or ``=`` clauses. An empty constraint accepts any version.
    """
    candidate = version_tuple(version)
    text = str(constraint or "").strip()
    if not text or text == "*":
        return True
    for clause in text.split(","):
        part = clause.strip()
        if not part:
            continue
        for operator in (">=", "<=", "==", ">", "<", "="):
            if part.startswith(operator):
                expected = version_tuple(part[len(operator) :].strip())
                if operator in (">=",):
                    ok = candidate >= expected
                elif operator in ("<=",):
                    ok = candidate <= expected
                elif operator in (">",):
                    ok = candidate > expected
                elif operator in ("<",):
                    ok = candidate < expected
                else:
                    ok = candidate == expected
                if not ok:
                    return False
                break
        else:
            if candidate != version_tuple(part):
                return False
    return True


def parse_skill_ref(reference: str) -> tuple[str, str]:
    """Split ``skill_id@constraint`` into ``(skill_id, constraint)``."""
    raw = _text(reference, "skill_reference", limit=256)
    if "@" in raw:
        skill_id, constraint = raw.split("@", 1)
        skill_id = skill_id.strip()
        constraint = constraint.strip()
    else:
        skill_id, constraint = raw, ""
    _identifier(skill_id, "skill_reference_id", pattern=_SKILL_ID)
    if constraint:
        # Validate every clause eagerly so a malformed constraint fails at
        # manifest registration, not at mission planning time.
        for clause in constraint.split(","):
            part = clause.strip()
            if not part:
                continue
            stripped = part
            for operator in (">=", "<=", "==", ">", "<", "="):
                if stripped.startswith(operator):
                    stripped = stripped[len(operator) :].strip()
                    break
            _semver(stripped, "skill_reference_constraint")
    return skill_id, constraint


def _fingerprint(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _bounded_number(value: Any, name: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SkillContractError(f"{name}_invalid")
    number = float(value)
    if not math.isfinite(number):
        raise SkillContractError(f"{name}_invalid")
    if minimum is not None and number < minimum:
        raise SkillContractError(f"{name}_out_of_range")
    return number


@dataclass(frozen=True)
class SkillField:
    """One typed field in a skill input or output contract."""

    name: str
    type: str
    required: bool = True
    description: str = ""
    enum: tuple[Any, ...] = ()
    min_length: int | None = None
    max_length: int | None = None
    minimum: float | None = None
    maximum: float | None = None
    max_items: int | None = None
    item_type: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _identifier(self.name, "skill_field_name", pattern=_FIELD_NAME, limit=64))
        if self.type not in FIELD_TYPES:
            raise SkillContractError("skill_field_type_invalid")
        if not isinstance(self.required, bool):
            raise SkillContractError("skill_field_required_invalid")
        object.__setattr__(self, "description", _text(self.description, "skill_field_description", limit=500, allow_empty=True))
        if self.enum:
            if not isinstance(self.enum, tuple):
                object.__setattr__(self, "enum", tuple(self.enum))
        for name in ("min_length", "max_length", "max_items"):
            value = getattr(self, name)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                raise SkillContractError(f"skill_field_{name}_invalid")
        if self.min_length is not None and self.max_length is not None and self.min_length > self.max_length:
            raise SkillContractError("skill_field_length_bounds_invalid")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise SkillContractError("skill_field_numeric_bounds_invalid")
        if self.item_type is not None and self.item_type not in FIELD_TYPES:
            raise SkillContractError("skill_field_item_type_invalid")

    def check(self, value: Any) -> str | None:
        """Return an error reason or None. Never mutates the value."""
        if value is None:
            return "null" if self.required else None
        if self.type == "string":
            if not isinstance(value, str):
                return "type"
            if self.min_length is not None and len(value) < self.min_length:
                return "min_length"
            if self.max_length is not None and len(value) > self.max_length:
                return "max_length"
        elif self.type == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                return "type"
        elif self.type == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                return "type"
        elif self.type == "boolean":
            if not isinstance(value, bool):
                return "type"
        elif self.type == "object":
            if not isinstance(value, Mapping):
                return "type"
        elif self.type == "array":
            if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
                return "type"
            if self.max_items is not None and len(value) > self.max_items:
                return "max_items"
            if self.item_type is not None:
                probe = SkillField(name="item", type=self.item_type, required=True)
                if any(probe.check(item) is not None for item in value):
                    return "item_type"
        if self.type in ("integer", "number"):
            number = float(value)
            if self.minimum is not None and number < self.minimum:
                return "minimum"
            if self.maximum is not None and number > self.maximum:
                return "maximum"
        if self.enum and value not in self.enum:
            return "enum"
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "required": self.required,
            "description": self.description,
            "enum": list(self.enum),
            "min_length": self.min_length,
            "max_length": self.max_length,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "max_items": self.max_items,
            "item_type": self.item_type,
        }


@dataclass(frozen=True)
class SchemaValidation:
    valid: bool
    errors: tuple[str, ...] = ()
    normalized: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"valid": self.valid, "errors": list(self.errors)}


@dataclass(frozen=True)
class SkillIOSchema:
    fields: tuple[SkillField, ...] = ()
    additional_properties: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.fields, tuple) or any(not isinstance(item, SkillField) for item in self.fields):
            raise SkillContractError("skill_io_fields_invalid")
        names = [item.name for item in self.fields]
        if len(names) != len(set(names)):
            raise SkillContractError("skill_io_duplicate_field")
        if not isinstance(self.additional_properties, bool):
            raise SkillContractError("skill_io_additional_properties_invalid")

    def validate(self, payload: Any) -> SchemaValidation:
        if not isinstance(payload, Mapping):
            return SchemaValidation(False, ("payload_not_mapping",), {})
        errors: list[str] = []
        for item in self.fields:
            if item.name not in payload:
                if item.required:
                    errors.append(f"{item.name}:missing")
                continue
            reason = item.check(payload[item.name])
            if reason:
                errors.append(f"{item.name}:{reason}")
        if not self.additional_properties:
            allowed = {item.name for item in self.fields}
            for key in payload:
                if key not in allowed:
                    errors.append(f"{key}:unexpected")
        return SchemaValidation(not errors, tuple(errors), dict(payload))

    def to_dict(self) -> dict[str, Any]:
        return {
            "fields": [item.to_dict() for item in self.fields],
            "additional_properties": self.additional_properties,
        }


@dataclass(frozen=True)
class SkillCompatibility:
    min_runtime: str = "1.0.0"
    max_runtime: str = "1.99.99"

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_runtime", _semver(self.min_runtime, "skill_min_runtime"))
        object.__setattr__(self, "max_runtime", _semver(self.max_runtime, "skill_max_runtime"))
        if version_tuple(self.min_runtime) > version_tuple(self.max_runtime):
            raise SkillContractError("skill_compatibility_bounds_invalid")

    def supports(self, runtime_version: str) -> bool:
        current = version_tuple(runtime_version)
        return version_tuple(self.min_runtime) <= current <= version_tuple(self.max_runtime)

    def to_dict(self) -> dict[str, Any]:
        return {"min_runtime": self.min_runtime, "max_runtime": self.max_runtime}


@dataclass(frozen=True)
class SkillProvenance:
    owner: str
    source: str
    created_at: str = field(default_factory=utcnow)
    reference: str = ""
    notes: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "owner", _text(self.owner, "skill_owner", limit=128))
        if self.source not in ("builtin", "tenant", "third_party"):
            raise SkillContractError("skill_provenance_source_invalid")
        object.__setattr__(self, "created_at", _text(self.created_at, "skill_created_at", limit=64))
        object.__setattr__(self, "reference", _text(self.reference, "skill_reference", limit=500, allow_empty=True))
        object.__setattr__(self, "notes", _text(self.notes, "skill_notes", limit=1000, allow_empty=True))

    def to_dict(self) -> dict[str, Any]:
        return {
            "owner": self.owner,
            "source": self.source,
            "created_at": self.created_at,
            "reference": self.reference,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class SkillBinding:
    adapter_kind: str
    engine_id: str
    capability: str
    input_contract: str
    output_contract: str
    tool_ids: tuple[str, ...] = ()
    handoff_path: str = ""

    def __post_init__(self) -> None:
        if self.adapter_kind not in ADAPTER_KINDS:
            raise SkillContractError("skill_binding_adapter_kind_invalid")
        object.__setattr__(self, "engine_id", _text(self.engine_id, "skill_binding_engine_id", limit=128))
        object.__setattr__(self, "capability", _capability(self.capability, "skill_binding_capability"))
        object.__setattr__(self, "input_contract", _text(self.input_contract, "skill_binding_input_contract", limit=160))
        object.__setattr__(self, "output_contract", _text(self.output_contract, "skill_binding_output_contract", limit=160))
        tools = tuple(str(item).strip() for item in (self.tool_ids or ()) if str(item).strip())
        if len(tools) > 32:
            raise SkillContractError("skill_binding_tools_too_many")
        object.__setattr__(self, "tool_ids", tools)
        object.__setattr__(self, "handoff_path", _text(self.handoff_path, "skill_binding_handoff_path", limit=300, allow_empty=True))

    @property
    def executable_by_skill_runtime(self) -> bool:
        return self.adapter_kind in (ADAPTER_NATIVE, ADAPTER_IN_PROCESS)

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter_kind": self.adapter_kind,
            "engine_id": self.engine_id,
            "capability": self.capability,
            "input_contract": self.input_contract,
            "output_contract": self.output_contract,
            "tool_ids": list(self.tool_ids),
            "handoff_path": self.handoff_path,
        }


@dataclass(frozen=True)
class SkillManifest:
    """A versioned, reusable capability procedure.

    The manifest describes what a skill can do and where it is bound. It never
    grants authority. ``lifecycle`` is the only mutable attribute and it changes
    only through an audited registry transition.
    """

    skill_id: str
    name: str
    description: str
    version: str
    capability: str
    capability_tags: tuple[str, ...]
    task_applicability: tuple[str, ...]
    inputs: SkillIOSchema
    outputs: SkillIOSchema
    binding: SkillBinding
    expected_evidence: tuple[str, ...]
    provenance: SkillProvenance
    trust_level: str
    side_effect_class: str
    risk_class: str
    workspace_id: str | None = None
    requires_skills: tuple[str, ...] = ()
    fallback_skill_ids: tuple[str, ...] = ()
    consumes_artifacts: tuple[str, ...] = ()
    produces_artifacts: tuple[str, ...] = ()
    timeout_seconds: float = 60.0
    max_concurrency: int = 1
    max_tokens: int = 4096
    compatibility: SkillCompatibility = field(default_factory=SkillCompatibility)
    lifecycle: str = "DRAFT"
    advisory_only: bool = True
    schema_version: str = SKILL_MANIFEST_SCHEMA
    fingerprint: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "skill_id", _identifier(self.skill_id, "skill_id", pattern=_SKILL_ID))
        object.__setattr__(self, "name", _text(self.name, "skill_name", limit=120))
        object.__setattr__(self, "description", _text(self.description, "skill_description", limit=2000))
        object.__setattr__(self, "version", _semver(self.version, "skill_version"))
        object.__setattr__(self, "capability", _capability(self.capability, "skill_capability"))
        tags = tuple(str(item).strip() for item in (self.capability_tags or ()) if str(item).strip())
        if not tags:
            raise SkillContractError("skill_capability_tags_required")
        object.__setattr__(self, "capability_tags", tags)
        applicability = tuple(str(item).strip() for item in (self.task_applicability or ()) if str(item).strip())
        if not applicability:
            raise SkillContractError("skill_task_applicability_required")
        object.__setattr__(self, "task_applicability", applicability)
        if not isinstance(self.inputs, SkillIOSchema) or not isinstance(self.outputs, SkillIOSchema):
            raise SkillContractError("skill_io_schema_invalid")
        if not isinstance(self.binding, SkillBinding):
            raise SkillContractError("skill_binding_invalid")
        if self.binding.capability != self.capability:
            raise SkillContractError("skill_binding_capability_mismatch")
        evidence = tuple(str(item).strip() for item in (self.expected_evidence or ()) if str(item).strip())
        if not evidence:
            raise SkillContractError("skill_expected_evidence_required")
        object.__setattr__(self, "expected_evidence", evidence)
        if not isinstance(self.provenance, SkillProvenance):
            raise SkillContractError("skill_provenance_invalid")
        if self.trust_level not in TRUST_LEVELS:
            raise SkillContractError("skill_trust_level_invalid")
        if self.side_effect_class not in SIDE_EFFECT_CLASSES:
            raise SkillContractError("skill_side_effect_class_invalid")
        if self.risk_class not in RISK_CLASSES:
            raise SkillContractError("skill_risk_class_invalid")
        workspace = str(self.workspace_id).strip() if self.workspace_id is not None else ""
        if self.trust_level == TRUST_BUILTIN:
            if workspace:
                raise SkillContractError("builtin_skill_must_be_global")
            object.__setattr__(self, "workspace_id", None)
        else:
            if not workspace:
                raise SkillContractError("tenant_skill_requires_workspace_id")
            object.__setattr__(self, "workspace_id", workspace[:128])
        requires = tuple(str(item).strip() for item in (self.requires_skills or ()) if str(item).strip())
        for item in requires:
            parse_skill_ref(item)
        object.__setattr__(self, "requires_skills", requires)
        fallbacks = tuple(str(item).strip() for item in (self.fallback_skill_ids or ()) if str(item).strip())
        for item in fallbacks:
            fallback_id, _constraint = parse_skill_ref(item)
            if fallback_id == self.skill_id:
                raise SkillContractError("skill_cannot_fallback_to_itself")
        object.__setattr__(self, "fallback_skill_ids", fallbacks)
        consumes = tuple(str(item).strip().lower() for item in (self.consumes_artifacts or ()) if str(item).strip())
        produces = tuple(str(item).strip().lower() for item in (self.produces_artifacts or ()) if str(item).strip())
        overlap = set(consumes) & set(produces)
        if overlap:
            raise SkillContractError("skill_cannot_consume_its_own_artifact")
        object.__setattr__(self, "consumes_artifacts", consumes)
        object.__setattr__(self, "produces_artifacts", produces)
        object.__setattr__(self, "timeout_seconds", _bounded_number(self.timeout_seconds, "skill_timeout_seconds", minimum=0.001))
        if isinstance(self.max_concurrency, bool) or not isinstance(self.max_concurrency, int) or not 1 <= self.max_concurrency <= 64:
            raise SkillContractError("skill_max_concurrency_invalid")
        if isinstance(self.max_tokens, bool) or not isinstance(self.max_tokens, int) or not 0 <= self.max_tokens <= 1_000_000:
            raise SkillContractError("skill_max_tokens_invalid")
        if not isinstance(self.compatibility, SkillCompatibility):
            raise SkillContractError("skill_compatibility_invalid")
        if self.lifecycle not in LIFECYCLE_STATES:
            raise SkillContractError("skill_lifecycle_invalid")
        if not isinstance(self.advisory_only, bool):
            raise SkillContractError("skill_advisory_only_invalid")
        if self.schema_version != SKILL_MANIFEST_SCHEMA:
            raise SkillContractError("skill_schema_unsupported")
        if self.binding.adapter_kind == ADAPTER_GOVERNED_HANDOFF:
            if self.side_effect_class not in HANDOFF_SIDE_EFFECTS:
                raise SkillContractError("governed_handoff_requires_write_side_effect")
            if self.advisory_only:
                raise SkillContractError("governed_handoff_cannot_be_advisory_only")
        else:
            if self.side_effect_class not in EXECUTABLE_SIDE_EFFECTS:
                raise SkillContractError("executable_skill_requires_safe_side_effect")
            if not self.advisory_only:
                raise SkillContractError("executable_skill_must_be_advisory_only")
        computed = self.compute_fingerprint()
        if self.fingerprint and self.fingerprint != computed:
            raise SkillContractError("skill_fingerprint_mismatch")
        object.__setattr__(self, "fingerprint", computed)

    def compute_fingerprint(self) -> str:
        payload = {
            "schema_version": self.schema_version,
            "skill_id": self.skill_id,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "capability": self.capability,
            "capability_tags": list(self.capability_tags),
            "task_applicability": list(self.task_applicability),
            "inputs": self.inputs.to_dict(),
            "outputs": self.outputs.to_dict(),
            "binding": self.binding.to_dict(),
            "expected_evidence": list(self.expected_evidence),
            "provenance": self.provenance.to_dict(),
            "trust_level": self.trust_level,
            "side_effect_class": self.side_effect_class,
            "risk_class": self.risk_class,
            "workspace_id": self.workspace_id,
            "requires_skills": list(self.requires_skills),
            "fallback_skill_ids": list(self.fallback_skill_ids),
            "consumes_artifacts": list(self.consumes_artifacts),
            "produces_artifacts": list(self.produces_artifacts),
            "timeout_seconds": round(float(self.timeout_seconds), 6),
            "max_concurrency": self.max_concurrency,
            "max_tokens": self.max_tokens,
            "compatibility": self.compatibility.to_dict(),
            "advisory_only": self.advisory_only,
        }
        return _fingerprint(payload)

    @property
    def key(self) -> tuple[str, str]:
        return (self.skill_id, self.version)

    @property
    def active(self) -> bool:
        return self.lifecycle == "ACTIVE"

    @property
    def trusted(self) -> bool:
        return self.trust_level in TRUSTED_LEVELS

    @property
    def executable(self) -> bool:
        return (
            self.lifecycle == "ACTIVE"
            and self.binding.executable_by_skill_runtime
            and self.side_effect_class in EXECUTABLE_SIDE_EFFECTS
            and self.advisory_only
        )

    @property
    def requires_governed_handoff(self) -> bool:
        return self.binding.adapter_kind == ADAPTER_GOVERNED_HANDOFF

    def with_lifecycle(self, target: str) -> "SkillManifest":
        if target not in LIFECYCLE_STATES:
            raise SkillContractError("skill_lifecycle_invalid")
        return replace(self, lifecycle=target, fingerprint="")

    def to_operator_view(self, *, include_schemas: bool = True) -> dict[str, Any]:
        view: dict[str, Any] = {
            "skill_id": self.skill_id,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "capability": self.capability,
            "capability_tags": list(self.capability_tags),
            "task_applicability": list(self.task_applicability),
            "lifecycle": self.lifecycle,
            "trust_level": self.trust_level,
            "side_effect_class": self.side_effect_class,
            "risk_class": self.risk_class,
            "workspace_id": self.workspace_id,
            "requires_skills": list(self.requires_skills),
            "fallback_skill_ids": list(self.fallback_skill_ids),
            "consumes_artifacts": list(self.consumes_artifacts),
            "produces_artifacts": list(self.produces_artifacts),
            "expected_evidence": list(self.expected_evidence),
            "timeout_seconds": self.timeout_seconds,
            "max_concurrency": self.max_concurrency,
            "max_tokens": self.max_tokens,
            "binding": self.binding.to_dict(),
            "compatibility": self.compatibility.to_dict(),
            "provenance": self.provenance.to_dict(),
            "fingerprint": self.fingerprint,
            "executable": self.executable,
            "requires_governed_handoff": self.requires_governed_handoff,
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "publish_permitted": False,
        }
        if include_schemas:
            view["inputs"] = self.inputs.to_dict()
            view["outputs"] = self.outputs.to_dict()
        return view


@dataclass(frozen=True)
class SkillRequirement:
    """One capability a mission or task needs, in skill-planner terms."""

    capability: str
    necessity: str = "required"
    task_id: str = ""
    objective: str = ""
    inputs: Mapping[str, Any] = field(default_factory=dict)
    evidence_refs: tuple[str, ...] = ()
    origin: str = "mission"

    def __post_init__(self) -> None:
        object.__setattr__(self, "capability", _capability(self.capability))
        if self.necessity not in ("required", "optional"):
            raise SkillContractError("skill_requirement_necessity_invalid")
        object.__setattr__(self, "task_id", _text(self.task_id, "skill_requirement_task_id", limit=128, allow_empty=True))
        object.__setattr__(self, "objective", _text(self.objective, "skill_requirement_objective", limit=2000, allow_empty=True))
        if not isinstance(self.inputs, Mapping):
            raise SkillContractError("skill_requirement_inputs_invalid")
        refs = tuple(str(item).strip() for item in (self.evidence_refs or ()) if str(item).strip())
        object.__setattr__(self, "evidence_refs", refs)
        object.__setattr__(self, "origin", _text(self.origin, "skill_requirement_origin", limit=64, allow_empty=True) or "mission")

    @property
    def blocking(self) -> bool:
        return self.necessity == "required"

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "capability": self.capability,
            "necessity": self.necessity,
            "task_id": self.task_id,
            "origin": self.origin,
        }


@dataclass(frozen=True)
class SkillGapProposal:
    """A structured proposal when no active skill fits. Never an auto-spawn."""

    capability: str
    suggested_skill_id: str = ""
    engine_candidates: tuple[str, ...] = ()
    required_inputs: tuple[str, ...] = ()
    required_outputs: tuple[str, ...] = ()
    safe_next_steps: tuple[str, ...] = ()
    trust_requirement: str = TRUST_TENANT

    @property
    def auto_spawned(self) -> bool:
        return False

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "capability": self.capability,
            "suggested_skill_id": self.suggested_skill_id,
            "engine_candidates": list(self.engine_candidates),
            "required_inputs": list(self.required_inputs),
            "required_outputs": list(self.required_outputs),
            "safe_next_steps": list(self.safe_next_steps),
            "trust_requirement": self.trust_requirement,
            "auto_spawned": False,
            "authority": "advisory_only",
        }


@dataclass(frozen=True)
class SkillGap:
    capability: str
    kind: str
    blocking: bool
    reason_codes: tuple[str, ...]
    proposal: SkillGapProposal
    task_id: str = ""
    schema_version: str = SKILL_GAP_SCHEMA

    def __post_init__(self) -> None:
        object.__setattr__(self, "capability", _capability(self.capability))
        if self.kind not in GAP_KINDS:
            raise SkillContractError("skill_gap_kind_invalid")
        if not isinstance(self.blocking, bool):
            raise SkillContractError("skill_gap_blocking_invalid")
        object.__setattr__(self, "reason_codes", tuple(sorted({str(item) for item in self.reason_codes if str(item)})))
        if not isinstance(self.proposal, SkillGapProposal):
            raise SkillContractError("skill_gap_proposal_invalid")
        object.__setattr__(self, "task_id", _text(self.task_id, "skill_gap_task_id", limit=128, allow_empty=True))
        if self.schema_version != SKILL_GAP_SCHEMA:
            raise SkillContractError("skill_gap_schema_unsupported")

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "capability": self.capability,
            "kind": self.kind,
            "blocking": self.blocking,
            "reason_codes": list(self.reason_codes),
            "task_id": self.task_id,
            "proposal": self.proposal.to_operator_view(),
            "authority": "advisory_only",
        }


@dataclass(frozen=True)
class SkillPlanStep:
    step_id: str
    skill_id: str
    skill_version: str
    engine_id: str
    capability: str
    adapter_kind: str
    side_effect_class: str
    advisory_only: bool
    role: str
    task_id: str
    depends_on: tuple[str, ...]
    inputs: Mapping[str, Any]
    consumes: tuple[str, ...]
    produces: tuple[str, ...]
    expected_evidence: tuple[str, ...]
    timeout_seconds: float
    agent_id: str
    parallel_group: int
    selection_reason: str
    fallback_skill_id: str = ""

    def __post_init__(self) -> None:
        for name in ("step_id", "skill_id", "skill_version", "engine_id", "capability", "role", "agent_id"):
            object.__setattr__(self, name, _text(getattr(self, name), f"skill_plan_step_{name}", limit=128))
        if self.adapter_kind not in ADAPTER_KINDS:
            raise SkillContractError("skill_plan_step_adapter_kind_invalid")
        if self.side_effect_class not in SIDE_EFFECT_CLASSES:
            raise SkillContractError("skill_plan_step_side_effect_invalid")
        if not isinstance(self.advisory_only, bool):
            raise SkillContractError("skill_plan_step_advisory_only_invalid")
        object.__setattr__(self, "task_id", _text(self.task_id, "skill_plan_step_task_id", limit=128, allow_empty=True))
        object.__setattr__(self, "depends_on", tuple(str(item) for item in self.depends_on))
        if not isinstance(self.inputs, Mapping):
            raise SkillContractError("skill_plan_step_inputs_invalid")
        object.__setattr__(self, "consumes", tuple(str(item) for item in self.consumes))
        object.__setattr__(self, "produces", tuple(str(item) for item in self.produces))
        object.__setattr__(self, "expected_evidence", tuple(str(item) for item in self.expected_evidence))
        object.__setattr__(self, "timeout_seconds", _bounded_number(self.timeout_seconds, "skill_plan_step_timeout", minimum=0.001))
        if isinstance(self.parallel_group, bool) or not isinstance(self.parallel_group, int) or self.parallel_group < 0:
            raise SkillContractError("skill_plan_step_parallel_group_invalid")
        object.__setattr__(self, "selection_reason", _text(self.selection_reason, "skill_plan_step_selection_reason", limit=500, allow_empty=True))
        object.__setattr__(self, "fallback_skill_id", _text(self.fallback_skill_id, "skill_plan_step_fallback", limit=128, allow_empty=True))

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "skill_id": self.skill_id,
            "skill_version": self.skill_version,
            "engine_id": self.engine_id,
            "capability": self.capability,
            "adapter_kind": self.adapter_kind,
            "side_effect_class": self.side_effect_class,
            "advisory_only": self.advisory_only,
            "role": self.role,
            "task_id": self.task_id,
            "depends_on": list(self.depends_on),
            "consumes": list(self.consumes),
            "produces": list(self.produces),
            "expected_evidence": list(self.expected_evidence),
            "timeout_seconds": self.timeout_seconds,
            "agent_id": self.agent_id,
            "parallel_group": self.parallel_group,
            "selection_reason": self.selection_reason,
            "fallback_skill_id": self.fallback_skill_id,
        }


@dataclass(frozen=True)
class SkillConstraints:
    knowledge_base_only: bool = True
    allow_external_research: bool = False
    max_steps: int = 8
    max_parallel: int = 4
    allowed_side_effect_classes: tuple[str, ...] = (
        SIDE_EFFECT_ADVISORY,
        SIDE_EFFECT_READ_ONLY,
        SIDE_EFFECT_EXTERNAL_READ_ONLY,
    )

    def __post_init__(self) -> None:
        for name in ("knowledge_base_only", "allow_external_research"):
            if not isinstance(getattr(self, name), bool):
                raise SkillContractError(f"skill_constraints_{name}_invalid")
        for name in ("max_steps", "max_parallel"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 32:
                raise SkillContractError(f"skill_constraints_{name}_invalid")
        if self.max_parallel > self.max_steps:
            raise SkillContractError("skill_constraints_parallel_exceeds_steps")
        allowed = tuple(str(item) for item in self.allowed_side_effect_classes)
        if any(item not in SIDE_EFFECT_CLASSES for item in allowed):
            raise SkillContractError("skill_constraints_side_effect_invalid")
        object.__setattr__(self, "allowed_side_effect_classes", allowed)

    def permits(self, manifest: SkillManifest) -> bool:
        if manifest.side_effect_class == SIDE_EFFECT_EXTERNAL_READ_ONLY:
            return self.allow_external_research
        if manifest.capability == "research.analyze" and not self.allow_external_research:
            return False
        return manifest.side_effect_class in self.allowed_side_effect_classes

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "knowledge_base_only": self.knowledge_base_only,
            "allow_external_research": self.allow_external_research,
            "max_steps": self.max_steps,
            "max_parallel": self.max_parallel,
            "allowed_side_effect_classes": list(self.allowed_side_effect_classes),
        }


@dataclass(frozen=True)
class SkillPlan:
    plan_id: str
    mission_id: str
    workspace_id: str
    status: str
    steps: tuple[SkillPlanStep, ...]
    order: tuple[tuple[str, ...], ...]
    gaps: tuple[SkillGap, ...]
    constraints: SkillConstraints
    budget_seconds: float
    critical_path_seconds: float
    deadline_within_budget: bool
    catalogue_fingerprint: str
    reason_codes: tuple[str, ...] = ()
    schema_version: str = SKILL_PLAN_SCHEMA

    def __post_init__(self) -> None:
        for name in ("plan_id", "mission_id", "workspace_id"):
            object.__setattr__(self, name, _text(getattr(self, name), f"skill_plan_{name}", limit=128))
        if self.status not in PLAN_STATUSES:
            raise SkillContractError("skill_plan_status_invalid")
        if not isinstance(self.steps, tuple) or any(not isinstance(item, SkillPlanStep) for item in self.steps):
            raise SkillContractError("skill_plan_steps_invalid")
        step_ids = [item.step_id for item in self.steps]
        if len(step_ids) != len(set(step_ids)):
            raise SkillContractError("skill_plan_duplicate_step")
        known = set(step_ids)
        for step in self.steps:
            if not set(step.depends_on).issubset(known):
                raise SkillContractError("skill_plan_unknown_dependency")
            if step.step_id in step.depends_on:
                raise SkillContractError("skill_plan_self_dependency")
        flattened = [item for group in self.order for item in group]
        if sorted(flattened) != sorted(step_ids):
            raise SkillContractError("skill_plan_order_mismatch")
        if not isinstance(self.gaps, tuple) or any(not isinstance(item, SkillGap) for item in self.gaps):
            raise SkillContractError("skill_plan_gaps_invalid")
        if not isinstance(self.constraints, SkillConstraints):
            raise SkillContractError("skill_plan_constraints_invalid")
        object.__setattr__(self, "budget_seconds", _bounded_number(self.budget_seconds, "skill_plan_budget", minimum=0.001))
        object.__setattr__(self, "critical_path_seconds", _bounded_number(self.critical_path_seconds, "skill_plan_critical_path", minimum=0.0))
        if not isinstance(self.deadline_within_budget, bool):
            raise SkillContractError("skill_plan_deadline_flag_invalid")
        object.__setattr__(self, "catalogue_fingerprint", _text(self.catalogue_fingerprint, "skill_plan_catalogue_fingerprint", limit=128))
        object.__setattr__(self, "reason_codes", tuple(sorted({str(item) for item in self.reason_codes if str(item)})))
        if self.schema_version != SKILL_PLAN_SCHEMA:
            raise SkillContractError("skill_plan_schema_unsupported")

    @property
    def publish_permitted(self) -> bool:
        return False

    @property
    def execution_authority_granted(self) -> bool:
        return False

    @property
    def blocking_gaps(self) -> tuple[SkillGap, ...]:
        return tuple(item for item in self.gaps if item.blocking)

    @property
    def executable_steps(self) -> tuple[SkillPlanStep, ...]:
        return tuple(item for item in self.steps if item.adapter_kind != ADAPTER_GOVERNED_HANDOFF)

    def step(self, step_id: str) -> SkillPlanStep | None:
        for item in self.steps:
            if item.step_id == step_id:
                return item
        return None

    @property
    def fingerprint(self) -> str:
        return _fingerprint(
            {
                "plan_id": self.plan_id,
                "mission_id": self.mission_id,
                "workspace_id": self.workspace_id,
                "status": self.status,
                "steps": [
                    {
                        "step_id": step.step_id,
                        "skill_id": step.skill_id,
                        "skill_version": step.skill_version,
                        "depends_on": list(step.depends_on),
                        "capability": step.capability,
                    }
                    for step in self.steps
                ],
                "order": [list(group) for group in self.order],
                "catalogue_fingerprint": self.catalogue_fingerprint,
                "budget_seconds": self.budget_seconds,
            }
        )

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "mission_id": self.mission_id,
            "workspace_id": self.workspace_id,
            "status": self.status,
            "steps": [item.to_operator_view() for item in self.steps],
            "order": [list(group) for group in self.order],
            "gaps": [item.to_operator_view() for item in self.gaps],
            "constraints": self.constraints.to_operator_view(),
            "budget_seconds": self.budget_seconds,
            "critical_path_seconds": self.critical_path_seconds,
            "deadline_within_budget": self.deadline_within_budget,
            "catalogue_fingerprint": self.catalogue_fingerprint,
            "fingerprint": self.fingerprint,
            "reason_codes": list(self.reason_codes),
            "publish_permitted": self.publish_permitted,
            "authority": "advisory_only",
            "execution_authority_granted": self.execution_authority_granted,
        }


@dataclass(frozen=True)
class SkillExecutionStepResult:
    step_id: str
    skill_id: str
    skill_version: str
    engine_id: str
    capability: str
    status: str
    summary: str
    findings: tuple[str, ...] = ()
    recommendations: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    confidence: float | None = None
    output: Mapping[str, Any] = field(default_factory=dict)
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int = 0
    attempts: int = 0
    reason_codes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("step_id", "skill_id", "skill_version", "engine_id", "capability", "status"):
            object.__setattr__(self, name, _text(getattr(self, name), f"skill_step_{name}", limit=128))
        object.__setattr__(self, "summary", _text(self.summary, "skill_step_summary", limit=5000, allow_empty=True))
        if self.confidence is not None and not 0.0 <= float(self.confidence) <= 1.0:
            raise SkillContractError("skill_step_confidence_out_of_range")
        if not isinstance(self.output, Mapping):
            raise SkillContractError("skill_step_output_invalid")
        if isinstance(self.duration_ms, bool) or not isinstance(self.duration_ms, int) or self.duration_ms < 0:
            raise SkillContractError("skill_step_duration_invalid")
        if isinstance(self.attempts, bool) or not isinstance(self.attempts, int) or self.attempts < 0:
            raise SkillContractError("skill_step_attempts_invalid")

    @property
    def succeeded(self) -> bool:
        return self.status in (STEP_COMPLETED, STEP_PARTIAL)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "skill_id": self.skill_id,
            "skill_version": self.skill_version,
            "engine_id": self.engine_id,
            "capability": self.capability,
            "status": self.status,
            "summary": self.summary,
            "findings": list(self.findings),
            "recommendations": list(self.recommendations),
            "evidence_refs": list(self.evidence_refs),
            "limitations": list(self.limitations),
            "confidence": self.confidence,
            "output": dict(self.output),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "attempts": self.attempts,
            "reason_codes": list(self.reason_codes),
        }


@dataclass(frozen=True)
class SkillExecutionRecord:
    execution_id: str
    plan_id: str
    mission_id: str
    workspace_id: str
    idempotency_key: str
    status: str
    step_results: tuple[SkillExecutionStepResult, ...]
    started_at: str
    finished_at: str
    duration_ms: int
    plan_fingerprint: str
    catalogue_fingerprint: str
    reason_codes: tuple[str, ...] = ()
    schema_version: str = SKILL_EXECUTION_SCHEMA

    def __post_init__(self) -> None:
        for name in ("execution_id", "plan_id", "mission_id", "workspace_id", "idempotency_key"):
            object.__setattr__(self, name, _text(getattr(self, name), f"skill_execution_{name}", limit=128))
        if self.status not in (
            EXECUTION_COMPLETED,
            EXECUTION_PARTIAL,
            EXECUTION_FAILED,
            EXECUTION_BLOCKED,
            EXECUTION_CANCELLED,
            EXECUTION_OUTCOME_UNKNOWN,
        ):
            raise SkillContractError("skill_execution_status_invalid")
        if not isinstance(self.step_results, tuple) or any(
            not isinstance(item, SkillExecutionStepResult) for item in self.step_results
        ):
            raise SkillContractError("skill_execution_step_results_invalid")
        if isinstance(self.duration_ms, bool) or not isinstance(self.duration_ms, int) or self.duration_ms < 0:
            raise SkillContractError("skill_execution_duration_invalid")
        object.__setattr__(self, "reason_codes", tuple(sorted({str(item) for item in self.reason_codes if str(item)})))
        if self.schema_version != SKILL_EXECUTION_SCHEMA:
            raise SkillContractError("skill_execution_schema_unsupported")

    @property
    def publish_permitted(self) -> bool:
        return False

    @property
    def evidence_refs(self) -> tuple[str, ...]:
        seen: list[str] = []
        for item in self.step_results:
            for ref in item.evidence_refs:
                if ref not in seen:
                    seen.append(ref)
        return tuple(seen)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "execution_id": self.execution_id,
            "plan_id": self.plan_id,
            "mission_id": self.mission_id,
            "workspace_id": self.workspace_id,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "step_results": [item.to_operator_view() for item in self.step_results],
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "plan_fingerprint": self.plan_fingerprint,
            "catalogue_fingerprint": self.catalogue_fingerprint,
            "evidence_refs": list(self.evidence_refs),
            "reason_codes": list(self.reason_codes),
            "publish_permitted": self.publish_permitted,
            "authority": "advisory_only",
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class SkillOutcome:
    outcome_id: str
    workspace_id: str
    mission_id: str
    plan_id: str
    execution_id: str
    capability: str
    skill_id: str
    skill_version: str
    status: str
    value: float
    evidence_refs: tuple[str, ...]
    recorded_at: str = field(default_factory=utcnow)
    advisory_only: bool = True
    verified: bool = False
    grants_publish_authority: bool = False
    schema_version: str = SKILL_OUTCOME_SCHEMA

    def __post_init__(self) -> None:
        for name in ("outcome_id", "workspace_id", "mission_id", "plan_id", "execution_id", "skill_id", "skill_version"):
            object.__setattr__(self, name, _text(getattr(self, name), f"skill_outcome_{name}", limit=128))
        object.__setattr__(self, "capability", _capability(self.capability))
        if self.status not in (
            EXECUTION_COMPLETED,
            EXECUTION_PARTIAL,
            EXECUTION_FAILED,
            EXECUTION_BLOCKED,
            EXECUTION_CANCELLED,
            EXECUTION_OUTCOME_UNKNOWN,
        ):
            raise SkillContractError("skill_outcome_status_invalid")
        if self.advisory_only is not True or self.verified is not False or self.grants_publish_authority is not False:
            raise SkillContractError("skill_outcome_authority_contract_invalid")
        if not 0.0 <= float(self.value) <= 1.0:
            raise SkillContractError("skill_outcome_value_out_of_range")
        if self.schema_version != SKILL_OUTCOME_SCHEMA:
            raise SkillContractError("skill_outcome_schema_unsupported")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "outcome_id": self.outcome_id,
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "plan_id": self.plan_id,
            "execution_id": self.execution_id,
            "capability": self.capability,
            "skill_id": self.skill_id,
            "skill_version": self.skill_version,
            "status": self.status,
            "value": self.value,
            "evidence_refs": list(self.evidence_refs),
            "recorded_at": self.recorded_at,
            "advisory_only": self.advisory_only,
            "verified": self.verified,
            "grants_publish_authority": self.grants_publish_authority,
        }


__all__ = [
    "ADAPTER_GOVERNED_HANDOFF",
    "ADAPTER_IN_PROCESS",
    "ADAPTER_KINDS",
    "ADAPTER_NATIVE",
    "EXECUTABLE_SIDE_EFFECTS",
    "HANDOFF_SIDE_EFFECTS",
    "LIFECYCLE_STATES",
    "LIFECYCLE_TRANSITIONS",
    "PLAN_BLOCKED",
    "PLAN_PARTIAL",
    "PLAN_READY",
    "PLAN_UNSUPPORTED",
    "SIDE_EFFECT_ADVISORY",
    "SIDE_EFFECT_EXTERNAL_ACTION",
    "SIDE_EFFECT_EXTERNAL_READ_ONLY",
    "SIDE_EFFECT_INTERNAL_WRITE",
    "SIDE_EFFECT_READ_ONLY",
    "SKILL_EXECUTION_SCHEMA",
    "SKILL_MANIFEST_SCHEMA",
    "SKILL_OUTCOME_SCHEMA",
    "SKILL_PLAN_SCHEMA",
    "SkillBinding",
    "SkillCompatibility",
    "SkillConstraints",
    "SkillContractError",
    "SkillExecutionRecord",
    "SkillExecutionStepResult",
    "SkillField",
    "SkillGap",
    "SkillGapProposal",
    "SkillIOSchema",
    "SkillManifest",
    "SkillOutcome",
    "SkillPlan",
    "SkillPlanStep",
    "SkillProvenance",
    "SkillRequirement",
    "TRUST_BUILTIN",
    "TRUST_LEVELS",
    "TRUST_TENANT",
    "TRUST_THIRD_PARTY",
    "TRUST_UNVERIFIED",
    "TRUSTED_LEVELS",
    "parse_skill_ref",
    "utcnow",
    "version_satisfies",
    "version_tuple",
]
