"""
Director package public surface.

Modules are layered to avoid circular imports:
    utils -> models -> stores/analysis -> core -> api.

Explicit re-exports only — no wildcards. Every name here is deliberately
part of the public surface. Internal helpers stay internal.

v5.3: Capability gained target_param; Status gained VERIFIED and
INEFFECTIVE; LearningLoop gained target-scoped learning and startup
replay. See models.py, analysis.py, core.py docstrings for details.
"""

# ─────────────────────────────────────────────────────────────────────
# Core engine
# ─────────────────────────────────────────────────────────────────────
from .core import (
    Director,
    auto_discover_engines,
)

# ─────────────────────────────────────────────────────────────────────
# Cognition layer (decision trace + advisory scoring)
# ─────────────────────────────────────────────────────────────────────
from .cognition import (
    CALIBRATION_VERSION,
    COGNITION_POLICY_VERSION,
    DECISION_TRACE_SCHEMA,
    EVALUATION_VERSION,
    MEMORY_VERSION,
    UTILITY_MODEL_VERSION,
    CalibrationReport,
    CognitionCycle,
    ConfidenceCalibrator,
    CycleEvaluation,
    DecisionCandidate,
    DecisionEvaluator,
    DecisionMemory,
    DecisionTrace,
    DirectorCognitionEngine,
    DirectorDecisionPolicy,
    EntityBelief,
    EvaluationReport,
    EvaluationThresholds,
    GoalGap,
    GoalGapDetector,
    MemoryMatch,
    MetricResolution,
    MetricSample,
    OutcomeRecord,
    ReplayCase,
    SectorBelief,
    UtilityBreakdown,
    UtilityInput,
    UtilityModel,
    UtilityWeights,
    WorldModel,
    build_world_model,
    ATTRIBUTION_VERSION,
    FORECAST_VERSION,
    META_VERSION,
    PLANNING_VERSION,
    SCOPED_CALIBRATION_VERSION,
    UTILITY_LEARNING_VERSION,
    AttributionReport,
    DecisionQualityReport,
    ForecastReport,
    LearnedWeights,
    OutcomeAttributor,
    PlanCandidate,
    PlanEvaluator,
    PlanReport,
    ScopedConfidenceCalibrator,
    UtilityWeightLearner,
    ExplorationPolicy,
    MetaCognition,
)

# ─────────────────────────────────────────────────────────────────────
# FastAPI surface and singleton lifecycle
# ─────────────────────────────────────────────────────────────────────
# The API surface is resolved lazily. `.api` builds the FastAPI app and pulls the
# whole orchestration tree, so importing it eagerly here made every
# `import services.director.<anything>` pay for it - which is how `organism` ->
# `services.director.deliberation` ended up loading PyYAML and the route table.
_API_EXPORTS = ("create_app", "director", "init_director", "get_director", "shutdown_director")


