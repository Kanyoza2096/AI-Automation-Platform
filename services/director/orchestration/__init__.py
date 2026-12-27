"""Opt-in native engine orchestration primitives for Director.

Importing this package does not initialize engines, start workers, or enable
mission execution. Runtime registration is explicit and feature-gated.
"""
from .contracts import (
    AdapterInvocationTimeout,
    AdapterRegistry,
    EngineContribution,
    EngineAttemptReconciliation,
    ExecutionAttemptReference,
    ReconciliableNativeEngineAdapter,
    MissionTaskContext,
    NativeEngineAdapter,
)
from .native_adapters import ContentIntelligenceMissionAdapter
from .condition_engine_adapter import ConditionEngineMissionAdapter
from .meta_engine_adapter import MetaEngineMissionAdapter
from .registry_factory import build_default_adapter_registry
from .runtime import MissionOrchestrationRuntime, MissionRuntimeNotFound, MissionTaskNotReady
from .recovery import RecoveryAssessment, assess_execution_recovery
from .store import MissionEventWrite, MissionRuntimeStore, MissionRuntimeStoreError
from .state_machine import (
    MissionEventCommand,
    MissionRuntimeConflict,
    MissionRuntimeSnapshot,
    MissionStateMachine,
    MissionTransition,
    MissionTransitionRejected,
)
from .swarm_planning import SwarmCandidate, SwarmLimits, SwarmPlan, plan_swarm
from .review_policy import (
    REVIEW_DEPTH_BLOCKED,
    REVIEW_DEPTH_INDEPENDENT,
    REVIEW_DEPTH_NONE,
    ReviewPolicy,
    acceptance_criteria_from_task_payload,
    derive_review_policy,
    normalize_review_policy,
)
from .workspace_authorization import (
    StoreWorkspacePolicyProvider,
    WorkspaceAuthorizationDecision,
    WorkspaceAuthorizationDenied,
    WorkspaceAuthorizationGate,
    WorkspacePolicyProvider,
    WorkspacePolicyUnavailable,
)

__all__ = [
    "AdapterInvocationTimeout",
    "AdapterRegistry",
    "EngineContribution",
    "EngineAttemptReconciliation",
    "ExecutionAttemptReference",
    "ReconciliableNativeEngineAdapter",
    "MissionTaskContext",
    "NativeEngineAdapter",
    "ContentIntelligenceMissionAdapter",
    "ConditionEngineMissionAdapter",
    "MetaEngineMissionAdapter",
    "build_default_adapter_registry",
    "MissionOrchestrationRuntime",
    "MissionRuntimeNotFound",
    "MissionTaskNotReady",
    "RecoveryAssessment",
    "assess_execution_recovery",
    "MissionEventWrite",
    "MissionRuntimeStore",
    "MissionRuntimeStoreError",
    "MissionEventCommand",
    "MissionRuntimeConflict",
    "MissionRuntimeSnapshot",
    "MissionStateMachine",
    "MissionTransition",
    "MissionTransitionRejected",
    "SwarmCandidate",
    "SwarmLimits",
    "SwarmPlan",
    "plan_swarm",
    "REVIEW_DEPTH_BLOCKED",
    "REVIEW_DEPTH_INDEPENDENT",
    "REVIEW_DEPTH_NONE",
    "ReviewPolicy",
    "acceptance_criteria_from_task_payload",
    "derive_review_policy",
    "normalize_review_policy",
    "StoreWorkspacePolicyProvider",
    "WorkspaceAuthorizationDecision",
    "WorkspaceAuthorizationDenied",
    "WorkspaceAuthorizationGate",
    "WorkspacePolicyProvider",
    "WorkspacePolicyUnavailable",
]
