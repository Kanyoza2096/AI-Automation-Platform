"""Director adaptive workforce: mission-driven capability composition.

Importing this package does not register an adapter, spawn an agent, read a
store, or grant authority. The coordinator is a pure description/validation
layer; the runtime bridge delegates every spawn to the existing mission
runtime and workspace authorization gate.
"""
from .catalogue import CapabilityCatalogue, CataloguePolicy
from .dispatch_composition import (
    ADAPTIVE_DISPATCH_FLAG,
    AdaptiveRosterComposition,
    adaptive_dispatch_enabled,
    compose_adaptive_roster,
    task_specialist_pairs,
)
from .contracts import (
    CapabilityDescriptor,
    CapabilityGap,
    CapabilityMatch,
    CapabilityRequirement,
    CompletionAssessment,
    MissionCapabilityProfile,
    RoleManifest,
    RoleValidation,
    WorkforceContractError,
    WorkforceDesign,
    WorkforceOutcome,
    WorkforceReplanDecision,
    WorkforceValidation,
)
from .inference import (
    CapabilityInference,
    CapabilityInferenceRequest,
    CapabilityInferenceResult,
    ModelCapabilityInference,
    canonical_evidence_refs,
    detect_content_publishing,
    model_inference_enabled,
    model_inference_workspaces,
)
from .lifecycle import AdaptiveWorkforceCoordinator
from .runtime_bridge import (
    WorkforceCompletionResult,
    WorkforceDesignResult,
    WorkforcePreview,
    WorkforceReplanResult,
    WorkforceRuntimeError,
    WorkforceRuntimeService,
    WorkforceSpawnResult,
)
from .synthesis import RoleSynthesisResult, RoleSynthesizer, WorkforceLimits
from .understanding import MissionUnderstanding
from .validation import (
    WorkforceAdmissionContext,
    WorkforceAdmissionDenied,
    validate_workforce,
)

__all__ = [
    "AdaptiveWorkforceCoordinator",
    "ADAPTIVE_DISPATCH_FLAG",
    "AdaptiveRosterComposition",
    "CapabilityCatalogue",
    "CapabilityDescriptor",
    "CapabilityGap",
    "CapabilityInference",
    "CapabilityInferenceRequest",
    "CapabilityInferenceResult",
    "CapabilityMatch",
    "CapabilityRequirement",
    "CataloguePolicy",
    "CompletionAssessment",
    "MissionCapabilityProfile",
    "MissionUnderstanding",
    "ModelCapabilityInference",
    "RoleManifest",
    "RoleSynthesisResult",
    "RoleSynthesizer",
    "RoleValidation",
    "WorkforceAdmissionContext",
    "WorkforceAdmissionDenied",
    "WorkforceCompletionResult",
    "WorkforceContractError",
    "WorkforceDesign",
    "WorkforceDesignResult",
    "WorkforceLimits",
    "WorkforceOutcome",
    "WorkforcePreview",
    "WorkforceReplanDecision",
    "WorkforceReplanResult",
    "WorkforceRuntimeError",
    "WorkforceRuntimeService",
    "WorkforceSpawnResult",
    "WorkforceValidation",
    "adaptive_dispatch_enabled",
    "compose_adaptive_roster",
    "task_specialist_pairs",
    "canonical_evidence_refs",
    "detect_content_publishing",
    "model_inference_enabled",
    "model_inference_workspaces",
    "validate_workforce",
]