def __getattr__(name: str):
    if name in _API_EXPORTS:
        from . import api as _api

        return getattr(_api, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# ─────────────────────────────────────────────────────────────────────
# Data models (dataclasses and enums)
# ─────────────────────────────────────────────────────────────────────
from .models import (
    # Enums
    Authority,
    Briefing,
    Health,
    Risk,
    Sector,
    Status,
    CircuitState,
    ExecutionGovernanceMode,
    # Dataclasses
    Capability,
    Decision,
    DependencyNode,
    Goal,
    LearningSignal,
    Observation,
    ResourceAllocation,
    RootCauseAnalysis,
    StrategicOutlook,
    Task,
    # Infrastructure primitives
    AsyncCircuitBreaker,
    CircuitBreakerOpenError,
    SupabaseErrorClassifier,
)

# ─────────────────────────────────────────────────────────────────────
# Analysis layer (topology, diagnostics, learning)
# ─────────────────────────────────────────────────────────────────────
from .analysis import (
    AdaptiveThresholds,
    CascadingFailurePredictor,
    CorrelatedRecovery,
    FunctionObserver,
    ImpactAssessor,
    LearningLoop,
    Policy,
    RootCauseAnalyzer,
    SystemTopology,
    ENGINE_REGISTRY,
)

# ─────────────────────────────────────────────────────────────────────
# Execution governance
# ─────────────────────────────────────────────────────────────────────
from .governance import ExecutionDecision, GovernedExecutionRouter

# ─────────────────────────────────────────────────────────────────────
# Storage layer
# ─────────────────────────────────────────────────────────────────────
from .stores import (
    AsyncSupabaseStore,
    InMemoryStore,
)

# ─────────────────────────────────────────────────────────────────────
# Utilities
# ─────────────────────────────────────────────────────────────────────
from .utils import (
    clamp,
    generate_correlation_id,
    iso,
    iso_now,
    now,
    safe,
    sanitize_error_message,
    utcnow,
    _publish_event,
    _publish_event_async,
)

__all__ = [
    # Core
    "Director",
    "auto_discover_engines",
    # Cognition
    "COGNITION_POLICY_VERSION",
    "DECISION_TRACE_SCHEMA",
    "CALIBRATION_VERSION",
    "EVALUATION_VERSION",
    "MEMORY_VERSION",
    "UTILITY_MODEL_VERSION",
    "DecisionCandidate",
    "DecisionTrace",
    "DecisionEvaluator",
    "CycleEvaluation",
    "EvaluationReport",
    "EvaluationThresholds",
    "ReplayCase",
    "DirectorDecisionPolicy",
    "DirectorCognitionEngine",
    "CognitionCycle",
    "ConfidenceCalibrator",
    "CalibrationReport",
    "DecisionMemory",
    "MemoryMatch",
    "OutcomeRecord",
    "GoalGap",
    "GoalGapDetector",
    "UtilityBreakdown",
    "UtilityInput",
    "UtilityModel",
    "UtilityWeights",
    "WorldModel",
    "EntityBelief",
    "SectorBelief",
    "MetricSample",
    "MetricResolution",
    "build_world_model",
    "ATTRIBUTION_VERSION",
    "FORECAST_VERSION",
    "META_VERSION",
    "PLANNING_VERSION",
    "SCOPED_CALIBRATION_VERSION",
    "UTILITY_LEARNING_VERSION",
    "AttributionReport",
    "DecisionQualityReport",
    "ForecastReport",
    "LearnedWeights",
    "OutcomeAttributor",
    "PlanCandidate",
    "PlanEvaluator",
    "PlanReport",
    "ScopedConfidenceCalibrator",
    "UtilityWeightLearner",
    "ExplorationPolicy",
    "MetaCognition",
    # API / lifecycle
    "create_app",
    "director",
    "init_director",
    "get_director",
    "shutdown_director",
    # Enums
    "Authority",
    "Briefing",
    "Health",
    "Risk",
    "Sector",
    "Status",
    "CircuitState",
    "ExecutionGovernanceMode",
    # Dataclasses
    "Capability",
    "Decision",
    "DependencyNode",
    "Goal",
    "LearningSignal",
    "Observation",
    "ResourceAllocation",
    "RootCauseAnalysis",
    "StrategicOutlook",
    "Task",
    # Infrastructure
    "AsyncCircuitBreaker",
    "CircuitBreakerOpenError",
    "SupabaseErrorClassifier",
    # Execution governance
    "ExecutionDecision",
    "GovernedExecutionRouter",
    # Analysis
    "AdaptiveThresholds",
    "CascadingFailurePredictor",
    "CorrelatedRecovery",
    "FunctionObserver",
    "ImpactAssessor",
    "LearningLoop",
    "Policy",
    "RootCauseAnalyzer",
    "SystemTopology",
    "ENGINE_REGISTRY",
    # Storage
    "AsyncSupabaseStore",
    "InMemoryStore",
    # Utilities
    "clamp",
    "generate_correlation_id",
    "iso",
    "iso_now",
    "now",
    "safe",
    "sanitize_error_message",
    "utcnow",
    "_publish_event",
    "_publish_event_async",
]
