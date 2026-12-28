"""
KANYOZA DIRECTOR — FastAPI Surface (v5.5)

v5.5 CHANGES:
  - /proposals list and detail endpoints
  - /signals list endpoint
  - /proposals/{id}/approve and /reject endpoints
  - /detectors/run endpoint for manual detector triggering
  - /learning/verification endpoint showing verified vs ineffective outcomes
  - /learning/targets endpoint showing per-target learning state
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hmac
import hashlib
import json
import time
import logging
import math
import os
import re
from typing import Any, Dict, Mapping, Optional

# FastAPI's dependency injection recognizes starlette.requests.Request.
# Importing it at module scope (not inside create_app) ensures every
# endpoint using `request: Request` gets the actual request object
# injected, not a required query parameter. FastAPI re-exports
# starlette's Request, so this is the same class — but some FastAPI/
# Starlette version combinations fail to recognize it when imported
# inside a factory function. Module-scope import fixes the 422
# "query.request is required" error that appeared on every
# /director/* endpoint with a Request parameter.
from starlette.requests import Request
from starlette.responses import Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .utils import safe
from .models import (
    Authority,
    Briefing,
    Capability,
    Health,
    ProposalStatus,
    Risk,
    Sector,
    Status,
    Task,
    AsyncCircuitBreaker,
    CircuitBreakerOpenError,
    CircuitState,
    SupabaseErrorClassifier,
)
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
from .core import Director, auto_discover_engines
from .admission import AdmissionDenied, AdmissionError
from .planning import StrategicPlannerUnavailable, StrategicPlanningError
from .orchestration.director_swarm import (
    SwarmAssessmentError,
    SwarmAssessmentUnavailable,
    assess_swarm_roster,
)
from .orchestration.collaboration_summary import summarize_collaboration
from .orchestration.mission_control_projection import (
    summarize_consultations,
    summarize_execution_lifecycle,
    summarize_objective,
    summarize_workspace_objective,
    summarize_mission_admission,
    summarize_recommendation,
    summarize_recovery_history,
    summarize_task_graph,
)
from .orchestration.publication_receipts import (
    build_publication_receipt,
    summarize_publication_receipts,
)
from .orchestration.recovery_summary import summarize_recovery
from .orchestration.source_job_delegation import evaluate_source_job_delegation
from .orchestration.swarm_summary import summarize_swarm
from .observation_bridge import read_meta_health_evidence, reconcile_supervisor_evidence
log = logging.getLogger("kanyoza.director")

def _is_platform_supervisor_scope(context) -> bool:
    """Identify a trusted platform-wide Director supervisor context.

    A signed human Super Admin may carry the currently selected workspace in
    the gateway envelope. The platform grant, not that UI workspace selector,
    determines the persistent supervisor scope.
    """
    if context is None:
        return False
    if bool(getattr(context, "species_privileges", False)):
        return True
    return (
        str(getattr(context, "principal_type", "") or "").lower() == "human"
        and str(getattr(context, "platform_role", "") or "").lower() == "super_admin"
    )


class WorkspaceAdmissionPolicyBody(BaseModel):
    policy: dict = Field(...)
    expected_revision: int = Field(..., ge=0)
    reason: str = Field(..., min_length=1, max_length=500)


class StrategicMissionAdmissionBody(BaseModel):
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    step_parameters: dict[str, dict] = Field(..., min_length=1, max_length=12)


class AdmissionApprovalBody(BaseModel):
    scope: str = Field(
        ...,
        pattern="^(mission_admission|strategic_plan_approval)$",
    )
    subject_id: str = Field(..., min_length=1, max_length=128)
    reason: str = Field(..., min_length=1, max_length=500)
    ttl_seconds: int = Field(default=3600, ge=60, le=604800)


class AdmissionRevocationBody(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)


class StrategicObjectiveBody(BaseModel):
    objective_id: Optional[str] = Field(default=None, min_length=1, max_length=100)
    source_collaboration_run_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field(..., min_length=1, max_length=4000)
    success_criteria: list[str] = Field(..., min_length=1, max_length=20)
    constraints: list[str] = Field(default_factory=list, max_length=20)


class StrategicPlanRevisionBody(BaseModel):
    success_criteria: list[str] = Field(..., min_length=1, max_length=20)
    constraints: list[str] = Field(default_factory=list, max_length=20)
    expected_source_context_fingerprint: str = Field(..., min_length=64, max_length=64)
    expected_revision: int = Field(..., ge=0)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    reason: str = Field(..., min_length=8, max_length=500)


class CognitionAuthorityModeBody(BaseModel):
    mode: str = Field(..., min_length=1, max_length=20)
    reason: str = Field(..., min_length=8, max_length=500)


class MissionTaskAssignBody(BaseModel):
    engine_id: str = Field(..., min_length=1, max_length=100)
    capability: str = Field(..., min_length=1, max_length=120)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionTaskExecuteBody(BaseModel):
    engine_id: str = Field(..., min_length=1, max_length=100)
    objective: str = Field(..., min_length=1, max_length=4000)
    inputs: dict = Field(default_factory=dict)
    idempotency_prefix: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)
    estimated_tokens: int = Field(default=1800, ge=1, le=20000)
    timeout_seconds: float = Field(default=75.0, gt=0, le=180)


class MissionSwarmCandidateBody(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=128)
    task_id: str = Field(..., min_length=1, max_length=128)
    engine_id: str = Field(..., min_length=1, max_length=100)
    capability: str = Field(..., min_length=1, max_length=120)
    role: str = Field(..., min_length=1, max_length=120)
    priority: int = Field(default=0, ge=-100, le=100)
    estimated_tokens: int = Field(default=1500, ge=0, le=12000)


class MissionSwarmSpawnBody(BaseModel):
    complexity_score: float = Field(..., ge=0.0, le=1.0)
    task_ids: list[str] = Field(..., min_length=1, max_length=12)
    candidates: list[MissionSwarmCandidateBody] = Field(..., min_length=1, max_length=64)
    idempotency_prefix: str = Field(..., min_length=8, max_length=31)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionSwarmPlanBody(BaseModel):
    complexity_score: float = Field(..., ge=0.0, le=1.0)
    task_ids: list[str] = Field(..., min_length=1, max_length=12)
    candidates: list[MissionSwarmCandidateBody] = Field(..., min_length=1, max_length=64)


class MissionSwarmPersistedCandidateBody(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=128)
    task_id: str = Field(..., min_length=1, max_length=128)
    engine_id: str = Field(..., min_length=1, max_length=100)
    capability: str = Field(..., min_length=1, max_length=120)
    role: str = Field(..., min_length=1, max_length=120)
    priority: int = Field(..., ge=-100, le=100)
    estimated_tokens: int = Field(..., ge=100, le=3000)


class MissionSwarmAssessBody(BaseModel):
    task_ids: list[str] = Field(..., min_length=1, max_length=12)
    idempotency_prefix: str = Field(..., min_length=8, max_length=31)
    correlation_id: str = Field(..., min_length=8, max_length=128)
    # Optional Director-approved proposal roster. The route revalidates every
    # assignment against canonical task scope and the live workspace registry.
    candidate_assignments: list[MissionSwarmPersistedCandidateBody] = Field(default_factory=list, max_length=24)
    complexity_score: Optional[float] = Field(default=None, ge=0, le=1)
    # Ask the Director to compose the advisory roster from the live mission and
    # authorised capability catalogue instead of replaying a persisted roster.
    # Gated by KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED and constrained
    # to canonical per-task allowed_specialists.
    adaptive_roster: bool = False


class MissionWorkforceRequirementBody(BaseModel):
    capability: str = Field(..., min_length=2, max_length=128, pattern=r"^[a-z][a-z0-9_.:-]{1,127}$")
    necessity: str = Field(default="required", pattern=r"^(required|optional)$")
    rationale: str = Field(..., min_length=1, max_length=1000)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    evidence_refs: list[str] = Field(..., min_length=1, max_length=24)
    task_ids: list[str] = Field(default_factory=list, max_length=24)
    requested_tools: list[str] = Field(default_factory=list, max_length=24)
    risk_class: str = Field(default="LOW", pattern=r"^(LOW|MEDIUM|HIGH|CRITICAL)$")
    side_effect_class: str = Field(default="advisory_only", pattern=r"^(advisory_only|internal_write|external_action)$")


class MissionWorkforceBody(BaseModel):
    task_ids: list[str] = Field(default_factory=list, max_length=12)
    objective: str = Field(default="", max_length=4000)
    success_criteria: list[str] = Field(default_factory=list, max_length=24)
    constraints: list[str] = Field(default_factory=list, max_length=24)
    requested_requirements: list[MissionWorkforceRequirementBody] = Field(default_factory=list, max_length=24)
    complexity_score: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    max_replans: int = Field(default=1, ge=0, le=3)
    replans_used: int = Field(default=0, ge=0, le=3)


class MissionWorkforceSpawnBody(MissionWorkforceBody):
    idempotency_prefix: str = Field(..., min_length=8, max_length=31)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionWorkforcePreviewAccessBody(MissionWorkforceBody):
    """Planning inputs only; unknown fields (e.g. idempotency keys) are refused."""

    model_config = ConfigDict(extra="forbid")


class MissionWorkforceReplanBody(MissionWorkforceBody):
    new_requirements: list[MissionWorkforceRequirementBody] = Field(default_factory=list, max_length=12)
    reason: str = Field(default="evidence_gap", min_length=1, max_length=500)
    severity: str = Field(default="medium", pattern=r"^(low|medium|high|critical)$")
    observed_deviation: str = Field(
        default="A required capability has no completed evidence.",
        min_length=1,
        max_length=2000,
    )
    evidence_refs: list[str] = Field(default_factory=list, max_length=32)


class MissionAgentExecuteBody(BaseModel):
    # Retained as optional compatibility fields; the route derives execution
    # context from the canonical workspace/mission-scoped task and ignores them.
    objective: Optional[str] = Field(default=None, min_length=1, max_length=4000)
    inputs: dict = Field(default_factory=dict)
    idempotency_prefix: str = Field(..., min_length=8, max_length=120)
    correlation_id: str = Field(..., min_length=8, max_length=128)
    timeout_seconds: float = Field(default=75.0, gt=0, le=180)


class MissionWorkerWaveBody(BaseModel):
    # Objectives and inputs are derived from canonical persisted mission tasks.
    # Retain these optional fields for client compatibility, but the route never
    # trusts caller-supplied objective text or execution context.
    agent_ids: list[str] = Field(..., min_length=1, max_length=4)
    objectives: dict[str, str] = Field(default_factory=dict, max_length=4)
    inputs_by_agent: dict[str, dict] = Field(default_factory=dict)
    idempotency_prefix: str = Field(..., min_length=8, max_length=120)
    correlation_id: str = Field(..., min_length=8, max_length=128)
    timeout_seconds: float = Field(default=120.0, gt=0, le=120)


class MissionColonyResolutionBody(BaseModel):
    """Operator resolution of one open colony blocker."""

    reason: str = Field(..., min_length=8, max_length=1000)


class MissionWorkerWaveReconciliationBody(BaseModel):
    reason: str = Field(..., min_length=1, max_length=1000)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionWorkerWaveBatchReconciliationBody(MissionWorkerWaveReconciliationBody):
    max_waves: int = Field(5, ge=1, le=25)


class MissionPublicationReconciliationBody(BaseModel):
    # Both fields are optional. The mission's own recorded receipts are the
    # scope; ``outbox_id`` only narrows to one already-linked outbox.
    outbox_id: Optional[str] = Field(default=None, min_length=1, max_length=160)
    correlation_id: Optional[str] = Field(default=None, min_length=8, max_length=128)


class MissionTaskRecoveryReviewBody(BaseModel):
    decision: str = Field(..., pattern="^(hold|request_reconciliation)$")
    reason: str = Field(..., min_length=1, max_length=1000)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionTaskReconciliationBody(BaseModel):
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionTaskVerificationBody(BaseModel):
    verification_ref: str = Field(..., min_length=1, max_length=500)
    verification: Optional[Dict[str, object]] = Field(
        default=None,
        description=(
            "Independent verification record issued by a trusted verifier. "
            "Operator self-attestation alone cannot complete a task."
        ),
    )
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)
    auto_complete: bool = Field(
        default=False,
        description=(
            "Derive mission completion from persisted outcomes when this "
            "verification leaves the mission HEALTHY. Never executes work."
        ),
    )


class MissionTaskHandoffBody(BaseModel):
    to_engine_id: str = Field(..., min_length=1, max_length=100)
    reason: str = Field(..., min_length=1, max_length=1000)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionTaskHandoffAcceptanceBody(BaseModel):
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionAdvisoryPromotionBody(BaseModel):
    verification_ref: str = Field(..., min_length=1, max_length=500)
    verification: Optional[Dict[str, object]] = Field(
        default=None,
        description=(
            "Independent verification record issued by a trusted verifier. "
            "Operator self-attestation alone cannot complete an advisory task."
        ),
    )
    agent_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)
    auto_complete: bool = Field(
        default=False,
        description=(
            "Derive mission completion from persisted outcomes when this "
            "verification leaves the mission HEALTHY. Never executes work."
        ),
    )


class MissionCompletionBody(BaseModel):
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class OrganisationalMemoryBody(BaseModel):
    record_id: str = Field(..., min_length=1, max_length=128)
    task_id: str = Field(..., min_length=1, max_length=128)
    kind: str = Field(..., pattern="^(context|goal|knowledge|outcome)$")
    content: str = Field(..., min_length=1, max_length=4000)
    evidence_refs: list[str] = Field(..., min_length=1, max_length=20)
    supersedes: Optional[str] = Field(default=None, min_length=1, max_length=128)


class OrganisationalGoalOutcomeBody(BaseModel):
    goal_id: str = Field(..., min_length=1, max_length=128)
    task_id: str = Field(..., min_length=1, max_length=128)
    metric: str = Field(..., min_length=1, max_length=200)
    target: float = Field(...)
    actual: float = Field(...)
    evidence_refs: list[str] = Field(..., min_length=1, max_length=20)


class PersistentSupervisorReconciliationBody(BaseModel):
    expected_version: int = Field(..., ge=0)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    evidence_refs: list[str] = Field(..., min_length=1, max_length=20)
    reason_code: str = Field(..., min_length=1, max_length=120)



class MissionEngineMessageBody(BaseModel):
    task_id: str = Field(..., min_length=1, max_length=100)
    recipient_engine_id: str = Field(..., min_length=1, max_length=100)
    question: str = Field(..., min_length=1, max_length=2000)
    recipient_capability: str = Field(..., min_length=1, max_length=120)
    context: str = Field(default="", max_length=4000)
    recipient_inputs: dict = Field(default_factory=dict)
    message_id: str = Field(..., min_length=8, max_length=128)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)
    round_number: int = Field(..., ge=1, le=3)


class MissionEngineAnswerBody(BaseModel):
    answer_message_id: str = Field(..., min_length=8, max_length=128)
    idempotency_prefix: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionEngineQuestionReconciliationBody(BaseModel):
    resolution: str = Field(..., pattern=r"^(answered|abandoned)$")
    answer: str = Field(default="", max_length=4000)
    reason: str = Field(..., min_length=8, max_length=1000)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionChallengeBody(BaseModel):
    challenge_id: str = Field(..., min_length=8, max_length=128)
    claim_id: str = Field(..., min_length=1, max_length=128)
    challenge: str = Field(..., min_length=1, max_length=2000)
    evidence_refs: list[str] = Field(..., min_length=1, max_length=5)
    round_number: int = Field(default=0, ge=0, le=3)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionDisagreementPositionBody(BaseModel):
    position: str = Field(..., min_length=1, max_length=2000)
    evidence_refs: list[str] = Field(default_factory=list, max_length=5)


class MissionDisagreementBody(BaseModel):
    disagreement_id: str = Field(..., min_length=8, max_length=128)
    task_id: Optional[str] = Field(default=None, min_length=1, max_length=100)
    summary: str = Field(..., min_length=1, max_length=2000)
    claim_ids: list[str] = Field(..., min_length=1, max_length=5)
    positions: dict[str, MissionDisagreementPositionBody] = Field(...)
    evidence_refs: list[str] = Field(default_factory=list, max_length=8)
    round_number: int = Field(default=0, ge=0, le=3)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionDisagreementResolutionBody(BaseModel):
    resolution: str = Field(..., min_length=1, max_length=4000)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class ApprovalBody(BaseModel):
    actor: str = Field(
        default="admin", min_length=1, max_length=100,
        pattern=r"^[a-zA-Z0-9_\-\.\s]+$",
    )


class RejectBody(BaseModel):
    actor: str = Field(
        default="admin", min_length=1, max_length=100,
        pattern=r"^[a-zA-Z0-9_\-\.\s]+$",
    )
    reason: str = Field(default="", max_length=500)


try:
    from opentelemetry import trace
    tracer = trace.get_tracer("kanyoza.director", "5.5.0")
    HAS_TRACING = True
except ImportError:
    tracer = None
    HAS_TRACING = False

try:
    from council.integration import get_council
    HAS_COUNCIL = True
except ImportError:
    HAS_COUNCIL = False

try:
    from core.unified_bus import get_unified_bus
    HAS_EVENT_BUS = True
except ImportError:
    HAS_EVENT_BUS = False


def _require_human_workspace_operator_context(context, workspace_id: str) -> str:
    """Return the authenticated human actor or deny machine/service credentials."""
    from fastapi import HTTPException

    principal_id = str(getattr(context, "principal_id", "") or "").strip()
    principal_type = str(getattr(context, "principal_type", "") or "").strip().lower()
    auth_method = str(getattr(context, "auth_method", "") or "").strip().lower()
    context_workspace = str(getattr(context, "workspace_id", "") or "").strip()
    role = str(getattr(context, "role", "viewer") or "viewer").strip().lower()
    platform_role = str(getattr(context, "platform_role", "") or "").strip().lower()
    if (
        not principal_id
        or principal_type != "human"
        or auth_method != "supabase_jwt"
        or bool(getattr(context, "species_privileges", False))
        or context_workspace != str(workspace_id or "").strip()
        or (role not in {"operator", "admin", "owner"} and platform_role != "super_admin")
    ):
        raise HTTPException(
            status_code=403,
            detail="A verified human workspace operator is required",
        )
    return principal_id[:128]


def _require_human_or_advisory_swarm_director_context(
    context: Any,
    identity: Any,
    workload_principal: Any,
    workspace_id: str,
) -> str:
    """Accept either a verified human operator or a DPoP-authenticated Director agent.

    A workload principal is accepted only after the workload middleware has
    verified its short-lived token, live registry grant, workspace binding and
    one-time DPoP proof. This helper is used only by advisory swarm assessment,
    bounded worker-wave execution, and guarded advisory finalization; it grants
    no task approval, governed execution, publishing, deployment or external-action authority.
    """
    from fastapi import HTTPException

    if workload_principal is None:
        return _require_human_workspace_operator_context(context, workspace_id)

    expected_workspace = str(workspace_id or "").strip()
    principal_id = str(getattr(workload_principal, "agent_id", "") or "").strip()
    scopes = frozenset(getattr(workload_principal, "scopes", ()) or ())
    if (
        identity is None
        or not bool(getattr(identity, "valid", False))
        or str(getattr(context, "principal_type", "") or "").lower() != "agent"
        or str(getattr(context, "auth_method", "") or "").lower() != "workload_token"
        or bool(getattr(context, "species_privileges", False))
        or str(getattr(context, "workspace_id", "") or "").strip() != expected_workspace
        or str(getattr(context, "principal_id", "") or "").strip() != principal_id
        or str(getattr(context, "role", "") or "").lower() not in {"operator", "admin", "owner"}
        or str(getattr(workload_principal, "workspace_id", "") or "").strip() != expected_workspace
        or str(getattr(workload_principal, "actor_type", "") or "").lower() != "agent"
        or "director:swarm" not in scopes
        or not principal_id
        or not expected_workspace
    ):
        raise HTTPException(403, "A verified advisory swarm workload grant is required")
    return principal_id[:128]


def _require_director_publish_handoff_context(context: Any, identity: Any, workload_principal: Any, workspace_id: str) -> str:
    """Require the distinct registry-backed publish-handoff grant; swarm scope is insufficient."""
    from fastapi import HTTPException
    expected_workspace = str(workspace_id or "").strip()
    principal_id = str(getattr(workload_principal, "agent_id", "") or "").strip()
    scopes = frozenset(getattr(workload_principal, "scopes", ()) or ())
    if (
        identity is None
        or not bool(getattr(identity, "valid", False))
        or str(getattr(context, "principal_type", "") or "").lower() != "agent"
        or str(getattr(context, "auth_method", "") or "").lower() != "workload_token"
        or bool(getattr(context, "species_privileges", False))
        or str(getattr(context, "workspace_id", "") or "").strip() != expected_workspace
        or str(getattr(context, "principal_id", "") or "").strip() != principal_id
        or str(getattr(context, "role", "") or "").lower() not in {"operator", "admin", "owner"}
        or str(getattr(workload_principal, "workspace_id", "") or "").strip() != expected_workspace
        or str(getattr(workload_principal, "actor_type", "") or "").lower() != "agent"
        or "director:publish_handoff" not in scopes
        or not principal_id or not expected_workspace
    ):
        raise HTTPException(403, "A verified Director publish-handoff grant is required")
    return principal_id[:128]


def _scheduled_source_job_lookup_identity(
    source_job: Mapping[str, Any], workspace_id: str
) -> Dict[str, str]:
    """Bind source-job reads to the automation_jobs slot key, not the inbox key.

    ``idempotency_key`` is the Director inbox identity (``scheduled-content:...``).
    The automation_jobs row is keyed by ``automation_job_idempotency_key``.
    Keep those identities distinct when reading the durable source-job receipt.
    """
    return {
        "automation_job_id": str(source_job["automation_job_id"]),
        "workspace_id": str(workspace_id),
        "brand_id": str(source_job["brand_id"]),
        "idempotency_key": str(source_job["automation_job_idempotency_key"]),
    }


def _director_handoff_authorization_parameters(
    *,
    brand_id: str,
    platform: str,
    topic: str,
    caption: str,
    decision_id: str | None = None,
    automation_job_id: str | None = None,
    scheduled_post_id: str | None = None,
) -> Dict[str, Any]:
    """Build the exact publish payload the Action Kernel will re-authorize.

    The handoff runs before the outbox worker renders media, so it must bind the
    decision to the same payload shape the worker rebuilds from the durable
    outbox item. Anything else makes the kernel reject the decision at execution.
    """
    from services.publish_orchestration import build_publish_authorization_parameters

    return build_publish_authorization_parameters(
        brand_id=brand_id,
        platform=platform,
        topic=topic,
        caption=caption,
        decision_id=decision_id,
        scheduled_post_id=scheduled_post_id,
        automation_job_id=automation_job_id,
        image_url=None,
        image_bytes=None,
        dry_run=False,
        container=None,
    )


def _publication_projection(
    state: Mapping[str, Any] | None,
    *,
    workspace_id: str,
    task_statuses: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    """Reconcile recorded publication receipts with the durable outbox.

    Read-only. A live outbox status wins over the recorded admission status.
    A missing outbox row never turns a recorded terminal claim into proof.
    """
    state = state if isinstance(state, Mapping) else {}
    receipts = state.get("publication_receipts")
    outbox_states: Dict[str, Dict[str, Any]] = {}
    if isinstance(receipts, list):
        try:
            from core.publish_outbox import publish_outbox

            for receipt in receipts:
                if not isinstance(receipt, Mapping):
                    continue
                outbox_id = str(receipt.get("outbox_id") or "").strip()
                if not outbox_id or outbox_id in outbox_states:
                    continue
                try:
                    item = publish_outbox.get(outbox_id, workspace_id)
                except Exception:
                    # A failed read is not evidence that the outbox row is
                    # absent. Preserve this uncertainty in the projection.
                    outbox_states[outbox_id] = {"lookup_error": True}
                    continue
                if item is not None:
                    outbox_states[outbox_id] = {
                        "status": getattr(item, "status", None),
                        "platform_post_reference_present": bool(
                            getattr(item, "platform_post_id", None)
                        ),
                    }
        except Exception:
            # Import/adapter failure makes every lookup unavailable, not missing.
            outbox_states = {
                str(receipt.get("outbox_id")): {"lookup_error": True}
                for receipt in receipts
                if isinstance(receipt, Mapping) and receipt.get("outbox_id")
            }
    return summarize_publication_receipts(
        receipts,
        outbox_states=outbox_states,
        task_statuses=task_statuses,
    )


async def _require_worker_wave_dispatch_context(
    runtime: Any,
    *,
    mission_id: str,
    workspace_id: str,
    agent_ids: list[str],
    wave_budget_seconds: float | None,
    brief: str,
) -> Any:
    """Fail closed unless Phase 4 mission context permits this wave.

    ``runtime.mission_context`` is the Phase 4 join between role planning,
    route-aware deadlines and precedent retrieval. It must run after the
    task-derived objectives/inputs are assembled and before any durable colony
    claim is acquired, so a refused or unavailable context leaves no state.

    Any assembly failure, missing builder, or undecidable route is an explicit
    unavailable state. A ``None`` context is never treated as "no guard": the
    wave cannot be dispatched without a route decision.
    """
    from fastapi import HTTPException

    build_context = getattr(runtime, "mission_context", None)
    if not callable(build_context):
        raise HTTPException(503, "worker_wave_context_unavailable:phase4_not_deployed")
    try:
        context = await build_context(
            mission_id=mission_id,
            workspace_id=workspace_id,
            agent_ids=agent_ids,
            wave_budget_seconds=wave_budget_seconds,
            brief=brief,
        )
    except HTTPException:
        raise
    except Exception as exc:
        log.warning(
            "Director worker wave context assembly failed: %s", type(exc).__name__
        )
        raise HTTPException(
            503, "worker_wave_context_unavailable:assembly_failed"
        ) from exc
    if context is None:
        raise HTTPException(503, "worker_wave_context_unavailable:no_derivable_route")
    if not bool(getattr(context, "dispatch_permitted", False)):
        blockers = tuple(str(item) for item in (getattr(context, "dispatch_blockers", ()) or ()))
        raise HTTPException(
            409,
            "worker_wave_context_blocked:" + ",".join(blockers),
        )
    return context

def _publication_outbox_record(item: Any) -> Dict[str, Any]:
    """Project a durable outbox item into the bounded reconciliation input."""
    handoff = None
    payload = getattr(item, "payload", None)
    if isinstance(payload, Mapping):
        raw = payload.get("director_handoff")
        if isinstance(raw, Mapping):
            handoff = {
                "mission_id": raw.get("mission_id"),
                "workspace_plan_id": raw.get("workspace_plan_id"),
                "draft_task_id": raw.get("draft_task_id"),
                "knowledge_task_id": raw.get("knowledge_task_id"),
                "plan_fingerprint": raw.get("plan_fingerprint"),
                "trigger_source": raw.get("trigger_source"),
            }

    def _iso(value: Any) -> Any:
        if value is None:
            return None
        isoformat = getattr(value, "isoformat", None)
        return isoformat() if callable(isoformat) else value

    return {
        "outbox_id": getattr(item, "id", None),
        "workspace_id": getattr(item, "workspace_id", None),
        "status": getattr(item, "status", None),
        "platform": getattr(item, "platform", None),
        "automation_job_id": getattr(item, "automation_job_id", None),
        "correlation_id": getattr(item, "correlation_id", None),
        "platform_post_reference_present": bool(getattr(item, "platform_post_id", None)),
        "updated_at": _iso(getattr(item, "updated_at", None)),
        "published_at": _iso(getattr(item, "published_at", None)),
        "handoff": handoff,
    }


class PublicationOutboxLookupUnavailable(RuntimeError):
    """The durable outbox could not be read, so absence is not established."""


def _load_publication_outbox_records(
    receipts: Any, *, workspace_id: str
) -> Dict[str, Dict[str, Any]]:
    """Read the durable outbox rows referenced by a mission's receipts.

    Tenant-scoped: ``publish_outbox.get`` returns ``None`` for a row owned by a
    different workspace, so a cross-workspace id can never be reconciled into
    this mission. A confirmed ``None`` is a missing row; an import or read
    exception raises ``PublicationOutboxLookupUnavailable`` so callers can
    return an unavailable response without recording false missing evidence.
    """
    records: Dict[str, Dict[str, Any]] = {}
    if not isinstance(receipts, list) or not workspace_id:
        return records
    try:
        from core.publish_outbox import publish_outbox
    except Exception as exc:
        raise PublicationOutboxLookupUnavailable("outbox_lookup_unavailable") from exc
    seen = set()
    for receipt in receipts:
        if not isinstance(receipt, Mapping):
            continue
        outbox_id = str(receipt.get("outbox_id") or "").strip()
        if not outbox_id or outbox_id in seen:
            continue
        seen.add(outbox_id)
        try:
            item = publish_outbox.get(outbox_id, workspace_id)
        except Exception as exc:
            raise PublicationOutboxLookupUnavailable(
                "outbox_lookup_unavailable"
            ) from exc
        if item is None:
            continue
        records[outbox_id] = _publication_outbox_record(item)
    return records


def create_app(director: Director, *, redis_client=None):
    """Create FastAPI app with full authentication."""
    from fastapi import FastAPI, HTTPException
    from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
    from pydantic import BaseModel, Field
    from dataclasses import asdict

    app = FastAPI(title="Kanyoza Director", version=director.VERSION)
    security = HTTPBearer(auto_error=False)
    # Share the same Redis-backed draft namespace as /api/v1/posts so a
    # human-staged Director draft appears in the existing editorial inbox.
    # No in-memory fallback is accepted for this handoff.
    if redis_client is not None:
        from api.v1_stores import DraftStore
        app.state.director_editorial_draft_store = DraftStore(redis_client=redis_client)
    else:
        app.state.director_editorial_draft_store = None

    # Temporary workforce preview access: shared limiter and audit sink.
    # The route is inert until the opt-in flag is enabled, and it fails closed
    # with HTTP 503 if no limiter can be constructed.
    try:
        from core.rate_limiter import RateLimiter

        app.state.director_workforce_preview_rate_limiter = RateLimiter(redis_client)
    except Exception as exc:
        log.warning(
            "Director workforce preview rate limiter unavailable: %s",
            type(exc).__name__,
        )
        app.state.director_workforce_preview_rate_limiter = None
    app.state.director_workforce_preview_audit_sink = None
    try:
        from core.audit_service import audit_service as canonical_audit_service

        audit_client = getattr(getattr(director, "store", None), "supabase", None)
        if (
            audit_client is not None
            and getattr(canonical_audit_service, "_db", None) is None
        ):
            canonical_audit_service.set_supabase_client(audit_client)
    except Exception as exc:
        log.warning(
            "Director canonical audit service wiring unavailable: %s",
            type(exc).__name__,
        )

    workload_authenticator = None
    workload_replay_store = None
    if redis_client is not None:
        try:
            from core.director_workload_identity import (
                DPoPVerifier,
                RedisDPoPReplayStore,
                WorkloadTokenVerifier,
            )
            from services.director_workload_runtime import (
                DirectorWorkloadRequestAuthenticator,
                PostgresDirectorWorkloadGrantResolver,
                VaultDirectorWorkloadKeyProvider,
            )
            issuer = (os.getenv("KDO_DIRECTOR_WORKLOAD_ISSUER", "") or "").strip()
            audience = (os.getenv("KDO_DIRECTOR_WORKLOAD_AUDIENCE", "") or "").strip()
            if issuer and audience:
                key_provider = VaultDirectorWorkloadKeyProvider()
                grant_resolver = PostgresDirectorWorkloadGrantResolver()
                token_verifier = WorkloadTokenVerifier(
                    issuer=issuer,
                    audience=audience,
                    key_provider=key_provider,
                )
                replay_store = RedisDPoPReplayStore(redis_client)
                workload_replay_store = replay_store
                dpop_verifier = DPoPVerifier(
                    replay_store,
                    token_verifier=token_verifier,
                )
                workload_authenticator = DirectorWorkloadRequestAuthenticator(
                    token_verifier=token_verifier,
                    grant_resolver=grant_resolver,
                    dpop_verifier=dpop_verifier,
                )
                app.state.director_workload_auth_ready = True
                app.state.director_workload_authenticator = workload_authenticator
                app.state.director_workload_replay_store = workload_replay_store
        except Exception as exc:
            log.warning("Director workload authentication unavailable: %s", type(exc).__name__)
    if workload_authenticator is None:
        app.state.director_workload_auth_ready = False
        app.state.director_workload_authenticator = None
        app.state.director_workload_replay_store = None

    @app.middleware("http")
    async def director_workload_auth_middleware(request, call_next):
        token = request.headers.get("X-Director-Workload-Token")
        proof = request.headers.get("X-Director-Workload-Proof")
        if token is None and proof is None:
            return await call_next(request)

        if request.url.path == "/workload/nonce":
            if not token or proof:
                from starlette.responses import JSONResponse
                return JSONResponse({"detail": "workload_token_only_nonce_challenge_required"}, status_code=401)
            return await call_next(request)

        allowed_path = re.fullmatch(
            r"/missions/[^/]{1,128}/orchestration/(?:swarm/assess|worker-wave|advisory/finalize|publish/handoff)",
            request.url.path,
        )
        if not allowed_path:
            from starlette.responses import JSONResponse
            return JSONResponse({"detail": "workload_route_not_allowlisted"}, status_code=403)
        if not token or not proof:
            from starlette.responses import JSONResponse
            return JSONResponse({"detail": "workload_token_and_dpop_proof_required"}, status_code=401)
        if workload_authenticator is None:
            from starlette.responses import JSONResponse
            return JSONResponse({"detail": "workload_authentication_unavailable"}, status_code=503)

        try:
            from core.security.deps import require_auth_context
            context = await require_auth_context(request)
            context_metadata = getattr(context, "metadata", {}) or {}
            if (
                context is None
                or getattr(context, "principal_type", "") != "human"
                or getattr(context, "auth_method", "") != "supabase_jwt"
                or context_metadata.get("authority_source") != "verified_kcpg_hmac"
            ):
                from starlette.responses import JSONResponse
                return JSONResponse({"detail": "signed_kcpg_human_context_required"}, status_code=403)
            target_uri = getattr(request.state, "director_workload_htu", None)
            if not target_uri:
                from starlette.responses import JSONResponse
                return JSONResponse({"detail": "signed_workload_target_required"}, status_code=403)
            principal = workload_authenticator.verify_request(
                access_token=token,
                proof=proof,
                method=request.method,
                target_uri=target_uri,
                workspace_id=str(context.workspace_id or ""),
            )
            request.state.workload_principal = principal
        except Exception as exc:
            from starlette.responses import JSONResponse
            from fastapi import HTTPException
            from core.director_workload_identity import (
                WorkloadIdentityError,
                WorkloadKeyUnavailable,
                WorkloadReplayStoreUnavailable,
            )
            if isinstance(exc, HTTPException):
                return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
            if isinstance(exc, (WorkloadKeyUnavailable, WorkloadReplayStoreUnavailable)):
                log.warning("Director workload verification unavailable: %s", type(exc).__name__)
                return JSONResponse({"detail": "workload_verification_unavailable"}, status_code=503)
            if isinstance(exc, WorkloadIdentityError):
                return JSONResponse({"detail": str(exc)[:120]}, status_code=401)
            log.warning("Director workload request rejected: %s", type(exc).__name__)
            return JSONResponse({"detail": "workload_request_invalid"}, status_code=403)
        return await call_next(request)

    def _authenticate(credentials, request) -> bool:
        if request is None:
            return False
        context = getattr(request.state, "request_context", None)
        identity = getattr(request.state, "auth_identity", None)
        if context is not None and getattr(context, "workspace_id", None):
            # A workspace context is not proof of authentication by itself.
            # Canonical middleware binds both objects after validating the
            # credential; fail closed if the trusted identity is absent/invalid.
            return bool(identity is not None and getattr(identity, "valid", False))

        master_token = (os.getenv("MASTER_API_TOKEN", "") or "").strip()
        service_token = (os.getenv("PYTHON_SERVICE_TOKEN", "") or "").strip()
        accepted = [t for t in (master_token, service_token) if t]
        if not accepted:
            return False

        token = ""
        if credentials:
            token = credentials.credentials
        if not token:
            token = (
                request.headers.get("X-API-Key", "")
                or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            )
        if not token or not isinstance(token, str):
            return False
        return any(hmac.compare_digest(token, t) for t in accepted)

    def _workspace_id(request):
        """Return the trusted workspace for tenant-scoped requests, if any."""
        context = getattr(request.state, "request_context", None) if request is not None else None
        workspace_id = getattr(context, "workspace_id", None) if context is not None else None
        return str(workspace_id) if workspace_id else None

    def _proposal_in_workspace(proposal, request) -> bool:
        workspace_id = _workspace_id(request)
        if workspace_id is None or getattr(
            getattr(request.state, "request_context", None), "species_privileges", False
        ):
            return True
        return bool(proposal is not None and getattr(proposal, "workspace_id", None) == workspace_id)

    def _task_in_workspace(task, request) -> bool:
        """Enforce explicit task ownership, retaining legacy proposal scoping.

        Workspace-owned tasks are never made visible through a proposal from a
        different workspace. Legacy tasks without workspace_id retain the
        existing proposal-based visibility rule.
        """
        workspace_id = _workspace_id(request)
        context = getattr(request.state, "request_context", None) if request is not None else None
        if workspace_id is None or getattr(context, "species_privileges", False):
            return True
        if task is None:
            return False
        task_workspace_id = getattr(task, "workspace_id", None)
        if task_workspace_id:
            return str(task_workspace_id) == workspace_id
        proposal_id = getattr(task, "proposal_id", None)
        proposal = director.proposals.get(proposal_id) if proposal_id else None
        return _proposal_in_workspace(proposal, request)

    def _trusted_actor(request, fallback: str = "admin") -> str:
        context = getattr(request.state, "request_context", None) if request is not None else None
        principal_id = getattr(context, "principal_id", None) if context is not None else None
        if principal_id:
            return str(principal_id)[:100]
        return fallback

    def _trusted_human_actor(request) -> str:
        context = getattr(request.state, "request_context", None) if request is not None else None
        principal_id = getattr(context, "principal_id", None) if context is not None else None
        if (
            not principal_id
            or context is None
            or str(getattr(context, "principal_type", "") or "").lower() != "human"
            or str(getattr(context, "auth_method", "") or "").lower() != "supabase_jwt"
            or getattr(context, "species_privileges", False)
        ):
            raise HTTPException(403, "A trusted human actor identity is required")
        return str(principal_id)[:128]

    def _require_workspace_task_operator(task, request) -> None:
        task_workspace_id = (
            task.get("workspace_id") if isinstance(task, dict)
            else getattr(task, "workspace_id", None)
        )
        if not task_workspace_id:
            return
        _require_human_workspace_operator(request, str(task_workspace_id))

    async def _load_visible_task(task_id: str, request, *, mission_id: Optional[str] = None):
        """Return a task visible to this request, hydrating one workspace task if needed."""
        task = director.tasks.get(task_id)
        if task is None:
            workspace_id = _workspace_id(request)
            context = getattr(request.state, "request_context", None)
            if workspace_id and not getattr(context, "species_privileges", False):
                try:
                    task = await director.hydrate_task(
                        task_id, workspace_id=workspace_id, mission_id=mission_id,
                    )
                except RuntimeError as exc:
                    if str(exc) in {"workspace_task_read_unavailable", "workspace_task_record_invalid"}:
                        raise HTTPException(503, "Workspace task state is temporarily unavailable") from exc
                    raise
        if task is None or not _task_in_workspace(task, request):
            raise HTTPException(404, "Task not found")
        if mission_id is not None and str(getattr(task, "mission_id", "") or "") != str(mission_id):
            raise HTTPException(404, "Mission task not found")
        return task

    def _require_platform_scope(request) -> None:
        """Require a trusted platform identity for shared Director state.

        A successfully authenticated MASTER_API_TOKEN is the explicit
        platform-operator credential when middleware has not attached a
        RequestContext. Workspace/service tokens never receive this fallback.
        """
        context = getattr(request.state, "request_context", None) if request is not None else None
        if context is None:
            master = (os.getenv("MASTER_API_TOKEN", "") or "").strip()
            supplied = (
                request.headers.get("X-API-Key", "")
                or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            ) if request is not None else ""
            if master and supplied and hmac.compare_digest(supplied, master):
                return
            from fastapi import HTTPException
            raise HTTPException(
                status_code=403,
                detail="Platform identity required for this Director operation",
            )
        is_platform_operator = (
            bool(getattr(context, "species_privileges", False))
            or str(getattr(context, "platform_role", "") or "").lower() == "super_admin"
        )
        if not is_platform_operator:
            from fastapi import HTTPException
            raise HTTPException(
                status_code=403,
                detail="This Director operation changes platform-wide state and requires platform operator privileges",
            )

    async def _require_auth(request, credentials=None, *, write: bool = False) -> None:
        if not _authenticate(credentials, request):
            if request is not None and getattr(request.state, "request_context", None) is None:
                master = (os.getenv("MASTER_API_TOKEN", "") or "").strip()
                service = (os.getenv("PYTHON_SERVICE_TOKEN", "") or "").strip()
                if not master and not service:
                    raise HTTPException(
                        status_code=503,
                        detail="Director authentication service is not configured",
                    )
            raise HTTPException(status_code=401, detail="Authentication required")

        # KCPG authenticates with the species service credential, then binds
        # the actual human actor through the shared, short-lived HMAC envelope.
        # Never infer the human actor from unsigned X-User headers.
        if request is not None and any(
            request.headers.get(name)
            for name in (
                "X-KCPG-Context-Timestamp",
                "X-KCPG-Context-Signature",
                "X-KCPG-Context-Actor-ID",
            )
        ):
            from core.security.deps import require_auth_context
            await require_auth_context(request)

        if write and request is not None:
            context = getattr(request.state, "request_context", None)
            if context is not None and not getattr(context, "species_privileges", False):
                role = str(getattr(context, "role", "viewer") or "viewer").lower()
                if role not in {"operator", "admin", "owner"}:
                    raise HTTPException(
                        status_code=403,
                        detail="Director mutation requires operator role or above",
                    )

    def _persistent_supervisor_identity(request):
        from .supervision.contracts import ScopeType, SupervisorIdentity, SupervisorScope

        context = getattr(request.state, "request_context", None) if request is not None else None
        workspace_id = getattr(context, "workspace_id", None) if context is not None else None
        if workspace_id and not _is_platform_supervisor_scope(context):
            return SupervisorIdentity(
                SupervisorScope(ScopeType.WORKSPACE, str(workspace_id)),
                "director-ambient",
                "supervision/v1",
            )
        _require_platform_scope(request)
        return SupervisorIdentity(
            SupervisorScope(ScopeType.PLATFORM, "platform"),
            "director-platform-supervisor",
            str(os.environ.get("KDO_DIRECTOR_SUPERVISION_POLICY_VERSION", "supervision/v1")).strip() or "supervision/v1",
        )

    def _persistent_supervisor_store():
        from .supervision.store import PersistentSupervisorStore
        try:
            return PersistentSupervisorStore(director.store)
        except TypeError as exc:
            raise HTTPException(
                status_code=503,
                detail="Persistent Director storage is not configured",
            ) from exc

    def _require_supervisor_reconciliation_operator(request) -> str:
        context = getattr(request.state, "request_context", None) if request is not None else None
        identity = getattr(request.state, "auth_identity", None) if request is not None else None
        principal_id = getattr(context, "principal_id", None) if context is not None else None
        if context is None or identity is None or not getattr(identity, "valid", False) or not principal_id:
            raise HTTPException(
                status_code=403,
                detail="A signed human operator identity is required for supervisory reconciliation",
            )
        workspace_id = getattr(context, "workspace_id", None)
        if workspace_id and not _is_platform_supervisor_scope(context):
            role = str(getattr(context, "role", "viewer") or "viewer").lower()
            if role not in {"operator", "admin", "owner"}:
                raise HTTPException(403, "Workspace operator role is required for supervisory reconciliation")
        else:
            _require_platform_scope(request)
        return str(principal_id)[:160]


    def _worker_wave_observability_enabled() -> bool:
        return (os.getenv("KDO_DIRECTOR_WORKER_WAVE_OBSERVABILITY_ENABLED", "") or "").strip().lower() in {"1", "true", "yes", "on"}

    def _worker_wave_reconciliation_enabled() -> bool:
        return (os.getenv("KDO_DIRECTOR_WORKER_WAVE_RECONCILIATION_ENABLED", "") or "").strip().lower() in {"1", "true", "yes", "on"}

    def _colony_observability_enabled() -> bool:
        return (os.getenv("KDO_DIRECTOR_COLONY_OBSERVABILITY_ENABLED", "") or "").strip().lower() in {"1", "true", "yes", "on"}

    def _dispatch_slo_enabled() -> bool:
        return (os.getenv("KDO_DIRECTOR_DISPATCH_SLO_ENABLED", "") or "").strip().lower() in {"1", "true", "yes", "on"}

    def _safe_evidence_refs(value):
        if not isinstance(value, list):
            return []
        refs = []
        for item in value[:10]:
            if isinstance(item, str):
                if not re.match(r"https?://", item.strip(), re.IGNORECASE):
                    refs.append(item[:250])
            elif isinstance(item, Mapping):
                cleaned = {}
                for key in ("id", "ref", "kind", "type", "label"):
                    candidate = item.get(key)
                    if isinstance(candidate, (str, int)) and str(candidate).strip():
                        cleaned[key] = str(candidate)[:200]
                if cleaned:
                    refs.append(cleaned)
        return refs

    def _safe_wave_summary(value):
        if not isinstance(value, Mapping):
            return {}
        result = {}
        summary = value.get("summary")
        if isinstance(summary, str) and summary.strip():
            summary_text = summary.strip()[:2000]
            summary_text = re.sub(r"(?i)\bBearer\s+[^\s]+", "Bearer [redacted]", summary_text)
            summary_text = re.sub(r"(?i)\b(api[_-]?key|token|password|secret)\s*[:=]\s*[^\s,;]+", r"\1=[redacted]", summary_text)
            summary_text = re.sub(r"https?://\S+", "[external-reference]", summary_text, flags=re.IGNORECASE)
            result["summary"] = summary_text
        refs = _safe_evidence_refs(value.get("evidence_refs"))
        if refs:
            result["evidence_refs"] = refs
        for key in ("completed_count", "failed_count", "unknown_count", "reserved_count"):
            count = value.get(key)
            if isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= 4:
                result[key] = count
        return result

    def _safe_stop_reason(value):
        if not isinstance(value, str):
            return None
        token = value.split(":", 1)[0].strip()
        return token[:80] if re.fullmatch(r"[A-Za-z0-9_]{1,80}", token) else None

    def _safe_wave_agent(value):
        if not isinstance(value, Mapping):
            return {}
        agent = {}
        for key in ("agent_id", "task_id", "engine_id", "capability", "status", "estimated_tokens", "created_at", "updated_at", "claimed_at", "finished_at"):
            candidate = value.get(key)
            if candidate is not None:
                agent[key] = candidate
        agent["result_summary"] = _safe_wave_summary(value.get("result_summary"))
        agent["stop_reason_code"] = _safe_stop_reason(value.get("stop_reason"))
        return agent

    def _safe_wave(value, *, detail=False, recovery=None):
        if not isinstance(value, Mapping):
            return {}
        wave = {}
        for key in ("wave_id", "mission_id", "status", "estimated_tokens", "created_at", "updated_at", "lease_expires_at"):
            candidate = value.get(key)
            if candidate is not None:
                wave[key] = candidate
        selected = value.get("selected_agent_ids")
        wave["selected_agent_count"] = len(selected) if isinstance(selected, list) else 0
        wave["result_summary"] = _safe_wave_summary(value.get("result_summary"))
        wave["stop_reason_code"] = _safe_stop_reason(value.get("stop_reason"))
        if detail:
            agents = value.get("agents")
            wave["agents"] = [_safe_wave_agent(item) for item in agents[:4]] if isinstance(agents, list) else []
            wave["resource_limits"] = {
                "wave_agents_max": 4,
                "mission_agents_max": 8,
                "concurrent_agents_max": 4,
                "agents_per_task_max": 3,
                "estimated_tokens_max": 12000,
            }
        if recovery:
            wave["recovery_assessment"] = {
                "classification": recovery.get("recovery_classification"),
                "automatic_retry_permitted": False,
                "explanation": {
                    "not_dispatched": "Only reserved agents remain; this is evidence of no dispatch, not permission to retry.",
                    "partial_not_dispatched": "Completed work exists and remaining agents are reserved; any further action requires a separate governed decision.",
                    "outcome_unknown": "Dispatch or execution may have occurred; preserve the hold and do not retry automatically.",
                    "review_required": "The evidence does not establish a safe recovery outcome; operator review is required.",
                }.get(recovery.get("recovery_classification"), "No automatic recovery action is permitted."),
            }
        else:
            status = str(value.get("status") or "")
            wave["recovery_assessment"] = {
                "classification": "not_applicable" if status in {"completed", "partial", "failed"} else "assessment_unavailable",
                "automatic_retry_permitted": False,
                "explanation": "No read-only recovery classification was confirmed; no dispatch, retry, or reconciliation action was performed.",
            }
        wave["advisory_only"] = True
        wave["external_action_authority_granted"] = False
        return wave

    def _mission_runtime_enabled() -> bool:
        return (os.getenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "") or "").strip().lower() in {"1", "true", "yes", "on"}

    def _get_mission_runtime():
        if not _mission_runtime_enabled():
            raise HTTPException(404, "Director native mission runtime is disabled")
        runtime = getattr(app.state, "director_mission_runtime", None)
        if runtime is not None:
            return runtime
        try:
            from .orchestration.runtime import MissionOrchestrationRuntime
            from .orchestration.store import MissionRuntimeStore
            from .orchestration.registry_factory import build_default_adapter_registry

            def _sync_task_state(task_id, status, result, error):
                task = director.tasks.get(task_id)
                if task is None:
                    return
                task.status = Status(status)
                if result is not None:
                    task.result = dict(result)
                if error is not None:
                    task.error = str(error)[:2000]

            def _resolve_capability_mode(capability_name: str) -> str | None:
                capability = director.capabilities.get(capability_name)
                if capability is None:
                    return None
                mode = getattr(capability, "governance_mode", None)
                return str(getattr(mode, "value", mode) or "")

            resource_controller = None
            resource_cost_estimator = None
            ledger_path = str(
                os.environ.get("KDO_DIRECTOR_RESOURCE_LEDGER_PATH") or ""
            ).strip()
            if ledger_path:
                raw_cost_rate = os.environ.get(
                    "KDO_DIRECTOR_RESOURCE_COST_PER_1K_TOKENS_USD"
                )
                try:
                    cost_rate = float(raw_cost_rate)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise RuntimeError(
                        "KDO_DIRECTOR_RESOURCE_COST_PER_1K_TOKENS_USD_required"
                    ) from exc
                if not math.isfinite(cost_rate) or cost_rate <= 0:
                    raise RuntimeError(
                        "KDO_DIRECTOR_RESOURCE_COST_PER_1K_TOKENS_USD_invalid"
                    )

                from .resource_controller import ResourceController
                from .resource_governor import ResourceGovernor, SqliteResourceLedger

                resource_controller = ResourceController(
                    governor=ResourceGovernor(
                        SqliteResourceLedger(ledger_path), require_durable=True
                    )
                )

                def resource_cost_estimator(
                    engine_id: str, capability: str, estimated_tokens: int
                ) -> float:
                    # Operator-configured conservative blended rate. A provider-
                    # specific estimator can replace this callback when model
                    # routing exposes trusted per-model pricing metadata.
                    return cost_rate * max(1, int(estimated_tokens)) / 1000.0
            from .evidence_verification import (
                EvidenceRegistry,
                VerificationAuthority,
                VerificationContractError,
            )

            verification_components = getattr(app.state, "verification_components", None)
            explicit_trusted_keys = str(
                os.getenv("KDO_DIRECTOR_TRUSTED_VERIFIER_KEYS") or ""
            ).strip()
            try:
                if verification_components is not None and not explicit_trusted_keys:
                    # In the in-process topology the web app already owns the
                    # verifier component. Derive only its public key here; the
                    # private signing key never leaves the verifier component.
                    signing_key = verification_components.signing_key
                    verification_authority = VerificationAuthority(
                        trusted_verifiers={
                            signing_key.verifier_id: signing_key.public_key_b64url()
                        }
                    )
                else:
                    verification_authority = VerificationAuthority.from_environment()
            except VerificationContractError as exc:
                # Misconfigured verifier keys must not become a permissive
                # authority. Keep the empty authority so every verification
                # fails closed and report the configuration error.
                log.warning(
                    "Director verification authority configuration invalid: %s", exc
                )
                verification_authority = VerificationAuthority()
            if not verification_authority.has_trusted_verifiers:
                log.warning(
                    "Director trusted verifier keys are not configured; "
                    "independent task verification will fail closed"
                )
            evidence_registry = EvidenceRegistry(
                verification_authority=verification_authority
            )
            native_verification_client = None
            evidence_source = None
            explicit_verifier_id = str(
                os.getenv("KDO_DIRECTOR_NATIVE_VERIFIER_ID") or ""
            ).strip()
            explicit_verifier_origin = str(
                os.getenv("KDO_DIRECTOR_NATIVE_VERIFIER_ORIGIN") or ""
            ).strip()
            trusted_verifier_ids = set(
                getattr(verification_authority, "trusted_verifier_ids", ()) or ()
            )
            if verification_components is not None:
                signing_key = verification_components.signing_key
                in_process_verifier_id = str(signing_key.verifier_id or "").strip()
                in_process_verifier_origin = str(
                    os.getenv("KDO_VERIFICATION_PUBLIC_ORIGIN") or ""
                ).strip()
                selectors_match = (
                    (not explicit_verifier_id or explicit_verifier_id == in_process_verifier_id)
                    and (
                        not explicit_verifier_origin
                        or explicit_verifier_origin.rstrip("/") == in_process_verifier_origin.rstrip("/")
                    )
                )
                verifier_id = explicit_verifier_id or in_process_verifier_id
                verifier_origin = explicit_verifier_origin or in_process_verifier_origin
                if (
                    selectors_match
                    and verifier_origin
                    and verifier_id in trusted_verifier_ids
                    and verification_authority.has_trusted_verifiers
                ):
                    try:
                        from .native_verification_client import (
                            build_in_process_native_verification_client,
                        )
                        verification_authority, native_verification_client = (
                            build_in_process_native_verification_client(
                                app,
                                verification_components=verification_components,
                                base_url=verifier_origin,
                                authority=verification_authority,
                                timeout_seconds=30.0,
                            )
                        )
                        evidence_source = verification_components.evidence_source
                    except Exception as exc:
                        log.warning(
                            "Director in-process verifier client disabled outcome=%s",
                            type(exc).__name__,
                        )
                else:
                    log.info(
                        "Director in-process verifier client disabled; origin, identity or trust binding is incomplete"
                    )
            else:
                # Standalone verifier deployments retain the explicit public
                # selector and trusted-public-key configuration path.
                verifier_id = explicit_verifier_id
                verifier_origin = explicit_verifier_origin
                if (
                    verifier_id
                    and verifier_origin
                    and verifier_id in trusted_verifier_ids
                    and verification_authority.has_trusted_verifiers
                ):
                    from .native_verification_client import (
                        DirectorNativeVerificationClient,
                        DirectorWorkloadVerificationCredentialProvider,
                    )
                    native_verification_client = DirectorNativeVerificationClient(
                        base_url=verifier_origin,
                        credential_provider=DirectorWorkloadVerificationCredentialProvider(),
                        authority=verification_authority,
                        expected_verifier_id=verifier_id,
                        timeout_seconds=30.0,
                    )
                else:
                    log.info(
                        "Director native verifier client disabled; trusted verifier identity/origin is not fully configured"
                    )

            # OODA learning is enabled only when the canonical Director store
            # is durable. Never silently fall back to process-local learning.
            from .ooda_store import build_durable_ooda_learner

            ooda_learner = build_durable_ooda_learner(
                director_store=director.store,
                verification_authority=verification_authority,
                evidence_registry=evidence_registry,
            )
            if ooda_learner is None:
                log.warning(
                    "Director OODA learning unavailable: canonical durable Supabase store required"
                )

            runtime = MissionOrchestrationRuntime(
                store=MissionRuntimeStore(director.store),
                adapters=build_default_adapter_registry(director_store=director.store),
                task_state_callback=_sync_task_state,
                advisory_capability_resolver=_resolve_capability_mode,
                resource_controller=resource_controller,
                resource_cost_estimator=resource_cost_estimator,
                verification_authority=verification_authority,
                evidence_registry=evidence_registry,
                evidence_source=evidence_source,
                native_verification_client=native_verification_client,
                ooda_learner=ooda_learner,
            )
            app.state.director_verification_authority = verification_authority
            app.state.director_evidence_registry = evidence_registry
            app.state.director_mission_runtime = runtime
            return runtime
        except Exception as exc:
            log.exception("Director native mission runtime initialization failed")
            raise HTTPException(503, "Director native mission runtime is not ready") from exc

    async def _get_workspace_mission_task(runtime, *, task_id: str, workspace_id: str, mission_id: str):
        """Load one canonical task through its exact workspace and mission scope."""
        task_row = await runtime.store.get_workspace_task(
            task_id=task_id,
            workspace_id=workspace_id,
            mission_id=mission_id,
        )
        if task_row is None:
            raise HTTPException(404, "Mission task not found")
        task_payload = task_row.get("payload")
        if not isinstance(task_payload, Mapping):
            raise HTTPException(409, "Persisted mission task context is invalid")
        return task_row, task_payload

    def _persisted_verification_attester(state_snapshot, task_id: str) -> str:
        """Return the attester stored with a committed task verification, if any.

        An empty string means the snapshot does not carry verification
        provenance; callers must not treat that as "verified by the current
        caller".
        """
        state = state_snapshot if isinstance(state_snapshot, Mapping) else {}
        task_results = state.get("task_results")
        task_result = (task_results or {}).get(task_id) if isinstance(task_results, Mapping) else None
        if not isinstance(task_result, Mapping):
            return ""
        return str(task_result.get("verification_attested_by") or "").strip()

    def _persisted_verification_status(state_snapshot, task_id: str) -> dict:
        """Report only the verification basis actually persisted for this task."""
        from .evidence_verification import (
            VERIFICATION_PROVENANCE_INDEPENDENT,
            VERIFICATION_PROVENANCE_INDEPENDENT_ADVISORY,
        )

        state = state_snapshot if isinstance(state_snapshot, Mapping) else {}
        task_results = state.get("task_results")
        task_result = (
            (task_results or {}).get(task_id)
            if isinstance(task_results, Mapping)
            else None
        )
        task_result = task_result if isinstance(task_result, Mapping) else {}
        provenance = str(task_result.get("verification_provenance") or "").strip()
        verifier_id = str(task_result.get("verification_verifier_id") or "").strip()
        producer_id = str(task_result.get("verification_producer_id") or "").strip()
        record_payload = task_result.get("verification_record")
        validated = bool(
            provenance
            in {
                VERIFICATION_PROVENANCE_INDEPENDENT,
                VERIFICATION_PROVENANCE_INDEPENDENT_ADVISORY,
            }
            and task_result.get("verification_independent") is True
            and task_result.get("verification_result") == "PASS"
            and isinstance(record_payload, Mapping)
            and verifier_id
            and producer_id
            and verifier_id != producer_id
        )
        return {
            "verification_provenance": provenance or "unverified",
            "verification_status": "validated" if validated else "unverified",
            "verification_blocked": not validated,
            "verification_reference_independently_validated": validated,
            "verification_verifier_id": verifier_id or None,
            "verification_result": str(task_result.get("verification_result") or "")
            or None,
        }

    def _verification_configuration_status(runtime) -> dict:
        """Truthful trust-boundary status; never exposes key material."""
        authority = getattr(runtime, "verification_authority", None)
        registry = getattr(runtime, "evidence_registry", None)
        trusted_keys = bool(
            authority is not None
            and getattr(authority, "has_trusted_verifiers", False)
        )
        trusted_evidence_source = bool(
            getattr(runtime, "trusted_evidence_source_connected", False)
        )
        blocked = not (trusted_keys and trusted_evidence_source)
        return {
            "verification_blocked": blocked,
            "verification_status": "blocked" if blocked else "unverified",
            "verification_ready": not blocked,
            "trusted_verifier_keys_configured": trusted_keys,
            "trusted_verifier_ids": list(
                getattr(authority, "trusted_verifier_ids", ()) or ()
            ),
            "trust_boundary": str(
                getattr(authority, "trust_boundary", "unconfigured_local_only")
            ),
            "evidence_registry_attached": registry is not None,
            "trusted_evidence_source_configured": trusted_evidence_source,
            "trusted_evidence_source_scope": (
                "kdo_system_testing_evidence_chain" if trusted_evidence_source else "none"
            ),
            "trusted_evidence_source_producers": (
                ["kdo-system-testing-evidence-chain"] if trusted_evidence_source else []
            ),
            "blocked_reason": (
                None if not blocked else "trusted_evidence_source_unavailable"
            ),
            "operator_role": "attester",
            "independent_verification_required": True,
            "trusted_verifier_keys_env": "KDO_DIRECTOR_TRUSTED_VERIFIER_KEYS",
            "documentation": "docs/WP04_VERIFICATION_AUTHORITY_CONTRACT.md",
        }

    async def _require_workspace_mission(request):
        workspace_id = _workspace_id(request)
        context = getattr(request.state, "request_context", None)
        # A species service credential alone is not a human workspace actor.
        # KCPG must provide a signed actor envelope; verify it and replace the
        # machine context with the trusted user before workspace-scoped work.
        if context is not None and getattr(context, "species_privileges", False):
            from core.security.deps import require_auth_context
            context = await require_auth_context(request)
            workspace_id = str(getattr(context, "workspace_id", "") or "")
        if not workspace_id or context is None or getattr(context, "species_privileges", False):
            raise HTTPException(403, "A trusted workspace identity is required")
        return workspace_id

    def _require_human_workspace_operator(request, workspace_id: str) -> str:
        context = getattr(request.state, "request_context", None)
        return _require_human_workspace_operator_context(context, workspace_id)

    def _require_human_or_advisory_swarm_director(request, workspace_id: str) -> str:
        return _require_human_or_advisory_swarm_director_context(
            getattr(request.state, "request_context", None),
            getattr(request.state, "auth_identity", None),
            getattr(request.state, "workload_principal", None),
            workspace_id,
        )


    async def _load_canonical_workspace_task(runtime, *, task_id: str, workspace_id: str, mission_id: str) -> dict:
        """Read only the task owned by this workspace and mission."""
        row = await runtime.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        payload = row.get("payload") if isinstance(row, dict) else None
        if not isinstance(payload, dict):
            raise HTTPException(404, "Mission task not found")
        return payload

    @app.post("/missions/{mission_id}/editorial-draft")
    async def stage_workspace_mission_editorial_draft(
        mission_id: str,
        request: Request,
        task_id: Optional[str] = None,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Stage a completed Director text contribution in the existing post-draft inbox.

        This is an explicit human operator action. It never approves a task,
        creates a DecisionGate decision, schedules a post, or invokes publishing.
        """
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor_id = _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        draft_store = getattr(app.state, "director_editorial_draft_store", None)
        if draft_store is None:
            raise HTTPException(503, "Durable editorial draft storage is unavailable")

        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
        except Exception as exc:
            log.warning("Director editorial draft mission read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission review data is temporarily unavailable") from exc

        if snapshot.status != "partial" or snapshot.phase != "review":
            raise HTTPException(409, "Only a finalized advisory mission in review can be staged")
        state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, dict) else {}
        if (
            state.get("authority") != "none"
            or state.get("advisory_only") is not True
            or state.get("external_actions_authorized") is not False
        ):
            raise HTTPException(409, "Mission authority state is not eligible for editorial staging")

        task_ids = state.get("task_ids")
        if not isinstance(task_ids, list) or not task_ids or len(task_ids) > 50:
            raise HTTPException(409, "Mission task manifest is unavailable or exceeds the review bound")

        draft_tasks = []
        task_rows = {}
        for canonical_task_id in task_ids:
            row = await runtime.store.get_workspace_task(
                task_id=str(canonical_task_id),
                workspace_id=workspace_id,
                mission_id=mission_id,
            )
            if not isinstance(row, Mapping):
                continue
            payload = row.get("payload")
            if not isinstance(payload, Mapping):
                continue
            task_rows[str(canonical_task_id)] = row
            if (
                payload.get("engine_id") == "content_drafting"
                and payload.get("capability") == "content.draft_text"
            ):
                draft_tasks.append((str(canonical_task_id), row, payload))

        if task_id:
            draft_tasks = [item for item in draft_tasks if item[0] == task_id]
        if len(draft_tasks) != 1:
            raise HTTPException(409, "Exactly one eligible content-drafting task is required")
        canonical_task_id, draft_row, draft_payload = draft_tasks[0]
        if (
            draft_row.get("status") not in {"planned", "approval_required"}
            or draft_payload.get("workspace_id") != workspace_id
            or draft_payload.get("mission_id") != mission_id
            or draft_payload.get("scope_type") != "workspace"
            or draft_payload.get("authority") != "none"
            or draft_payload.get("advisory_only") is not True
            or draft_payload.get("execution_authority_granted") is not False
            or draft_payload.get("external_actions_authorized") is not False
        ):
            raise HTTPException(409, "Canonical draft task is not in an unapproved advisory state")

        agents = state.get("agents") if isinstance(state.get("agents"), Mapping) else {}
        draft_agents = [
            (str(agent_id), agent)
            for agent_id, agent in agents.items()
            if isinstance(agent, Mapping)
            and agent.get("task_id") == canonical_task_id
            and agent.get("engine_id") == "content_drafting"
            and agent.get("capability") == "content.draft_text"
            and agent.get("status") == "completed"
            and isinstance(agent.get("contribution"), Mapping)
            and agent["contribution"].get("status") == "completed"
            and agent["contribution"].get("authority") == "none"
            and agent["contribution"].get("side_effect_class") == "advisory_only"
        ]
        if len(draft_agents) != 1:
            raise HTTPException(409, "A single completed advisory text contribution is required")
        draft_agent_id, draft_agent = draft_agents[0]
        contribution = draft_agent["contribution"]
        caption = contribution.get("summary")
        if (
            not isinstance(caption, str)
            or not caption.strip()
            or len(caption.strip()) > 3000
            or caption.strip().endswith("?")
        ):
            raise HTTPException(409, "The advisory contribution is not a valid reviewable caption")

        dependency_ids = draft_payload.get("depends_on")
        if not isinstance(dependency_ids, list) or not dependency_ids:
            raise HTTPException(409, "A completed Knowledge Base dependency is required")
        knowledge_sources = []
        for dependency_id in dependency_ids:
            dependency_id = str(dependency_id)
            dependency_row = task_rows.get(dependency_id)
            if dependency_row is None:
                dependency_row = await runtime.store.get_workspace_task(
                    task_id=dependency_id,
                    workspace_id=workspace_id,
                    mission_id=mission_id,
                )
            dependency_payload = dependency_row.get("payload") if isinstance(dependency_row, Mapping) else None
            if (
                not isinstance(dependency_payload, Mapping)
                or dependency_payload.get("engine_id") != "knowledge_base"
                or dependency_payload.get("capability") != "knowledge.retrieve_brand_material"
                or dependency_payload.get("workspace_id") != workspace_id
                or dependency_payload.get("mission_id") != mission_id
                or dependency_payload.get("brand_id") != draft_payload.get("brand_id")
            ):
                continue
            kb_agents = [
                agent for agent in agents.values()
                if isinstance(agent, Mapping)
                and agent.get("task_id") == dependency_id
                and agent.get("engine_id") == "knowledge_base"
                and agent.get("capability") == "knowledge.retrieve_brand_material"
                and agent.get("status") == "completed"
                and isinstance(agent.get("contribution"), Mapping)
                and agent["contribution"].get("status") == "completed"
                and agent["contribution"].get("authority") == "none"
                and agent["contribution"].get("side_effect_class") == "advisory_only"
            ]
            if len(kb_agents) != 1:
                continue
            kb_contribution = kb_agents[0]["contribution"]
            kb_summary = str(kb_contribution.get("summary") or "")
            topic_match = re.search(r"(?m)^KB_TOPIC:\s*(.{1,300})$", kb_summary)
            evidence = kb_contribution.get("evidence")
            evidence = evidence if isinstance(evidence, list) else []
            trusted_evidence = [
                {
                    "ref": str(item.get("ref"))[:256],
                    "title": str(item.get("title") or "")[:300],
                }
                for item in evidence
                if isinstance(item, Mapping)
                and str(item.get("ref") or "").startswith("kdo-kb:")
            ]
            if topic_match and "KB_SOURCE_MATERIAL:" in kb_summary and trusted_evidence:
                knowledge_sources.append({
                    "task_id": dependency_id,
                    "topic": topic_match.group(1).strip(),
                    "evidence": trusted_evidence[:20],
                })

        if len(knowledge_sources) != 1:
            raise HTTPException(409, "Exactly one completed brand-scoped Knowledge Base source is required")
        brand_id = str(draft_payload.get("brand_id") or "").strip()
        if not brand_id:
            raise HTTPException(409, "Canonical draft task has no brand binding")

        topic = knowledge_sources[0]["topic"]
        rationale = contribution.get("findings")
        rationale = rationale[0][:1000] if isinstance(rationale, list) and rationale and isinstance(rationale[0], str) else ""
        draft_id = "director-" + hashlib.sha256(
            f"{workspace_id}|{mission_id}|{canonical_task_id}".encode("utf-8")
        ).hexdigest()[:32]
        created_at = str(contribution.get("recorded_at") or datetime.now(timezone.utc).isoformat())
        # The drafting adapter defaults to Facebook when no channel is supplied.
        try:
            draft = await draft_store.set(draft_id, {
                "draft_id": draft_id,
                "title": caption.strip(),
                "content": caption.strip(),
                "text": caption.strip(),
                "caption": caption.strip(),
                "topic": topic,
                "channel": "facebook",
                "platform": "facebook",
                "platforms": ["facebook"],
                "category": "facebook",
                "brand_id": brand_id,
                "workspace_id": workspace_id,
                "state": "draft",
                "status": "draft",
                "created_at": created_at,
                "source": "director_advisory_mission",
                "source_metadata": {
                    "mission_id": mission_id,
                    "task_id": canonical_task_id,
                    "agent_id": draft_agent_id,
                    "knowledge_task_id": knowledge_sources[0]["task_id"],
                    "knowledge_evidence": knowledge_sources[0]["evidence"],
                    "rationale": rationale,
                    "staged_by": actor_id,
                },
                "editorial_review": {
                    "status": "pending",
                    "required": True,
                    "approval_granted": False,
                    "publish_authorized": False,
                },
                "approval_granted": False,
                "publish_authorized": False,
            })
        except Exception as exc:
            log.warning("Director editorial draft persistence failed: %s", type(exc).__name__)
            raise HTTPException(503, "Editorial draft storage is temporarily unavailable") from exc
        return {
            "status": "review_required",
            "draft_id": draft_id,
            "draft": draft,
            "workspace_id": workspace_id,
            "mission_id": mission_id,
            "canonical_task_status": draft_row.get("status"),
            "task_approved": False,
            "execution_authority_granted": False,
            "publish_authorized": False,
            "idempotent_key": draft_id,
            "editorial_inbox": "/posts?state=draft",
        }

    @app.post("/missions/{mission_id}/orchestration/publish/handoff")
    async def director_autonomous_publish_handoff(
        mission_id: str, request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Queue one bounded autonomous publish from a verified Director mission."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        director_agent_id = _require_director_publish_handoff_context(
            getattr(request.state, "request_context", None),
            getattr(request.state, "auth_identity", None),
            getattr(request.state, "workload_principal", None),
            workspace_id,
        )
        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        except Exception as exc:
            log.warning("Director publish handoff mission read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission handoff evidence is temporarily unavailable") from exc
        if snapshot.status != "partial" or snapshot.phase != "review":
            raise HTTPException(409, "Only a finalized advisory mission in review can enter the publish handoff")
        state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, Mapping) else {}
        if (state.get("authority") != "none" or state.get("advisory_only") is not True
            or state.get("execution_authority_granted", False) is not False
            or state.get("external_actions_authorized") is not False):
            raise HTTPException(409, "Mission state is not an advisory-only publish candidate")

        try:
            mission = await runtime.store.get_mission(
                mission_id=mission_id, scope_type="workspace", workspace_id=workspace_id,
            )
            workspace_plan_id = str((mission or {}).get("workspace_plan_id") or "").strip()
            if not workspace_plan_id:
                raise HTTPException(409, "A persisted workspace-native mission plan is required")
            plan_row = await runtime.store.get_workspace_mission_plan(
                workspace_id=workspace_id, plan_id=workspace_plan_id,
            )
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Director publish handoff plan read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Persisted mission plan is temporarily unavailable") from exc
        if not isinstance(plan_row, Mapping) or not isinstance(plan_row.get("plan_payload"), Mapping):
            raise HTTPException(409, "Persisted mission plan is missing or invalid")
        plan = plan_row["plan_payload"]
        from services.director.scheduled_mission_admission import workspace_mission_plan_fingerprint
        recorded_fingerprint = plan.get("plan_fingerprint")
        computed_fingerprint = workspace_mission_plan_fingerprint(plan)
        if (plan_row.get("plan_id") != workspace_plan_id
            or plan_row.get("schema_version") != "kdo.director.workspace-mission-plan.v1"
            or plan.get("workspace_id") != workspace_id or plan.get("mission_id") != mission_id
            or plan_row.get("plan_fingerprint") != recorded_fingerprint
            or recorded_fingerprint != computed_fingerprint
            or plan.get("brand_id") != str(plan.get("brand_id") or "").strip()):
            raise HTTPException(409, "Persisted mission plan fingerprint or identity is invalid")
        idempotency_key = "director-mission-publish:" + mission_id
        expected_outbox_id = "obx_" + hashlib.sha256(
            f"{workspace_id}|{idempotency_key}".encode("utf-8")
        ).hexdigest()[:24]

        task_ids = plan.get("canonical_task_ids")
        snapshot_task_ids = getattr(snapshot, "task_ids", None)
        if (not isinstance(task_ids, list) or not task_ids or len(task_ids) > 50
            or task_ids != (mission or {}).get("task_ids")
            or (snapshot_task_ids is not None and task_ids != list(snapshot_task_ids))):
            raise HTTPException(409, "Persisted mission task manifest does not match runtime state")

        trigger_source = str(plan.get("trigger_source") or "").strip().lower()
        source_job = plan.get("source_job")
        manual_receipt = plan.get("manual_trigger_receipt")
        automation_job_id = None
        if trigger_source == "scheduled":
            required_source_fields = {
                "source_type", "workspace_id", "brand_id", "automation_job_id",
                "scheduler_job_id", "automation_job_idempotency_key", "idempotency_key",
                "request_id", "correlation_id", "request_fingerprint",
            }
            if (not isinstance(source_job, Mapping) or set(source_job) != required_source_fields
                or source_job.get("source_type") != "scheduled_automation_job"
                or source_job.get("workspace_id") != workspace_id
                or source_job.get("brand_id") != plan.get("brand_id")
                or source_job.get("request_id") != plan.get("request_id")
                or source_job.get("correlation_id") != plan.get("correlation_id")
                or source_job.get("request_fingerprint") != plan.get("request_fingerprint")
                or source_job.get("idempotency_key") != "scheduled-content:" + str(source_job.get("automation_job_idempotency_key") or "")
                or not re.fullmatch(r"[0-9a-f]{64}", str(source_job.get("request_fingerprint") or ""))):
                raise HTTPException(409, "Scheduled trigger provenance is not bound to this mission")
            try:
                source_record = await runtime.store.get_source_automation_job(
                    **_scheduled_source_job_lookup_identity(source_job, workspace_id)
                )
            except Exception as exc:
                raise HTTPException(503, "Scheduled source-job receipt is temporarily unavailable") from exc
            delegation_ok, delegation_reason = evaluate_source_job_delegation(
                source_record, source_job
            )
            if not delegation_ok:
                log.warning(
                    "Director publish handoff rejected: mission=%s automation_job=%s reason=%s",
                    mission_id,
                    source_job.get("automation_job_id"),
                    delegation_reason,
                )
                raise HTTPException(
                    409,
                    "Scheduled source job is not durably delegated to this mission",
                    headers={"X-KDO-Rejection-Reason": delegation_reason},
                )
            automation_job_id = source_job["automation_job_id"]
        elif trigger_source == "manual":
            required_manual_fields = {
                "source_type", "workspace_id", "brand_id", "request_id", "idempotency_key",
                "correlation_id", "request_fingerprint", "platform",
            }
            if (not isinstance(manual_receipt, Mapping) or set(manual_receipt) != required_manual_fields
                or manual_receipt.get("source_type") != "authenticated_manual_request"
                or manual_receipt.get("workspace_id") != workspace_id
                or manual_receipt.get("brand_id") != plan.get("brand_id")
                or manual_receipt.get("request_id") != plan.get("request_id")
                or manual_receipt.get("correlation_id") != plan.get("correlation_id")
                or manual_receipt.get("request_fingerprint") != plan.get("request_fingerprint")
                or manual_receipt.get("idempotency_key") != "manual-content:" + str(plan.get("request_id") or "")
                or not re.fullmatch(r"[0-9a-f]{64}", str(manual_receipt.get("request_fingerprint") or ""))):
                raise HTTPException(409, "Manual trigger provenance is not bound to this mission")
            supabase = getattr(getattr(runtime.store, "_store", None), "supabase", None)
            if supabase is None:
                raise HTTPException(503, "Manual trigger receipt storage is unavailable")
            try:
                receipt_response = await asyncio.to_thread(lambda: supabase.rpc(
                    "get_director_manual_mission_request", {
                        "p_workspace_id": workspace_id, "p_request_id": manual_receipt["request_id"],
                        "p_brand_id": manual_receipt["brand_id"],
                        "p_idempotency_key": manual_receipt["idempotency_key"],
                        "p_request_fingerprint": manual_receipt["request_fingerprint"],
                    },
                ).execute())
                durable_receipt = getattr(receipt_response, "data", None)
                if isinstance(durable_receipt, list): durable_receipt = durable_receipt[0] if durable_receipt else None
                if isinstance(durable_receipt, str): durable_receipt = json.loads(durable_receipt)
            except Exception as exc:
                raise HTTPException(503, "Manual trigger receipt verification failed") from exc
            durable_payload = durable_receipt.get("payload") if isinstance(durable_receipt, Mapping) else None
            if (not isinstance(durable_receipt, Mapping) or not isinstance(durable_payload, Mapping)
                or durable_receipt.get("trigger_source") != "manual"
                or durable_receipt.get("workspace_id") != workspace_id
                or durable_receipt.get("brand_id") != plan.get("brand_id")
                or durable_receipt.get("request_id") != plan.get("request_id")
                or durable_receipt.get("idempotency_key") != manual_receipt["idempotency_key"]
                or durable_receipt.get("request_fingerprint") != manual_receipt["request_fingerprint"]
                or durable_payload.get("request_id") != manual_receipt["request_id"]
                or durable_payload.get("workspace_id") != workspace_id
                or durable_payload.get("brand_id") != plan.get("brand_id")
                or durable_payload.get("idempotency_key") != manual_receipt["idempotency_key"]
                or durable_payload.get("request_fingerprint") != manual_receipt["request_fingerprint"]
                or durable_payload.get("trigger_source") != "manual"
                or durable_payload.get("correlation_id") != manual_receipt["correlation_id"]
                or durable_payload.get("platform") != manual_receipt["platform"]):
                raise HTTPException(409, "Durable manual trigger receipt does not match this mission")
            from services.director.scheduled_mission_admission import manual_publication_intent_requested
            if not manual_publication_intent_requested(durable_payload):
                raise HTTPException(
                    409,
                    "Manual trigger request is proposal-only and does not request publication",
                )
        else:
            raise HTTPException(409, "Only authenticated manual or due scheduled missions can publish")

        # A scheduled_posts queue mission carries a second, independent source
        # identity. Re-read that exact row at handoff time: the plan fingerprint
        # proves what was admitted, while this lookup proves the source row is
        # still the same tenant-bound, acknowledged queue item.
        scheduled_post_id = None
        scheduled_post_source = plan.get("source_record")
        source_row = None
        source_db = None
        if scheduled_post_source is not None:
            required_post_source_fields = {"type", "id", "caption", "scheduled_for"}
            if (
                trigger_source != "scheduled"
                or not isinstance(scheduled_post_source, Mapping)
                or set(scheduled_post_source) != required_post_source_fields
                or scheduled_post_source.get("type") != "scheduled_post"
                or not str(scheduled_post_source.get("id") or "").strip()
                or not isinstance(scheduled_post_source.get("caption"), str)
                or not scheduled_post_source.get("caption").strip()
                or not isinstance(scheduled_post_source.get("scheduled_for"), str)
            ):
                raise HTTPException(409, "Scheduled-post source identity is malformed")
            source_db = getattr(getattr(runtime.store, "_store", None), "supabase", None)
            if source_db is None:
                raise HTTPException(503, "Scheduled-post source storage is unavailable")
            try:
                source_response = await asyncio.to_thread(
                    lambda: source_db.table("scheduled_posts")
                    .select(
                        "id,workspace_id,brand_id,caption,scheduled_for,status,outbox_id,"
                        "director_request_id,director_automation_job_id"
                    )
                    .eq("id", str(scheduled_post_source["id"]))
                    .eq("workspace_id", workspace_id)
                    .eq("brand_id", str(plan.get("brand_id") or ""))
                    .eq("director_request_id", str(plan.get("request_id") or ""))
                    .eq("director_automation_job_id", str(automation_job_id or ""))
                    .limit(2)
                    .execute()
                )
            except Exception as exc:
                raise HTTPException(503, "Scheduled-post source identity lookup failed") from exc
            source_rows = getattr(source_response, "data", None) or []
            if isinstance(source_rows, Mapping):
                source_rows = [source_rows]
            if len(source_rows) != 1:
                raise HTTPException(409, "Scheduled-post source row is not durably bound to this Director mission")
            source_row = source_rows[0]
            try:
                source_time = datetime.fromisoformat(
                    str(scheduled_post_source["scheduled_for"]).replace("Z", "+00:00")
                )
                stored_time = datetime.fromisoformat(
                    str(source_row.get("scheduled_for") or "").replace("Z", "+00:00")
                )
                if source_time.tzinfo is None or stored_time.tzinfo is None:
                    raise ValueError("timezone_required")
                source_time_utc = source_time.astimezone(timezone.utc)
                stored_time_utc = stored_time.astimezone(timezone.utc)
            except Exception as exc:
                raise HTTPException(409, "Scheduled-post source timestamp is invalid") from exc
            source_status = str(source_row.get("status") or "")
            source_outbox_id = source_row.get("outbox_id")
            if (
                source_row.get("id") != scheduled_post_source.get("id")
                or source_row.get("workspace_id") != workspace_id
                or str(source_row.get("brand_id")) != str(plan.get("brand_id"))
                or source_row.get("caption") != scheduled_post_source.get("caption")
                or stored_time_utc != source_time_utc
                or source_row.get("director_request_id") != plan.get("request_id")
                or source_row.get("director_automation_job_id") != automation_job_id
                or source_status not in {"director_pending", "outbox_pending", "published", "uncertain", "failed"}
                or source_outbox_id not in (None, "", expected_outbox_id)
            ):
                raise HTTPException(409, "Scheduled-post source row no longer matches its admitted identity")
            scheduled_post_id = str(source_row["id"])

        async def ensure_scheduled_post_outbox_link(outbox_id_value: str) -> bool:
            if scheduled_post_id is None:
                return True
            if source_row is None or source_db is None:
                raise HTTPException(503, "Scheduled-post source identity is unavailable for outbox linkage")
            if source_row.get("outbox_id") == outbox_id_value:
                return True
            if str(source_row.get("status") or "") != "director_pending":
                # A terminal row is acceptable only when the finalizer already
                # wrote the exact deterministic outbox ID.
                raise HTTPException(409, "Scheduled-post source row has no matching durable outbox link")
            try:
                def _update_source_outbox_link():
                    query = source_db.table("scheduled_posts").update(
                        {"outbox_id": outbox_id_value}
                    ).eq("id", scheduled_post_id).eq(
                        "workspace_id", workspace_id
                    ).eq("brand_id", str(plan.get("brand_id") or "")).eq(
                        "status", "director_pending"
                    ).eq("director_request_id", str(plan.get("request_id") or "")).eq(
                        "director_automation_job_id", str(automation_job_id or "")
                    )
                    if source_row.get("outbox_id") is None:
                        query = query.is_("outbox_id", "null")
                    else:
                        query = query.eq("outbox_id", source_row.get("outbox_id"))
                    return query.select("id,outbox_id,status").execute()

                link_response = await asyncio.to_thread(_update_source_outbox_link)
            except Exception as exc:
                raise HTTPException(503, "Scheduled-post outbox linkage could not be persisted") from exc
            linked_rows = getattr(link_response, "data", None) or []
            if isinstance(linked_rows, Mapping):
                linked_rows = [linked_rows]
            if len(linked_rows) == 1 and linked_rows[0].get("outbox_id") == outbox_id_value:
                source_row["outbox_id"] = outbox_id_value
                return True
            # The worker may have finalized the source row while this request
            # was linking it. Accept only an exact re-read showing that same link.
            try:
                verify_response = await asyncio.to_thread(
                    lambda: source_db.table("scheduled_posts").select(
                        "id,outbox_id,status"
                    ).eq("id", scheduled_post_id).eq(
                        "workspace_id", workspace_id
                    ).eq("brand_id", str(plan.get("brand_id") or "")).eq(
                        "director_request_id", str(plan.get("request_id") or "")
                    ).eq("director_automation_job_id", str(automation_job_id or "")).limit(2).execute()
                )
            except Exception as exc:
                raise HTTPException(503, "Scheduled-post outbox linkage could not be verified") from exc
            verify_rows = getattr(verify_response, "data", None) or []
            if isinstance(verify_rows, Mapping):
                verify_rows = [verify_rows]
            if (
                len(verify_rows) == 1
                and verify_rows[0].get("outbox_id") == outbox_id_value
                and verify_rows[0].get("status") in {"director_pending", "outbox_pending", "published", "uncertain", "failed"}
            ):
                source_row["outbox_id"] = outbox_id_value
                source_row["status"] = verify_rows[0].get("status")
                return True
            raise HTTPException(503, "Scheduled-post outbox linkage was not confirmed")

        outbox_id = expected_outbox_id
        from core.publish_outbox import publish_outbox
        existing_outbox = await asyncio.to_thread(publish_outbox.get, outbox_id, workspace_id)
        if existing_outbox is not None:
            await ensure_scheduled_post_outbox_link(str(existing_outbox.id))
            return {"status": existing_outbox.status, "outbox_id": existing_outbox.id,
                "decision_id": existing_outbox.decision_id, "workspace_id": workspace_id,
                "mission_id": mission_id, "idempotent_replay": True,
                "human_approval_required": False, "publication_started": existing_outbox.status in {"pending", "processing", "uncertain", "published"}}

        task_rows = {}
        draft_tasks = []
        for canonical_task_id in task_ids:
            row = await runtime.store.get_workspace_task(
                task_id=str(canonical_task_id), workspace_id=workspace_id, mission_id=mission_id,
            )
            if not isinstance(row, Mapping) or not isinstance(row.get("payload"), Mapping):
                raise HTTPException(409, "A canonical mission task is missing")
            task_rows[str(canonical_task_id)] = row
            payload = row["payload"]
            if (payload.get("engine_id") == "content_intelligence"
                or str(payload.get("capability") or "").startswith("research.")):
                raise HTTPException(409, "Internet research tasks are not permitted in the autonomous publishing path")
            if payload.get("engine_id") == "content_drafting" and payload.get("capability") == "content.draft_text":
                draft_tasks.append((str(canonical_task_id), row, payload))
        if len(draft_tasks) != 1:
            raise HTTPException(409, "Exactly one canonical content-drafting task is required")
        canonical_task_id, draft_row, draft_payload = draft_tasks[0]
        if (draft_row.get("status") not in {"planned", "approval_required"}
            or draft_payload.get("workspace_id") != workspace_id or draft_payload.get("mission_id") != mission_id
            or draft_payload.get("brand_id") != plan.get("brand_id")
            or draft_payload.get("scope_type") != "workspace" or draft_payload.get("authority") != "none"
            or draft_payload.get("advisory_only") is not True
            or draft_payload.get("execution_authority_granted") is not False
            or draft_payload.get("external_actions_authorized") is not False):
            raise HTTPException(409, "Canonical draft task is not an unapproved advisory contribution")
        agents = state.get("agents") if isinstance(state.get("agents"), Mapping) else {}
        draft_agents = [agent for agent in agents.values() if isinstance(agent, Mapping)
            and agent.get("task_id") == canonical_task_id and agent.get("engine_id") == "content_drafting"
            and agent.get("capability") == "content.draft_text" and agent.get("status") == "completed"
            and isinstance(agent.get("contribution"), Mapping)
            and agent["contribution"].get("status") == "completed"
            and agent["contribution"].get("authority") == "none"
            and agent["contribution"].get("side_effect_class") == "advisory_only"]
        if len(draft_agents) != 1:
            raise HTTPException(409, "A single completed advisory draft contribution is required")
        contribution = draft_agents[0]["contribution"]
        caption = contribution.get("summary")
        if not isinstance(caption, str) or not caption.strip() or len(caption.strip()) > 3000 or caption.strip().endswith("?"):
            raise HTTPException(409, "Draft caption failed the content contract")

        dependency_ids = draft_payload.get("depends_on")
        if not isinstance(dependency_ids, list) or not dependency_ids:
            raise HTTPException(409, "A completed Knowledge Base dependency is required")
        knowledge_sources = []
        for dependency_id in dependency_ids:
            dependency_row = task_rows.get(str(dependency_id))
            dependency_payload = dependency_row.get("payload") if isinstance(dependency_row, Mapping) else None
            if (not isinstance(dependency_payload, Mapping)
                or dependency_payload.get("engine_id") != "knowledge_base"
                or dependency_payload.get("capability") != "knowledge.retrieve_brand_material"
                or dependency_payload.get("workspace_id") != workspace_id
                or dependency_payload.get("mission_id") != mission_id
                or dependency_payload.get("brand_id") != plan.get("brand_id")):
                raise HTTPException(409, "Content draft must depend only on the brand-scoped Knowledge Base")
            kb_agents = [agent for agent in agents.values() if isinstance(agent, Mapping)
                and agent.get("task_id") == str(dependency_id) and agent.get("engine_id") == "knowledge_base"
                and agent.get("capability") == "knowledge.retrieve_brand_material"
                and agent.get("status") == "completed" and isinstance(agent.get("contribution"), Mapping)
                and agent["contribution"].get("status") == "completed"
                and agent["contribution"].get("authority") == "none"
                and agent["contribution"].get("side_effect_class") == "advisory_only"]
            if len(kb_agents) != 1:
                continue
            kb_contribution = kb_agents[0]["contribution"]
            kb_summary = str(kb_contribution.get("summary") or "")
            topic_match = re.search(r"(?m)^KB_TOPIC:\s*(.{1,300})$", kb_summary)
            evidence = kb_contribution.get("evidence")
            trusted_evidence = [{"ref": str(item.get("ref"))[:256], "title": str(item.get("title") or "")[:300]}
                for item in evidence if isinstance(item, Mapping) and str(item.get("ref") or "").startswith("kdo-kb:")] if isinstance(evidence, list) else []
            if topic_match and "KB_SOURCE_MATERIAL:" in kb_summary and trusted_evidence:
                knowledge_sources.append({"task_id": str(dependency_id), "topic": topic_match.group(1).strip(), "evidence": trusted_evidence[:20]})
        if len(knowledge_sources) != 1:
            raise HTTPException(409, "Exactly one completed brand-scoped Knowledge Base source is required")
        brand_id = str(plan.get("brand_id") or "").strip()
        platform = str(plan.get("platform") or (manual_receipt.get("platform") if isinstance(manual_receipt, Mapping) else "")).strip().lower()
        if not brand_id or not platform:
            raise HTTPException(409, "Mission plan has no valid brand/platform binding")

        supabase = getattr(getattr(runtime.store, "_store", None), "supabase", None)
        if supabase is None:
            raise HTTPException(503, "Brand policy storage is unavailable")
        try:
            from repositories.brand_repository import BrandRepository
            brand = await asyncio.to_thread(BrandRepository(supabase).find_by_id, brand_id)
        except Exception as exc:
            raise HTTPException(503, "Brand policy could not be loaded") from exc
        if (brand is None or str(getattr(brand, "workspace_id", "")) != workspace_id
            or str(getattr(getattr(brand, "status", None), "value", getattr(brand, "status", ""))).lower() != "active"
            or not isinstance(getattr(brand, "metadata", None), Mapping)
            or brand.metadata.get("publication_enabled") is not True):
            raise HTTPException(409, "Brand is inactive or publication is disabled")
        schedule = getattr(brand, "posting_schedule", None)
        if not isinstance(schedule, Mapping) or schedule.get("enabled", True) is False:
            raise HTTPException(409, "Brand posting schedule is disabled or invalid")
        timezone_name = str(schedule.get("timezone") or getattr(brand, "timezone", "") or "").strip()
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo(timezone_name)
        except Exception as exc:
            raise HTTPException(409, "Brand posting timezone is invalid") from exc
        now_local = datetime.now(zone)
        if trigger_source == "scheduled":
            slot = plan.get("scheduled_slot")
            if not isinstance(slot, Mapping) or set(slot) != {"date", "hour", "timezone"} or slot.get("timezone") != timezone_name:
                raise HTTPException(409, "Scheduled slot does not match the brand timezone")
            try:
                from datetime import date, time as time_type
                slot_day = date.fromisoformat(str(slot.get("date")))
                slot_hour = slot.get("hour")
                if isinstance(slot_hour, bool) or not isinstance(slot_hour, int) or not 0 <= slot_hour <= 23:
                    raise ValueError("slot hour invalid")
                slot_at = datetime.combine(slot_day, time_type(hour=slot_hour), tzinfo=zone)
            except Exception as exc:
                raise HTTPException(409, "Scheduled slot is malformed") from exc
            content_hours = schedule.get("content_hours") or getattr(brand, "content_hours", []) or []
            if (slot_day != now_local.date() or slot_at > now_local or slot_hour not in content_hours):
                raise HTTPException(409, "Scheduled mission is not due in the brand posting window")

        max_posts = schedule.get("max_posts_per_day") or getattr(brand, "max_posts_per_day", None)
        min_interval = schedule.get("min_interval_minutes")
        if min_interval is None:
            interval_hours = schedule.get("post_interval_hours") if schedule.get("post_interval_hours") is not None else getattr(brand, "post_interval_hours", None)
            min_interval = int(interval_hours * 60) if isinstance(interval_hours, (int, float)) and not isinstance(interval_hours, bool) and interval_hours >= 0 else 0
        if (isinstance(max_posts, bool) or not isinstance(max_posts, int) or max_posts < 1
            or isinstance(min_interval, bool) or not isinstance(min_interval, int) or min_interval < 0):
            raise HTTPException(503, "Brand publishing limits are not configured safely")
        outbox_db = getattr(publish_outbox, "_db", None)
        if outbox_db is None:
            raise HTTPException(503, "Durable publish outbox is unavailable")
        if redis_client is None:
            raise HTTPException(503, "Brand publish handoff lock is unavailable")
        lock_key = "kdo:director:publish-handoff:" + hashlib.sha256(f"{workspace_id}|{brand_id}".encode("utf-8")).hexdigest()
        try:
            lock_result = redis_client.set(lock_key, mission_id, nx=True, ex=60)
            if asyncio.iscoroutine(lock_result): lock_result = await lock_result
        except Exception as exc:
            raise HTTPException(503, "Brand publish handoff lock could not be acquired") from exc
        if not lock_result:
            raise HTTPException(409, "Another publish handoff for this brand is already being admitted")
        local_midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        day_start_utc = local_midnight.astimezone(timezone.utc).isoformat()
        active_outbox_statuses = ["pending", "processing", "uncertain", "published"]
        try:
            usage = await asyncio.to_thread(lambda: outbox_db.table("publish_outbox").select("id,created_at,status", count="exact")
                .eq("workspace_id", workspace_id).eq("brand_id", brand_id)
                .in_("status", active_outbox_statuses).gte("created_at", day_start_utc)
                .order("created_at", desc=True).limit(max_posts + 1).execute())
        except Exception as exc:
            raise HTTPException(503, "Brand publishing limit evidence is unavailable") from exc
        usage_rows = getattr(usage, "data", None) or []
        used_today = getattr(usage, "count", None)
        if used_today is None: used_today = len(usage_rows)
        if int(used_today) >= max_posts:
            raise HTTPException(409, "Brand daily publishing limit has been reached")
        if min_interval:
            from datetime import timedelta
            cutoff = (datetime.now(timezone.utc) - timedelta(minutes=min_interval)).isoformat()
            try:
                recent_usage = await asyncio.to_thread(lambda: outbox_db.table("publish_outbox").select("id,created_at,status")
                    .eq("workspace_id", workspace_id).eq("brand_id", brand_id)
                    .in_("status", active_outbox_statuses).gte("created_at", cutoff)
                    .order("created_at", desc=True).limit(1).execute())
            except Exception as exc:
                raise HTTPException(503, "Recent brand publish evidence is unavailable") from exc
            if getattr(recent_usage, "data", None):
                raise HTTPException(409, "Brand minimum publishing interval has not elapsed")



        topic = knowledge_sources[0]["topic"]
        handoff_evidence = {
            "mission_id": mission_id, "workspace_plan_id": workspace_plan_id,
            "trigger_source": trigger_source, "director_agent_id": director_agent_id,
            "draft_task_id": canonical_task_id, "knowledge_task_id": knowledge_sources[0]["task_id"],
            **({"source_request_id": str(plan.get("request_id") or "")} if scheduled_post_source is not None else {}),
            "knowledge_evidence": knowledge_sources[0]["evidence"],
            "plan_fingerprint": recorded_fingerprint,
        }
        action_parameters = {
            "workspace_id": workspace_id, "mission_id": mission_id, "brand_id": brand_id,
            "platform": platform, "topic": topic,
            "caption_sha256": hashlib.sha256(caption.strip().encode("utf-8")).hexdigest(),
            "knowledge_refs": [item["ref"] for item in knowledge_sources[0]["evidence"]],
            "trigger_source": trigger_source, "idempotency_key": idempotency_key,
            "correlation_id": str(plan.get("correlation_id") or mission_id),
            "scheduled_post_id": scheduled_post_id,
        }
        handoff_evidence["caption_sha256"] = action_parameters["caption_sha256"]
        if scheduled_post_source is not None:
            handoff_evidence["source_record"] = dict(scheduled_post_source)
            action_parameters["scheduled_post_source_sha256"] = hashlib.sha256(
                json.dumps(
                    dict(scheduled_post_source), sort_keys=True,
                    separators=(",", ":"), ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()
        handoff_evidence["action_parameters"] = action_parameters
        # The outbox worker re-authorizes through the Action Kernel, which
        # recomputes the digest from its own canonical publish payload. Bind the
        # decision to that identical payload (without worker-rendered media) so
        # the approved action can actually reach the existing publishing engine.
        decision_parameters = _director_handoff_authorization_parameters(
            brand_id=brand_id, platform=platform, topic=topic, caption=caption.strip(),
            automation_job_id=automation_job_id,
            scheduled_post_id=scheduled_post_id,
        )
        handoff_evidence["decision_parameters"] = decision_parameters
        try:
            from core.publish_authorization import issue_internal_publish_decision
            decision = issue_internal_publish_decision(
                workspace_id=workspace_id, source=trigger_source, risk_level="low",
                correlation_id=str(plan.get("correlation_id") or mission_id),
                brand_id=brand_id, platform=platform, action_parameters=decision_parameters,
            )
            from domain.publishing.canonical_pipeline import run_canonical_publish
            result = await run_canonical_publish(
                container=None, workspace_id=workspace_id, brand_id=brand_id, platform=platform,
                topic=topic, caption=caption.strip(), source=trigger_source, risk_level="low",
                decision_id=str(getattr(decision, "decision_id", "")), durable=True,
                idempotency_key=idempotency_key, correlation_id=str(plan.get("correlation_id") or mission_id),
                automation_job_id=automation_job_id, scheduled_post_id=scheduled_post_id,
                brand=brand, director_handoff=handoff_evidence,
                defer_image_generation=True,
            )
        except Exception as exc:
            log.warning("Director autonomous publish handoff failed closed: %s", type(exc).__name__)
            raise HTTPException(503, "Canonical publish handoff could not be queued") from exc
        if not isinstance(result, Mapping) or result.get("ok") is not True or result.get("queued") is not True:
            raise HTTPException(503, "Canonical publish outbox did not confirm a durable queue receipt")
        confirmed_outbox_id = str(result.get("outbox_id") or "")
        if confirmed_outbox_id != expected_outbox_id:
            raise HTTPException(409, "Canonical publish outbox ID does not match the mission idempotency identity")
        await ensure_scheduled_post_outbox_link(confirmed_outbox_id)
        # Link the durable outbox admission to the mission journal so a later
        # publication is attributable. The outbox is still the authority; this
        # record grants nothing and never marks a task executed or verified.
        publication_receipt_recorded = False
        try:
            # Use the outbox row's creation time so a retried handoff rebuilds
            # the exact same receipt instead of a fresh, non-idempotent one.
            observed_at = None
            try:
                outbox_item = publish_outbox.get(
                    str(result.get("outbox_id") or ""), workspace_id
                )
                if outbox_item is not None and getattr(outbox_item, "created_at", None):
                    observed_at = outbox_item.created_at.isoformat()
            except Exception:
                observed_at = None
            publication_receipt = build_publication_receipt(
                outbox_id=result.get("outbox_id"),
                mission_id=mission_id,
                workspace_id=workspace_id,
                workspace_plan_id=workspace_plan_id,
                plan_fingerprint=recorded_fingerprint,
                trigger_source=trigger_source,
                platform=platform,
                draft_task_id=canonical_task_id,
                knowledge_task_id=knowledge_sources[0]["task_id"],
                status="queued",
                observed_at=observed_at,
                automation_job_id=automation_job_id,
                correlation_id=str(plan.get("correlation_id") or mission_id),
            )
            await runtime.record_publication_receipt(
                mission_id=mission_id,
                workspace_id=workspace_id,
                receipt=publication_receipt,
                correlation_id=str(plan.get("correlation_id") or mission_id),
            )
            publication_receipt_recorded = True
        except Exception as exc:
            # The publish is already durably queued. A receipt-journal failure
            # must not turn a real queue admission into a client-visible error
            # that could trigger a duplicate handoff; it is reported instead.
            log.error(
                "Director publication receipt could not be recorded "
                "mission_id=%s outbox_id=%s error_type=%s",
                mission_id,
                str(result.get("outbox_id") or "")[:80],
                type(exc).__name__,
            )
        return {
            "status": "queued_for_publication", "workspace_id": workspace_id,
            "mission_id": mission_id, "brand_id": brand_id, "platform": platform,
            "trigger_source": trigger_source, "decision_id": result.get("decision_id"),
            "outbox_id": result.get("outbox_id"), "idempotency_key": idempotency_key,
            "publication_receipt_recorded": publication_receipt_recorded,
            "canonical_task_state_changed": False,
            "human_approval_required": False, "mission_execution_authority_changed": False,
            "provider_publication_confirmed": False,
        }

    @app.post("/missions/{mission_id}/orchestration/publication/reconcile")
    async def reconcile_mission_publication_receipts(
        mission_id: str,
        request: Request,
        body: Optional[MissionPublicationReconciliationBody] = None,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Append terminal publication receipts observed from the durable outbox.

        The durable outbox is authoritative for the publication outcome. This
        route only records a terminal outbox status already linked to the
        mission; it never publishes, executes a task, grants authority, or
        marks verification. A missing or conflicting outbox row fails closed.
        """
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionRuntimeConflict, MissionRuntimeNotFound
        from .orchestration.state_machine import MissionTransitionRejected

        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
        except MissionRuntimeNotFound as exc:
            raise HTTPException(404, "Mission not found") from exc
        except Exception as exc:
            log.warning(
                "Director publication reconciliation mission read failed: %s",
                type(exc).__name__,
            )
            raise HTTPException(503, "Mission review data is temporarily unavailable") from exc

        state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, Mapping) else {}
        try:
            outbox_records = _load_publication_outbox_records(
                state.get("publication_receipts"), workspace_id=workspace_id
            )
        except PublicationOutboxLookupUnavailable as exc:
            log.warning(
                "Director publication outbox lookup unavailable mission_id=%s",
                mission_id,
            )
            raise HTTPException(
                503, "Publication outbox is temporarily unavailable"
            ) from exc
        correlation_id = (
            (body.correlation_id if body and body.correlation_id else None) or mission_id
        )
        requested_outbox_id = (body.outbox_id if body and body.outbox_id else None)
        try:
            result = await runtime.reconcile_publication_receipts(
                mission_id=mission_id,
                workspace_id=workspace_id,
                outbox_records=outbox_records,
                correlation_id=correlation_id,
                outbox_id=requested_outbox_id,
            )
        except (MissionRuntimeConflict, MissionRuntimeNotFound, MissionTransitionRejected, ValueError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning(
                "Director publication reconciliation failed: %s", type(exc).__name__
            )
            raise HTTPException(503, "Publication reconciliation could not be confirmed") from exc

        if result.get("has_blocked") or result.get("concurrency_conflict"):
            log.warning(
                "Director publication reconciliation blocked mission_id=%s "
                "outcomes=%s",
                mission_id,
                [item.get("outcome") for item in (result.get("blocked") or [])][:10],
            )

        projection_state = dict(state)
        projection_state["publication_receipts"] = result.get("publication_receipts") or []
        projection = _publication_projection(
            projection_state,
            workspace_id=workspace_id,
            task_statuses=state.get("task_status"),
        )
        return {
            "accepted": not result.get("has_blocked") and not result.get("concurrency_conflict"),
            "mission_id": mission_id,
            "workspace_id": workspace_id,
            "appended_count": len(result.get("appended_outbox_ids") or []),
            "appended_outbox_ids": result.get("appended_outbox_ids") or [],
            "outcomes": result.get("outcomes") or [],
            "blocked": result.get("blocked") or [],
            "concurrency_conflict": bool(result.get("concurrency_conflict")),
            "mission_version": result.get("mission_version"),
            "mission_status": result.get("status"),
            "mission_phase": result.get("phase"),
            "publication": projection,
            "canonical_task_state_changed": False,
            "mission_execution_authority_changed": False,
            "provider_publication_confirmed": projection.get("classification") == "published",
            "authority": "none",
            "advisory_only": True,
            "execution_authority_granted": False,
            "publish_authority_changed": False,
            "verification_status": "not_verified",
        }

    @app.get("/platform/incidents")
    async def list_platform_incident_missions(
        request: Request,
        limit: int = 25,
        offset: int = 0,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """List durable platform incident investigations for trusted platform operators."""
        await _require_auth(request, credentials)
        _require_platform_scope(request)
        if limit < 1 or limit > 100:
            raise HTTPException(422, "limit must be between 1 and 100")
        if offset < 0 or offset > 100_000:
            raise HTTPException(422, "offset must be between 0 and 100000")
        runtime = _get_mission_runtime()
        try:
            return await runtime.store.list_platform_incident_missions(
                limit=limit, offset=offset
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except Exception as exc:
            log.warning("Director platform incident index read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Platform incident index is temporarily unavailable") from exc

    @app.get("/platform/incidents/{mission_id}/control")
    async def get_platform_incident_control(
        mission_id: str,
        request: Request,
        limit: int = 100,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return a read-only projection for one admitted platform incident investigation."""
        await _require_auth(request, credentials)
        _require_platform_scope(request)
        if limit < 1 or limit > 200:
            raise HTTPException(422, "limit must be between 1 and 200")
        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=None
            )
            state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, dict) else {}
            if state.get("mission_type") != "platform_incident_investigation":
                raise HTTPException(404, "Platform incident investigation not found")
            incident = state.get("incident") if isinstance(state.get("incident"), dict) else {}
            events = await runtime.store.list_events(
                mission_id=mission_id,
                scope_type="platform",
                workspace_id=None,
                limit=limit,
            )
            agents = state.get("agents") if isinstance(state.get("agents"), dict) else {}
            contributions = []
            for agent_id, raw_agent in agents.items():
                agent = raw_agent if isinstance(raw_agent, dict) else {}
                contribution = agent.get("contribution")
                if not isinstance(contribution, dict):
                    contribution = {}
                contributions.append({
                    "agent_id": str(agent_id)[:128],
                    "role": str(agent.get("role") or agent.get("engine_id") or "specialist")[:120],
                    "engine_id": str(agent.get("engine_id") or "")[:100] or None,
                    "status": str(contribution.get("status") or agent.get("status") or "unknown")[:40],
                    "summary": str(contribution.get("summary") or "")[:2000],
                    "findings": contribution.get("findings", [])[:20] if isinstance(contribution.get("findings"), list) else [],
                    "recommendations": contribution.get("recommendations", [])[:20] if isinstance(contribution.get("recommendations"), list) else [],
                    "limitations": contribution.get("limitations", [])[:20] if isinstance(contribution.get("limitations"), list) else [],
                    "confidence": contribution.get("confidence"),
                    "evidence": contribution.get("evidence", [])[:20] if isinstance(contribution.get("evidence"), list) else [],
                    "recorded_at": contribution.get("recorded_at"),
                })
            decision_event = next((
                event for event in reversed(events)
                if event.get("event_type") == "mission.partial"
                and event.get("actor_type") == "director"
                and isinstance(event.get("payload"), dict)
                and isinstance(event["payload"].get("reason"), str)
            ), None)
            return {
                "mission_id": mission_id,
                "scope_type": "platform",
                "mission_type": "platform_incident_investigation",
                "incident": incident,
                "mission_status": snapshot.status,
                "mission_phase": snapshot.phase,
                "mission_version": snapshot.version,
                "task_ids": state.get("task_ids", [])[:50] if isinstance(state.get("task_ids"), list) else [],
                "specialists": contributions[:20],
                "evidence_refs": state.get("evidence_refs", [])[:50] if isinstance(state.get("evidence_refs"), list) else [],
                "final_advisory_decision": (
                    decision_event.get("payload", {}).get("reason")
                    if decision_event else None
                ),
                "decision_event": ({
                    "event_id": decision_event.get("event_id"),
                    "sequence_number": decision_event.get("sequence_number"),
                    "created_at": decision_event.get("created_at"),
                } if decision_event else None),
                "events": events,
                "investigation": {
                    "execution_authority": "none",
                    "automatic_remediation_allowed": False,
                },
                "read_only": True,
                "execution_authority_granted": False,
                "automatic_retry_permitted": False,
            }
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Director platform incident detail read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Platform incident detail is temporarily unavailable") from exc

    @app.get("/missions")
    async def list_workspace_missions(
        request: Request,
        limit: int = 25,
        offset: int = 0,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """List durable missions for the authenticated workspace only."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if limit < 1 or limit > 100:
            raise HTTPException(422, "limit must be between 1 and 100")
        if offset < 0 or offset > 100_000:
            raise HTTPException(422, "offset must be between 0 and 100000")
        runtime = _get_mission_runtime()
        try:
            result = await runtime.store.list_workspace_missions(
                workspace_id=workspace_id,
                limit=limit,
                offset=offset,
            )
            return {
                "workspace_id": workspace_id,
                **result,
            }
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except Exception as exc:
            log.warning("Director workspace mission index read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission index is temporarily unavailable") from exc

    @app.get("/dispatch/slo")
    async def get_dispatch_slo(
        request: Request,
        mission_limit: int = 100,
        wave_limit: int = 100,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Bounded, read-only dispatch SLO projection; never dispatches or retries."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if not _dispatch_slo_enabled():
            raise HTTPException(404, "Director dispatch SLO projection is disabled")
        if mission_limit < 1 or mission_limit > 100:
            raise HTTPException(422, "mission_limit must be between 1 and 100")
        if wave_limit < 1 or wave_limit > 200:
            raise HTTPException(422, "wave_limit must be between 1 and 200")
        runtime = _get_mission_runtime()
        from .orchestration.dispatch_slo import build_dispatch_slo_report
        try:
            mission_result = await runtime.store.list_workspace_missions(
                workspace_id=workspace_id, limit=mission_limit, offset=0
            )
            wave_result = await runtime.store.list_workspace_worker_waves(
                workspace_id=workspace_id, limit=wave_limit
            )
            report = build_dispatch_slo_report(
                missions=mission_result.get("missions", []),
                waves=wave_result.get("waves", []),
                missions_truncated=bool(mission_result.get("has_more")),
                waves_truncated=bool(wave_result.get("has_more")),
            )
            return {
                "workspace_id": workspace_id,
                "mission_limit": mission_limit,
                "wave_limit": wave_limit,
                **report.to_dict(),
            }
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except Exception as exc:
            log.warning("Director dispatch SLO read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Dispatch SLO projection is temporarily unavailable") from exc

    @app.get("/missions/{mission_id}/plan")
    async def get_workspace_mission_plan(
        mission_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Project the exact persisted plan behind a workspace-native mission."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        runtime = _get_mission_runtime()
        try:
            mission = await runtime.store.get_mission(
                mission_id=mission_id,
                scope_type="workspace",
                workspace_id=workspace_id,
            )
            if mission is None:
                raise HTTPException(404, "Mission not found")
            workspace_plan_id = str(mission.get("workspace_plan_id") or "").strip()
            if not workspace_plan_id:
                legacy_plan_id = str(mission.get("plan_id") or "").strip()
                return {
                    "workspace_id": workspace_id,
                    "mission_id": mission_id,
                    "record_state": (
                        "legacy_strategic_plan_reference"
                        if legacy_plan_id else "plan_reference_missing"
                    ),
                    "recorded": bool(legacy_plan_id),
                    "plan_kind": "legacy_strategic_plan" if legacy_plan_id else None,
                    "plan_id": legacy_plan_id or None,
                    "workspace_plan_id": None,
                    "read_only": True,
                    "execution_authority_granted": False,
                    "external_action_authority_granted": False,
                }
            plan = await runtime.store.get_workspace_mission_plan(
                workspace_id=workspace_id, plan_id=workspace_plan_id
            )
            if not isinstance(plan, Mapping) or not isinstance(plan.get("plan_payload"), Mapping):
                raise HTTPException(409, "Persisted workspace mission plan is missing or invalid")
            payload = plan["plan_payload"]
            if (
                plan.get("plan_id") != workspace_plan_id
                or plan.get("schema_version") != "kdo.director.workspace-mission-plan.v1"
                or payload.get("workspace_id") != workspace_id
                or payload.get("mission_id") != mission_id
                or not isinstance(plan.get("plan_fingerprint"), str)
            ):
                raise HTTPException(409, "Persisted workspace plan identity is invalid")
            source_job = payload.get("source_job")
            if source_job is not None:
                required_source_fields = {
                    "source_type", "workspace_id", "brand_id", "automation_job_id",
                    "scheduler_job_id", "automation_job_idempotency_key", "idempotency_key",
                    "request_id", "correlation_id", "request_fingerprint",
                }
                if (
                    not isinstance(source_job, Mapping)
                    or set(source_job) != required_source_fields
                    or any(not isinstance(source_job.get(key), str) or not source_job[key].strip()
                           for key in required_source_fields)
                    or source_job.get("source_type") != "scheduled_automation_job"
                    or source_job.get("workspace_id") != workspace_id
                    or source_job.get("brand_id") != payload.get("brand_id")
                    or source_job.get("request_id") != payload.get("request_id")
                    or source_job.get("correlation_id") != payload.get("correlation_id")
                    or source_job.get("idempotency_key") != (
                        "scheduled-content:" + source_job.get("automation_job_idempotency_key", "")
                    )
                    or not re.fullmatch(r"[0-9a-f]{64}", source_job.get("request_fingerprint", ""))
                ):
                    raise HTTPException(409, "Persisted source job correlation is invalid")
            task_ids = payload.get("canonical_task_ids")
            mission_task_ids = mission.get("task_ids") or []
            if (
                not isinstance(task_ids, list)
                or not isinstance(mission_task_ids, list)
                or task_ids != mission_task_ids
            ):
                raise HTTPException(409, "Persisted workspace plan task list is invalid")
            task_execution = None
            if isinstance(source_job, Mapping):
                if len(task_ids) > 50:
                    raise HTTPException(409, "Scheduled mission task list exceeds projection bound")
                projected_tasks = []
                for task_id in task_ids:
                    task = await runtime.store.get_workspace_task(
                        task_id=str(task_id),
                        workspace_id=workspace_id,
                        mission_id=mission_id,
                    )
                    if not isinstance(task, Mapping):
                        projected_tasks.append({"task_id": str(task_id), "status": "unknown"})
                        continue
                    status = task.get("status")
                    projected_tasks.append({
                        "task_id": str(task_id),
                        "status": status if isinstance(status, str) and status else "unknown",
                    })
                statuses = [item["status"] for item in projected_tasks]
                if any(status == "unknown" for status in statuses):
                    task_execution_state = "unknown"
                elif any(status in {"failed", "blocked"} for status in statuses):
                    task_execution_state = "needs_attention"
                elif any(status == "executing" for status in statuses):
                    task_execution_state = "in_progress"
                elif statuses and all(status == "completed" for status in statuses):
                    task_execution_state = "tasks_completed"
                elif statuses and all(status in {"approved", "pending", "planned", "queued"} for status in statuses):
                    task_execution_state = "not_started"
                else:
                    task_execution_state = "mixed_or_unrecognised"
                task_execution = {
                    "state": task_execution_state,
                    "tasks": projected_tasks,
                    "read_only": True,
                    "note": "Task state is not proof of a verified business outcome or external publication.",
                }
            source_job_state = None
            source_job_reconciliation = "not_applicable"
            if isinstance(source_job, Mapping):
                source_record = await runtime.store.get_source_automation_job(
                    **_scheduled_source_job_lookup_identity(source_job, workspace_id)
                )
                if not isinstance(source_record, Mapping):
                    source_job_state = {"status": "unknown", "record_found": False}
                    source_job_reconciliation = "source_job_record_unknown"
                else:
                    job_status = source_record.get("status")
                    result = source_record.get("result")
                    result = result if isinstance(result, Mapping) else {}
                    delegation = result.get("director_delegation")
                    delegation = delegation if isinstance(delegation, Mapping) else None
                    post_id = source_record.get("platform_post_id")
                    source_job_state = {
                        "status": job_status if isinstance(job_status, str) and job_status else "unknown",
                        "job_id": source_record.get("job_id"),
                        "platform_post_id_present": isinstance(post_id, str) and bool(post_id.strip()),
                        "director_delegation": dict(delegation) if delegation else None,
                        "updated_at": source_record.get("updated_at"),
                    }
                    delegation_ok, delegation_reason = evaluate_source_job_delegation(
                        source_record, source_job
                    )
                    source_job_state["delegation_check"] = {
                        "ok": delegation_ok,
                        "reason": delegation_reason,
                    }
                    if job_status == "DELEGATED":
                        if task_execution and task_execution.get("state") == "tasks_completed":
                            source_job_reconciliation = "mission_tasks_completed_job_still_delegated"
                        else:
                            source_job_reconciliation = "delegated_waiting_for_mission"
                    elif job_status == "PUBLISHED":
                        source_job_reconciliation = (
                            "published_with_post_reference"
                            if isinstance(post_id, str) and post_id.strip()
                            else "published_without_post_reference"
                        )
                    elif job_status == "FAILED":
                        source_job_reconciliation = "source_job_failed"
                    elif job_status == "CANCELLED":
                        source_job_reconciliation = "source_job_cancelled"
                    elif isinstance(job_status, str) and job_status:
                        source_job_reconciliation = "source_job_status_" + job_status.lower()
                    else:
                        source_job_reconciliation = "source_job_status_unknown"
            mission_state = mission.get("state_snapshot")
            mission_state = mission_state if isinstance(mission_state, Mapping) else {}
            return {
                "workspace_id": workspace_id,
                "mission_id": mission_id,
                "mission_state": {
                    "status": mission.get("status"),
                    "phase": mission.get("phase"),
                    "version": mission.get("version"),
                    "updated_at": mission.get("updated_at"),
                },
                "task_execution": task_execution,
                "publication": _publication_projection(
                    mission_state,
                    workspace_id=workspace_id,
                    task_statuses=mission_state.get("task_status"),
                ),
                "source_job_state": source_job_state,
                "source_job_reconciliation": source_job_reconciliation,
                "record_state": "workspace_plan_recorded",
                "recorded": True,
                "plan_kind": "workspace_native",
                "plan_id": workspace_plan_id,
                "workspace_plan_id": workspace_plan_id,
                "schema_version": plan.get("schema_version"),
                "plan_fingerprint": plan.get("plan_fingerprint"),
                "objective": payload.get("objective") or plan.get("objective"),
                "expected_outcome": payload.get("expected_outcome"),
                "source_job": dict(source_job) if isinstance(source_job, Mapping) else None,
                "task_ids": [str(item) for item in task_ids],
                "task_count": len(task_ids),
                "execution_started": payload.get("execution_started"),
                "agents_spawned": payload.get("agents_spawned"),
                "external_actions_authorized": payload.get("external_actions_authorized"),
                "read_only": True,
                "execution_authority_granted": False,
                "external_action_authority_granted": False,
            }
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Director workspace mission plan read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Workspace mission plan is temporarily unavailable") from exc

    @app.get("/workspace/admission-policy")
    async def get_workspace_admission_policy(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Read the admission policy for the authenticated workspace."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        store = getattr(director, "store", None)
        supabase = getattr(store, "supabase", None) if store else None
        if supabase is None:
            raise HTTPException(503, "Workspace admission policy storage is unavailable")
        try:
            from .workspace_admission_policy_store import WorkspaceAdmissionPolicyStore
            record = await WorkspaceAdmissionPolicyStore(supabase).get(workspace_id)
            return {
                "workspace_id": workspace_id,
                "policy": record["policy"] if record else None,
                "revision": record["revision"] if record else 0,
                "configured": record is not None,
                "automatic_admission_enabled": bool(
                    record and record["policy"].get("enabled")
                    and record["policy"].get("auto_admit_actions")
                ),
                "execution_authority_granted": False,
                "external_action_authority_granted": False,
            }
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Workspace admission policy read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Workspace admission policy is temporarily unavailable") from exc

    @app.put("/workspace/admission-policy")
    async def save_workspace_admission_policy(
        body: WorkspaceAdmissionPolicyBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Allow only a verified human workspace owner/admin to revise policy."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        context = getattr(request.state, "request_context", None)
        if context is None:
            raise HTTPException(403, "Verified human workspace administrator identity required")
        human_jwt = (
            getattr(context, "principal_type", "") == "human"
            and getattr(context, "auth_method", "") == "supabase_jwt"
            and not getattr(context, "species_privileges", False)
        )
        platform_admin = (
            human_jwt
            and getattr(context, "platform_role", "") == "super_admin"
            and context.has_permission("platform:control_plane:access")
        )
        workspace_admin = (
            human_jwt
            and str(getattr(context, "role", "viewer")).lower() in {"admin", "owner"}
        )
        if not (platform_admin or workspace_admin):
            raise HTTPException(403, "Human workspace owner/admin authority required")
        actor_id = str(getattr(context, "principal_id", "") or "").strip()
        if not actor_id:
            raise HTTPException(403, "Verified human actor identity is required")
        store = getattr(director, "store", None)
        supabase = getattr(store, "supabase", None) if store else None
        if supabase is None:
            raise HTTPException(503, "Workspace admission policy storage is unavailable")
        try:
            from .workspace_admission_policy_store import WorkspaceAdmissionPolicyStore
            saved = await WorkspaceAdmissionPolicyStore(supabase).save(
                workspace_id=workspace_id,
                policy=body.policy,
                actor_id=actor_id,
                reason=body.reason,
                expected_revision=body.expected_revision,
            )
            return {
                **saved,
                "policy": body.policy,
                "execution_authority_granted": False,
                "external_action_authority_granted": False,
            }
        except ValueError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except RuntimeError as exc:
            message = str(exc)
            if message.startswith("policy_revision_conflict"):
                raise HTTPException(409, message) from exc
            log.warning("Workspace admission policy save failed: %s", type(exc).__name__)
            raise HTTPException(503, "Workspace admission policy could not be durably saved") from exc
        except Exception as exc:
            log.warning("Workspace admission policy save failed: %s", type(exc).__name__)
            raise HTTPException(503, "Workspace admission policy could not be durably saved") from exc

    @app.get("/scheduled-mission-proposals")
    async def list_scheduled_mission_proposals(
        request: Request,
        limit: int = 25,
        offset: int = 0,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """List review-only scheduled proposals for the authenticated workspace."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if limit < 1 or limit > 100:
            raise HTTPException(422, "limit must be between 1 and 100")
        if offset < 0 or offset > 100_000:
            raise HTTPException(422, "offset must be between 0 and 100000")
        store = getattr(director, "store", None)
        supabase = getattr(store, "supabase", None) if store else None
        if supabase is None:
            raise HTTPException(503, "Scheduled proposal storage is unavailable")
        try:
            query = (
                supabase.table("director_scheduled_mission_proposals")
                .select("proposal_id,request_id,brand_id,status,payload,created_at,updated_at")
                .eq("workspace_id", workspace_id)
                .order("created_at", desc=True)
                .range(offset, offset + limit - 1)
            )
            result = await asyncio.to_thread(lambda: query.execute())
            return {
                "workspace_id": workspace_id,
                "proposals": list(getattr(result, "data", None) or []),
                "limit": limit,
                "offset": offset,
                "admission_required": True,
                "external_action_authority_granted": False,
            }
        except Exception as exc:
            log.warning("Scheduled proposal list read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Scheduled proposals are temporarily unavailable") from exc

    @app.get("/scheduled-mission-proposals/{proposal_id}")
    async def get_scheduled_mission_proposal(
        proposal_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Read one proposal by both proposal ID and trusted workspace scope."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        proposal_id = str(proposal_id or "").strip()
        if not proposal_id or len(proposal_id) > 128:
            raise HTTPException(422, "proposal_id is invalid")
        store = getattr(director, "store", None)
        supabase = getattr(store, "supabase", None) if store else None
        if supabase is None:
            raise HTTPException(503, "Scheduled proposal storage is unavailable")
        try:
            query = (
                supabase.table("director_scheduled_mission_proposals")
                .select("proposal_id,request_id,brand_id,status,payload,created_at,updated_at")
                .eq("workspace_id", workspace_id)
                .eq("proposal_id", proposal_id)
                .limit(1)
            )
            result = await asyncio.to_thread(lambda: query.execute())
            rows = list(getattr(result, "data", None) or [])
            if not rows:
                raise HTTPException(404, "Scheduled proposal not found")
            proposal_row = dict(rows[0])
            proposal_payload = proposal_row.get("payload")
            if isinstance(proposal_payload, str):
                try:
                    proposal_payload = json.loads(proposal_payload)
                except (TypeError, ValueError):
                    proposal_payload = {}
            if not isinstance(proposal_payload, Mapping):
                proposal_payload = {}
            mission_id = str(proposal_payload.get("mission_id") or "").strip()
            mission_plan = None
            if mission_id:
                from .orchestration.store import MissionRuntimeStore
                mission_store = MissionRuntimeStore(store)
                mission = await mission_store.get_mission(
                    mission_id=mission_id,
                    scope_type="workspace",
                    workspace_id=workspace_id,
                )
                if mission is None:
                    mission_plan = {
                        "record_state": "mission_reference_missing",
                        "recorded": False,
                        "mission_id": mission_id,
                    }
                else:
                    workspace_plan_id = str(mission.get("workspace_plan_id") or "").strip()
                    if workspace_plan_id:
                        plan = await mission_store.get_workspace_mission_plan(
                            workspace_id=workspace_id, plan_id=workspace_plan_id
                        )
                        if not isinstance(plan, Mapping) or not isinstance(plan.get("plan_payload"), Mapping):
                            raise HTTPException(
                                409, "Persisted workspace mission plan is missing or invalid"
                            )
                        plan_payload = plan["plan_payload"]
                        mission_task_ids = mission.get("task_ids") or []
                        canonical_task_ids = plan_payload.get("canonical_task_ids")
                        if (
                            plan.get("plan_id") != workspace_plan_id
                            or plan.get("schema_version") != "kdo.director.workspace-mission-plan.v1"
                            or plan_payload.get("workspace_id") != workspace_id
                            or plan_payload.get("mission_id") != mission_id
                            or not isinstance(plan.get("plan_fingerprint"), str)
                            or not isinstance(canonical_task_ids, list)
                            or not isinstance(mission_task_ids, list)
                            or canonical_task_ids != mission_task_ids
                        ):
                            raise HTTPException(409, "Persisted workspace mission plan identity is invalid")
                        mission_plan = {
                            "record_state": "workspace_plan_recorded",
                            "recorded": True,
                            "plan_kind": "workspace_native",
                            "plan_id": workspace_plan_id,
                            "workspace_plan_id": workspace_plan_id,
                            "schema_version": plan.get("schema_version"),
                            "plan_fingerprint": plan.get("plan_fingerprint"),
                            "objective": plan_payload.get("objective") or plan.get("objective"),
                            "task_ids": [str(item) for item in canonical_task_ids],
                            "task_count": len(canonical_task_ids),
                            "execution_started": plan_payload.get("execution_started"),
                            "agents_spawned": plan_payload.get("agents_spawned"),
                            "external_actions_authorized": plan_payload.get("external_actions_authorized"),
                        }
                    elif mission.get("plan_id"):
                        mission_plan = {
                            "record_state": "legacy_strategic_plan_reference",
                            "recorded": True,
                            "plan_kind": "legacy_strategic_plan",
                            "plan_id": mission.get("plan_id"),
                        }
                    else:
                        mission_plan = {
                            "record_state": "plan_reference_missing",
                            "recorded": False,
                        }
                proposal_payload["mission_plan"] = mission_plan
                proposal_row["payload"] = proposal_payload
                proposal_row["mission_plan"] = mission_plan
            return {
                "workspace_id": workspace_id,
                "proposal": proposal_row,
                "mission_plan": mission_plan,
                "admission_required": True,
                "external_action_authority_granted": False,
            }
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Scheduled proposal read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Scheduled proposal is temporarily unavailable") from exc

    @app.get("/missions/{mission_id}/orchestration/timeline")
    async def get_mission_orchestration_timeline(
        mission_id: str,
        request: Request,
        limit: int = 100,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if limit < 1 or limit > 200:
            raise HTTPException(422, "limit must be between 1 and 200")
        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            events = await runtime.timeline(
                mission_id=mission_id, workspace_id=workspace_id, limit=limit
            )
            state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, dict) else {}
            return {
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "mission_version": snapshot.version,
                "mission_status": snapshot.status,
                "task_assignments": state.get("task_assignments", {}),
                "engine_progress": state.get("engine_progress", {}),
                "task_reconciliations": state.get("task_reconciliations", {}),
                "pending_questions": state.get("pending_questions", {}),
                "reconciled_questions": state.get("reconciled_questions", []),
                "agents": state.get("agents", {}),
                "task_results": state.get("task_results", {}),
                "swarm": summarize_swarm(state),
                "collaboration": summarize_collaboration(state),
                "evidence_refs": state.get("evidence_refs", []),
                "unresolved_disagreements": state.get("unresolved_disagreements", []),
                "budget": state.get("budget", {}),
                "events": events,
            }
        except Exception as exc:
            log.warning("Director mission timeline read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission timeline is temporarily unavailable") from exc

    @app.get("/missions/{mission_id}/health")
    async def get_mission_health(
        mission_id: str,
        request: Request,
        expected_version: Optional[int] = None,
        stale_after_seconds: float = 300.0,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return a read-only, version-bound mission health projection."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if expected_version is not None and expected_version < 0:
            raise HTTPException(422, "expected_version must be non-negative")
        if stale_after_seconds <= 0 or stale_after_seconds > 86400:
            raise HTTPException(422, "stale_after_seconds must be between 0 and 86400")
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionRuntimeConflict, MissionRuntimeNotFound
        try:
            assessment = await runtime.assess_mission_health(
                mission_id=mission_id,
                workspace_id=workspace_id,
                expected_version=expected_version,
                stale_after_seconds=stale_after_seconds,
            )
            return assessment.to_dict()
        except MissionRuntimeNotFound as exc:
            raise HTTPException(404, str(exc)[:200]) from exc
        except MissionRuntimeConflict as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission health read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission health is temporarily unavailable") from exc

    @app.get("/missions/{mission_id}/control")
    async def get_mission_control(
        mission_id: str,
        request: Request,
        limit: int = 100,
        stale_after_seconds: float = 300.0,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return one read-only Mission Control projection for a mission."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if limit < 1 or limit > 200:
            raise HTTPException(422, "limit must be between 1 and 200")
        if stale_after_seconds <= 0 or stale_after_seconds > 86400:
            raise HTTPException(422, "stale_after_seconds must be between 0 and 86400")
        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            events = await runtime.timeline(
                mission_id=mission_id, workspace_id=workspace_id, limit=limit
            )
            try:
                health = (
                    await runtime.assess_mission_health(
                        mission_id=mission_id,
                        workspace_id=workspace_id,
                        expected_version=snapshot.version,
                        stale_after_seconds=stale_after_seconds,
                    )
                ).to_dict()
            except Exception as exc:
                log.warning(
                    "Mission control health projection failed: %s", type(exc).__name__
                )
                health = {
                    "classification": "UNESTABLISHED",
                    "mission_id": mission_id,
                    "scope_type": "workspace",
                    "workspace_id": workspace_id,
                    "mission_version": snapshot.version,
                    "reason_codes": ["health_projection_unavailable"],
                    "evidence_event_ids": [],
                    "task_counts": {},
                    "read_only": True,
                    "automatic_retry_permitted": False,
                    "execution_authority_granted": False,
                }
            try:
                recovery = summarize_recovery(
                    snapshot,
                    health_classification=str(
                        health.get("classification") or "UNESTABLISHED"
                    ),
                )
            except Exception as exc:
                log.warning(
                    "Mission control recovery projection failed: %s",
                    type(exc).__name__,
                )
                recovery = {
                    "authority": "none",
                    "side_effect_class": "advisory_only",
                    "partial_result": {
                        "classification": "blocked",
                        "readiness_blocked": True,
                        "reason_codes": ["recovery_projection_unavailable"],
                    },
                    "synthesis": {
                        "permitted": False,
                        "confidence_limit": 0.0,
                        "completeness_ratio": 0.0,
                        "limits": ["synthesis_blocked"],
                    },
                    "tasks": [],
                    "failure_categories": {},
                    "retry_policy": {"automatic_retry_permitted": False},
                    "read_only": True,
                    "automatic_retry_permitted": False,
                    "execution_authority_granted": False,
                }
            state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, dict) else {}
            plan_id = getattr(snapshot, "plan_id", None)
            admission_projection = summarize_mission_admission(
                events, plan_id=plan_id
            )
            workspace_plan_id = admission_projection.get("workspace_plan_id")
            # The admission event is useful evidence, but the canonical mission
            # aggregate is the durable owner of its plan reference. Older
            # admitted missions may have a correct workspace_plan_id on the
            # aggregate while their event payload lacks plan_id. Resolve that
            # exact workspace+mission row before declaring the plan missing.
            if not workspace_plan_id:
                try:
                    mission_record = await runtime.store.get_mission(
                        mission_id=mission_id,
                        scope_type="workspace",
                        workspace_id=workspace_id,
                    )
                    if isinstance(mission_record, Mapping):
                        workspace_plan_id = str(
                            mission_record.get("workspace_plan_id") or ""
                        ).strip() or None
                        if not plan_id:
                            plan_id = str(mission_record.get("plan_id") or "").strip() or None
                except Exception as exc:
                    log.warning(
                        "Mission control canonical mission reference read failed: %s",
                        type(exc).__name__,
                    )
            if workspace_plan_id:
                try:
                    workspace_plan = await runtime.store.get_workspace_mission_plan(
                        workspace_id=workspace_id,
                        plan_id=workspace_plan_id,
                    )
                    objective = summarize_workspace_objective(
                        (workspace_plan or {}).get("plan_payload"),
                        plan_id=workspace_plan_id,
                        reason=(
                            "workspace_plan_projection_unavailable"
                            if workspace_plan is None
                            else None
                        ),
                    )
                except Exception as exc:
                    log.warning(
                        "Mission control workspace plan projection failed: %s",
                        type(exc).__name__,
                    )
                    objective = summarize_workspace_objective(
                        None,
                        plan_id=workspace_plan_id,
                        reason="workspace_plan_projection_unavailable",
                    )
            elif plan_id:
                try:
                    plan = await director.load_strategic_plan(plan_id)
                    objective = summarize_objective(plan, plan_id=plan_id)
                except Exception as exc:
                    log.warning(
                        "Mission control objective projection failed: %s",
                        type(exc).__name__,
                    )
                    objective = summarize_objective(
                        None,
                        plan_id=plan_id,
                        reason="plan_projection_unavailable",
                    )
            else:
                objective = summarize_objective(
                    None, reason="mission_plan_not_recorded"
                )
            try:
                graph = await director.canonical_mission_graph(
                    workspace_id=workspace_id, mission_id=mission_id, limit=500
                )
            except Exception as exc:
                log.warning(
                    "Mission control task graph projection failed: %s",
                    type(exc).__name__,
                )
                graph = None
            return {
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "plan_id": plan_id,
                "workspace_plan_id": workspace_plan_id,
                "mission_version": snapshot.version,
                "mission_status": snapshot.status,
                "mission_phase": snapshot.phase,
                "objective": objective,
                "task_graph": summarize_task_graph(snapshot, graph),
                "publication": _publication_projection(
                    state,
                    workspace_id=workspace_id,
                    task_statuses=state.get("task_status"),
                ),
                "task_assignments": state.get("task_assignments", {}),
                "engine_progress": state.get("engine_progress", {}),
                "task_reconciliations": state.get("task_reconciliations", {}),
                "agents": state.get("agents", {}),
                "task_results": state.get("task_results", {}),
                "swarm": summarize_swarm(state),
                "consultations": summarize_consultations(state),
                "collaboration": summarize_collaboration(state),
                "recommendation": summarize_recommendation(state),
                "evidence_refs": state.get("evidence_refs", []),
                "execution_lifecycle": summarize_execution_lifecycle(state, events),
                "pending_questions": state.get("pending_questions", {}),
                "reconciled_questions": state.get("reconciled_questions", []),
                "unresolved_disagreements": state.get("unresolved_disagreements", []),
                "budget": state.get("budget", {}),
                "health": health,
                "recovery": recovery,
                "recovery_history": summarize_recovery_history(events),
                "events": events,
                "admission": {
                    "recommendation_is_not_admission": True,
                    **admission_projection,
                },
                "read_only": True,
                "automatic_retry_permitted": False,
                "execution_authority_granted": False,
            }
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Director mission control read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission control is temporarily unavailable") from exc

    @app.get("/missions/{mission_id}/orchestration/partial-result")
    async def get_mission_partial_result(
        mission_id: str,
        request: Request,
        allow_partial: bool = False,
        max_failed_tasks: int = 0,
        max_blocked_tasks: int = 0,
        required_task_ids: str = "",
        stale_after_seconds: float = 300.0,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return a read-only partial-result retention and readiness projection."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if max_failed_tasks < 0 or max_blocked_tasks < 0:
            raise HTTPException(422, "task thresholds must be non-negative")
        if stale_after_seconds <= 0 or stale_after_seconds > 86400:
            raise HTTPException(422, "stale_after_seconds must be between 0 and 86400")
        required = frozenset(
            item.strip() for item in required_task_ids.split(",") if item.strip()
        )
        from .orchestration.partial_result import (
            PartialResultPolicy,
            assess_partial_result,
        )

        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            try:
                health = await runtime.assess_mission_health(
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    expected_version=snapshot.version,
                    stale_after_seconds=stale_after_seconds,
                )
                health_classification = health.classification
            except Exception as exc:
                log.warning(
                    "Partial-result health projection failed: %s", type(exc).__name__
                )
                health_classification = "UNESTABLISHED"
            assessment = assess_partial_result(
                snapshot,
                health_classification=health_classification,
                policy=PartialResultPolicy(
                    allow_partial_completion=allow_partial,
                    max_failed_tasks=max_failed_tasks,
                    max_blocked_tasks=max_blocked_tasks,
                    required_task_ids=required,
                ),
            )
            return assessment.to_dict()
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Director partial-result read failed: %s", type(exc).__name__)
            raise HTTPException(
                503, "Mission partial-result projection is temporarily unavailable"
            ) from exc

    @app.get("/missions/{mission_id}/orchestration/recovery")
    async def get_mission_recovery(
        mission_id: str,
        request: Request,
        allow_partial: bool = False,
        max_failed_tasks: int = 0,
        max_blocked_tasks: int = 0,
        required_task_ids: str = "",
        stale_after_seconds: float = 300.0,
        max_retry_attempts: int = 3,
        base_backoff_seconds: float = 5.0,
        max_backoff_seconds: float = 60.0,
        max_elapsed_seconds: float = 300.0,
        max_cost_usd: Optional[float] = None,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return a read-only recovery, failure-classification, and synthesis projection."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if max_failed_tasks < 0 or max_blocked_tasks < 0:
            raise HTTPException(422, "task thresholds must be non-negative")
        if stale_after_seconds <= 0 or stale_after_seconds > 86400:
            raise HTTPException(422, "stale_after_seconds must be between 0 and 86400")
        if not 1 <= max_retry_attempts <= 10:
            raise HTTPException(422, "max_retry_attempts must be between 1 and 10")
        if (
            base_backoff_seconds < 0
            or max_backoff_seconds < base_backoff_seconds
            or max_elapsed_seconds <= 0
        ):
            raise HTTPException(422, "retry policy bounds are invalid")
        if max_cost_usd is not None and max_cost_usd < 0:
            raise HTTPException(422, "max_cost_usd must be non-negative")
        required = frozenset(
            item.strip() for item in required_task_ids.split(",") if item.strip()
        )
        from .orchestration.failure_policy import RetryPolicy
        from .orchestration.partial_result import PartialResultPolicy
        from .orchestration.recovery_summary import summarize_recovery

        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            try:
                health = await runtime.assess_mission_health(
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    expected_version=snapshot.version,
                    stale_after_seconds=stale_after_seconds,
                )
                health_classification = health.classification
            except Exception as exc:
                log.warning(
                    "Recovery health projection failed: %s", type(exc).__name__
                )
                health_classification = "UNESTABLISHED"
            return summarize_recovery(
                snapshot,
                health_classification=health_classification,
                partial_policy=PartialResultPolicy(
                    allow_partial_completion=allow_partial,
                    max_failed_tasks=max_failed_tasks,
                    max_blocked_tasks=max_blocked_tasks,
                    required_task_ids=required,
                ),
                retry_policy=RetryPolicy(
                    max_attempts=max_retry_attempts,
                    base_backoff_seconds=base_backoff_seconds,
                    max_backoff_seconds=max_backoff_seconds,
                    max_elapsed_seconds=max_elapsed_seconds,
                    max_cost_usd=max_cost_usd,
                ),
            )
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning(
                "Director recovery projection read failed: %s", type(exc).__name__
            )
            raise HTTPException(
                503, "Mission recovery projection is temporarily unavailable"
            ) from exc

    @app.get("/missions/{mission_id}/orchestration/cost")
    async def get_mission_cost(
        mission_id: str,
        request: Request,
        model: str = "gpt-4o-mini",
        max_cost_usd: Optional[float] = None,
        output_ratio: float = 0.25,
        estimated_tokens: int = 0,
        estimated_provider_calls: int = 0,
        estimated_cost_usd: float = 0.0,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return a read-only mission token and cost projection."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if max_cost_usd is not None and max_cost_usd < 0:
            raise HTTPException(422, "max_cost_usd must be non-negative")
        if not 0.0 <= output_ratio <= 1.0:
            raise HTTPException(422, "output_ratio must be between 0 and 1")
        if estimated_tokens < 0 or estimated_provider_calls < 0:
            raise HTTPException(
                422, "estimated token and provider call counts must be non-negative"
            )
        if estimated_cost_usd < 0:
            raise HTTPException(422, "estimated_cost_usd must be non-negative")
        from .orchestration.cost import project_mission_cost

        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            projection = project_mission_cost(
                snapshot,
                model=model,
                max_cost_usd=max_cost_usd,
                output_ratio=output_ratio,
                estimated_tokens=estimated_tokens,
                estimated_provider_calls=estimated_provider_calls,
                estimated_cost_usd=estimated_cost_usd,
            )
            return projection.to_dict()
        except ValueError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission cost read failed: %s", type(exc).__name__)
            raise HTTPException(
                503, "Mission cost projection is temporarily unavailable"
            ) from exc


    @app.get("/missions/{mission_id}/orchestration/scope-audit")
    async def get_mission_scope_audit(
        mission_id: str,
        request: Request,
        limit: int = 200,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return a read-only tenant and workspace scope audit."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if limit < 1 or limit > 200:
            raise HTTPException(422, "limit must be between 1 and 200")
        from .orchestration.tenant_boundary import audit_event_scope

        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            if (
                snapshot.scope_type == "workspace"
                and snapshot.workspace_id != workspace_id
            ):
                raise HTTPException(403, "mission_workspace_scope_mismatch")
            events = await runtime.timeline(
                mission_id=mission_id, workspace_id=workspace_id, limit=limit
            )
            audit = audit_event_scope(
                mission_id=mission_id,
                scope_type=snapshot.scope_type,
                workspace_id=snapshot.workspace_id,
                events=events,
                task_ids=snapshot.task_ids,
            )
            return audit.to_dict()
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Director scope audit read failed: %s", type(exc).__name__)
            raise HTTPException(
                503, "Mission scope audit is temporarily unavailable"
            ) from exc

    @app.get("/missions/{mission_id}/orchestration/worker-waves")
    async def list_mission_worker_waves(
        mission_id: str,
        request: Request,
        limit: int = 25,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Read a workspace-scoped, sanitized worker-wave index; never dispatches or reconciles."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if not _worker_wave_observability_enabled():
            raise HTTPException(404, "Director worker-wave observability is disabled")
        if limit < 1 or limit > 100:
            raise HTTPException(422, "limit must be between 1 and 100")
        runtime = _get_mission_runtime()
        try:
            await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
            waves = await runtime.store.list_worker_waves(
                workspace_id=workspace_id, mission_id=mission_id, limit=limit
            )
            stale = await runtime.store.assess_stale_worker_waves(
                workspace_id=workspace_id, mission_id=mission_id, limit=100
            )
            assessments = {str(item.get("wave_id")): item for item in stale if isinstance(item, Mapping)}
            return {
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "limit": limit,
                "waves": [
                    _safe_wave(
                        item,
                        recovery=assessments.get(str(item.get("wave_id"))),
                    )
                    for item in waves
                ],
                "read_only": True,
                "automatic_retry_permitted": False,
                "external_action_authority_granted": False,
            }
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Director worker-wave index read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Worker-wave index is temporarily unavailable") from exc

    @app.get("/missions/{mission_id}/orchestration/worker-waves/{wave_id}")
    async def get_mission_worker_wave(
        mission_id: str,
        wave_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Read a single workspace-scoped wave and sanitized agent detail."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if not _worker_wave_observability_enabled():
            raise HTTPException(404, "Director worker-wave observability is disabled")
        runtime = _get_mission_runtime()
        try:
            await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
            wave = await runtime.store.get_worker_wave(
                workspace_id=workspace_id, mission_id=mission_id, wave_id=wave_id
            )
            if not wave:
                raise HTTPException(404, "Worker wave not found")
            stale = await runtime.store.assess_stale_worker_waves(
                workspace_id=workspace_id, mission_id=mission_id, limit=100
            )
            assessment = next(
                (item for item in stale if str(item.get("wave_id")) == str(wave_id)),
                None,
            )
            return {
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "wave": _safe_wave(wave, detail=True, recovery=assessment),
                "read_only": True,
                "automatic_retry_permitted": False,
                "external_action_authority_granted": False,
            }
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Director worker-wave detail read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Worker-wave detail is temporarily unavailable") from exc

    @app.get("/missions/{mission_id}/orchestration/colony")
    async def get_mission_colony_state(
        mission_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Read the durable mission blackboard, signals and claim state. Read-only."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        if not _colony_observability_enabled():
            raise HTTPException(404, "Director colony observability is disabled")
        runtime = _get_mission_runtime()
        try:
            await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
            board = await runtime.store.read_colony_board(
                workspace_id=workspace_id, mission_id=mission_id, limit=200
            )
            expired = await runtime.store.assess_expired_colony_claims(
                workspace_id=workspace_id, mission_id=mission_id, limit=100
            )

            def _bounded(item, fields):
                return {
                    key: (str(item.get(key))[:2000] if isinstance(item.get(key), str) else item.get(key))
                    for key in fields
                }

            artifacts = [
                _bounded(item, (
                    "entry_id", "kind", "task_id", "author_role", "author_agent_id",
                    "version", "content_ref", "content_summary", "content_digest",
                    "supersedes", "provenance", "created_at",
                ))
                for item in board.get("artifacts") or []
                if isinstance(item, Mapping)
            ]
            signals = [
                _bounded(item, (
                    "signal_id", "kind", "task_id", "author_role", "author_agent_id",
                    "summary", "resolves_signal_id", "evidence_ref", "created_at",
                ))
                for item in board.get("signals") or []
                if isinstance(item, Mapping)
            ]
            claims = [
                _bounded(item, (
                    "claim_id", "task_id", "work_key", "owner_id", "status",
                    "lease_expires_at", "created_at",
                ))
                for item in board.get("claims") or []
                if isinstance(item, Mapping)
            ]
            return {
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "artifacts": artifacts,
                "signals": signals,
                "claims": claims,
                "expired_claims": [
                    _bounded(item, (
                        "claim_id", "task_id", "work_key", "owner_id",
                        "lease_expires_at", "recovery_classification",
                        "automatic_retry_permitted",
                    ))
                    for item in expired
                    if isinstance(item, Mapping)
                ],
                "read_only": True,
                "automatic_retry_permitted": False,
                "external_action_authority_granted": False,
                "authority": "advisory_only",
            }
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Director colony state read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Colony state is temporarily unavailable") from exc

    @app.post("/missions/{mission_id}/orchestration/colony/signals/{signal_id}/resolve")
    async def resolve_mission_colony_blocker(
        mission_id: str,
        signal_id: str,
        body: MissionColonyResolutionBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Record an operator resolution for one open colony blocker.

        This clears a coordination signal only. It grants no capability, approves
        no task, verifies no work and authorizes no publication.
        """
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor_id = _require_human_workspace_operator(request, workspace_id)
        if not _colony_observability_enabled():
            raise HTTPException(404, "Director colony observability is disabled")
        runtime = _get_mission_runtime()
        try:
            await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
            reason = str(body.reason).strip()
            resolution_id = hashlib.sha256(
                f"{mission_id}|resolution|{signal_id}|{actor_id}|{reason}".encode("utf-8")
            ).hexdigest()
            result = await runtime.store.publish_colony_signal(
                workspace_id=workspace_id,
                mission_id=mission_id,
                signal_id=resolution_id,
                kind="resolution",
                summary=f"Operator resolution: {reason}"[:2000],
                author_role="operator",
                author_agent_id=actor_id,
                resolves_signal_id=signal_id,
            )
            return {
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "blocker_signal_id": signal_id,
                "resolution_signal_id": resolution_id,
                "resolved": True,
                "replayed": bool(result.get("replayed")),
                "authority": "advisory_only",
                "external_actions_permitted": False,
                "task_approval_or_verification_performed": False,
            }
        except HTTPException:
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director colony blocker resolution failed: %s", type(exc).__name__)
            raise HTTPException(503, "Colony blocker resolution could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/worker-waves/{wave_id}/reconcile")
    async def reconcile_mission_worker_wave(
        mission_id: str,
        wave_id: str,
        body: MissionWorkerWaveReconciliationBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Record an operator request and safely close only provably undispatched agents."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        if not _worker_wave_reconciliation_enabled():
            raise HTTPException(404, "Director worker-wave reconciliation is disabled")
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionRuntimeConflict, MissionRuntimeNotFound
        try:
            result = await runtime.reconcile_worker_wave(
                mission_id=mission_id,
                workspace_id=workspace_id,
                wave_id=wave_id,
                operator_id=_trusted_actor(request),
                reason=body.reason,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
            )
            if result.get("recovery") == "lease_not_expired":
                raise HTTPException(409, "Worker-wave lease has not expired")
            recovery = str(result.get("recovery") or "outcome_unknown")
            return {
                "accepted": True,
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "wave_id": wave_id,
                "event_id": result.get("event_id"),
                "status": result.get("status"),
                "recovery": recovery,
                "counts": result.get("counts") or {},
                "mission_version": result.get("mission_version"),
                "replayed": bool(result.get("replayed", False)),
                "operator_review_required": recovery == "outcome_unknown",
                "automatic_retry_permitted": False,
                "execution_authority_changed": False,
                "external_action_authority_granted": False,
            }
        except HTTPException:
            raise
        except (MissionRuntimeConflict, MissionRuntimeNotFound, ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director worker-wave reconciliation failed: %s", type(exc).__name__)
            raise HTTPException(503, "Worker-wave reconciliation could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/worker-waves/reconcile-stale")
    async def reconcile_stale_mission_worker_waves(
        mission_id: str,
        body: MissionWorkerWaveBatchReconciliationBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Attempt audited reconciliation for expired waves in one operator request."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        if not _worker_wave_reconciliation_enabled():
            raise HTTPException(404, "Director worker-wave reconciliation is disabled")
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionRuntimeConflict, MissionRuntimeNotFound
        try:
            result = await runtime.reconcile_stale_worker_waves(
                mission_id=mission_id,
                workspace_id=workspace_id,
                operator_id=_trusted_actor(request),
                reason=body.reason,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
                max_waves=body.max_waves,
            )
            return {
                "accepted": True,
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "scanned": result.get("scanned", 0),
                "attempted": result.get("attempted", 0),
                "closed": result.get("closed", 0),
                "held": result.get("held", 0),
                "skipped": result.get("skipped", 0),
                "failed": result.get("failed", 0),
                "waves": result.get("waves") or [],
                "operator_review_required": bool(
                    result.get("held", 0) or result.get("failed", 0)
                ),
                "automatic_retry_permitted": False,
                "execution_authority_changed": False,
                "external_action_authority_granted": False,
            }
        except ValueError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except (MissionRuntimeConflict, MissionRuntimeNotFound, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director stale worker-wave reconciliation failed: %s", type(exc).__name__)
            raise HTTPException(503, "Stale worker-wave reconciliation could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/tasks/{task_id}/assign")
    async def assign_mission_task(
        mission_id: str,
        task_id: str,
        body: MissionTaskAssignBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        try:
            await _load_canonical_workspace_task(
                runtime, task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
            )
            snapshot = await runtime.assign_task(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                engine_id=body.engine_id,
                capability=body.capability,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
                director_id=_trusted_actor(request),
            )
            return {"accepted": True, "mission_id": mission_id, "task_id": task_id,
                    "mission_version": snapshot.version, "status": "assigned"}
        except HTTPException:
            raise
        except (ValueError, LookupError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission task assignment failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission task assignment could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/swarm/plan")
    async def plan_mission_swarm(
        mission_id: str,
        body: MissionSwarmPlanBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Preview a bounded advisory specialist roster without spawning agents."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        from .orchestration.swarm_planning import SwarmCandidate
        runtime = _get_mission_runtime()
        try:
            for task_id in body.task_ids:
                await _get_workspace_mission_task(
                    runtime, task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
                )
            plan, snapshot = await runtime.preview_swarm(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_ids=body.task_ids,
                candidates=[
                    SwarmCandidate(
                        agent_id=item.agent_id,
                        task_id=item.task_id,
                        engine_id=item.engine_id,
                        capability=item.capability,
                        role=item.role,
                        priority=item.priority,
                        estimated_tokens=item.estimated_tokens,
                    )
                    for item in body.candidates
                ],
                complexity_score=body.complexity_score,
            )
            return {
                "accepted": True,
                "mission_id": mission_id,
                "mission_version": snapshot.version,
                "complexity_score": plan.complexity_score,
                "target_agent_count": plan.target_agent_count,
                "selected_agents": [item.agent_id for item in plan.selected],
                "deferred_agents": [item.agent_id for item in plan.deferred],
                "estimated_tokens": plan.estimated_tokens,
                "selection_rationale": list(plan.rationale),
                "spawned_agents": [],
                "execution_started": False,
                "external_action_authority_granted": False,
                "state_changed": False,
            }
        except HTTPException:
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director swarm plan preview failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission swarm plan preview is temporarily unavailable") from exc

    @app.post("/missions/{mission_id}/orchestration/swarm/spawn")
    async def spawn_mission_swarm(
        mission_id: str,
        body: MissionSwarmSpawnBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Operator-authorized submission of a candidate roster for Director validation/registration."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        from .orchestration.swarm_planning import SwarmCandidate
        runtime = _get_mission_runtime()
        try:
            for task_id in body.task_ids:
                await _get_workspace_mission_task(
                    runtime, task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
                )
            plan, snapshot = await runtime.spawn_swarm(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_ids=body.task_ids,
                candidates=[
                    SwarmCandidate(
                        agent_id=item.agent_id,
                        task_id=item.task_id,
                        engine_id=item.engine_id,
                        capability=item.capability,
                        role=item.role,
                        priority=item.priority,
                        estimated_tokens=item.estimated_tokens,
                    )
                    for item in body.candidates
                ],
                complexity_score=body.complexity_score,
                idempotency_prefix=body.idempotency_prefix,
                correlation_id=body.correlation_id,
                director_id=_trusted_actor(request),
            )
            return {
                "accepted": True,
                "mission_id": mission_id,
                "mission_version": snapshot.version,
                "complexity_score": plan.complexity_score,
                "target_agent_count": plan.target_agent_count,
                "spawned_agents": [item.agent_id for item in plan.selected],
                "deferred_agents": [item.agent_id for item in plan.deferred],
                "estimated_tokens": plan.estimated_tokens,
                "selection_rationale": list(plan.rationale),
                "agents": snapshot.state_snapshot.get("agents", {}),
                "execution_started": False,
                "external_action_authority_granted": False,
            }
        except HTTPException:
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director swarm registration failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission swarm registration could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/swarm/assess")
    async def assess_and_spawn_mission_swarm(
        mission_id: str,
        body: MissionSwarmAssessBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Let Director assess complexity and select a bounded advisory specialist roster."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_or_advisory_swarm_director(request, workspace_id)
        if len(set(body.task_ids)) != len(body.task_ids):
            raise HTTPException(422, "Duplicate mission task IDs are not allowed")
        runtime = _get_mission_runtime()
        selected_tasks = []
        try:
            for task_id in body.task_ids:
                task_row, task_payload = await _get_workspace_mission_task(
                    runtime, task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
                )
                description = str(task_payload.get("description") or task_payload.get("title") or "").strip()
                capability = str(task_payload.get("capability") or "").strip()
                # Adaptive composition may derive a capability from bounded
                # inference when a task omits it, but it must never be
                # dispatched without canonical task scope. Every other path
                # still requires persisted capability metadata here.
                if not description or (not capability and not body.adaptive_roster):
                    raise HTTPException(409, "Persisted mission task metadata is incomplete")
                sector = task_payload.get("sector") or ""
                criteria_value = task_payload.get("success_criteria") or []
                depends_value = task_payload.get("depends_on") or []
                selected_tasks.append({
                    "task_id": str(task_row.get("id") or task_id),
                    "description": description,
                    "capability": capability,
                    "sector": str(getattr(sector, "value", sector)),
                    "status": str(task_row.get("status") or ""),
                    "depends_on": list(depends_value)[:20] if isinstance(depends_value, (list, tuple)) else [],
                    "success_criteria": list(criteria_value)[:20] if isinstance(criteria_value, (list, tuple)) else [],
                    "allowed_specialists": list(task_payload.get("allowed_specialists") or [])[:16]
                    if isinstance(task_payload.get("allowed_specialists"), (list, tuple)) else [],
                    "impact_score": task_payload.get("impact_score"),
                    "mission_priority": task_payload.get("mission_priority"),
                })
            current = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )

            if body.adaptive_roster:
                if body.candidate_assignments:
                    raise HTTPException(
                        422, "adaptive_roster cannot be combined with candidate_assignments"
                    )
                from .workforce import (
                    adaptive_dispatch_enabled,
                    compose_adaptive_roster,
                )
                if not adaptive_dispatch_enabled():
                    raise HTTPException(
                        409,
                        {
                            "reason": "adaptive_workforce_dispatch_disabled",
                            "activation_flag": "KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED",
                        },
                    )
                state = current.state_snapshot if isinstance(current.state_snapshot, Mapping) else {}
                objective = str(
                    state.get("objective") or state.get("mission_objective") or ""
                ).strip()
                if not objective:
                    objective = " ".join(
                        str(item.get("description") or "") for item in selected_tasks
                    ).strip()[:2000]
                composition = await compose_adaptive_roster(
                    service=_workforce_service(),
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    tasks=selected_tasks,
                    objective=objective or f"Mission {mission_id}",
                    actor_id=_trusted_actor(request),
                )
                if not composition.accepted:
                    log.info(
                        "Director adaptive roster held mission_id=%s reason=%s",
                        mission_id,
                        ",".join(composition.reason_codes)[:160],
                    )
                    return composition.hold_view()
                from .orchestration.swarm_planning import partition_existing_candidates
                existing_agents = current.state_snapshot.get("agents", {})
                new_candidates, reused_agent_ids = partition_existing_candidates(
                    list(composition.candidates),
                    existing_agents if isinstance(existing_agents, Mapping) else {},
                )
                plan = None
                snapshot = current
                if new_candidates:
                    plan, snapshot = await runtime.spawn_swarm(
                        mission_id=mission_id,
                        workspace_id=workspace_id,
                        task_ids=body.task_ids,
                        candidates=new_candidates,
                        complexity_score=composition.complexity_score,
                        idempotency_prefix=body.idempotency_prefix,
                        correlation_id=body.correlation_id,
                        director_id=_trusted_actor(request),
                    )
                persisted_agents = snapshot.state_snapshot.get("agents", {})
                persisted_agents = (
                    persisted_agents if isinstance(persisted_agents, Mapping) else {}
                )
                candidate_agent_ids = [item.agent_id for item in composition.candidates]
                registered_agent_ids = [
                    agent_id for agent_id in candidate_agent_ids
                    if agent_id in persisted_agents
                ]
                active_agent_ids = [
                    agent_id for agent_id in registered_agent_ids
                    if str((persisted_agents.get(agent_id) or {}).get("status") or "")
                    in {"spawned", "running"}
                ]
                deferred_agent_ids = [
                    agent_id for agent_id in candidate_agent_ids
                    if agent_id not in persisted_agents
                ]
                estimated_tokens = sum(
                    int((persisted_agents.get(agent_id) or {}).get("estimated_tokens", 0) or 0)
                    for agent_id in registered_agent_ids
                )
                return {
                    "accepted": True,
                    "mission_id": mission_id,
                    "mission_version": snapshot.version,
                    "roster_source": "adaptive",
                    "complexity_score": composition.complexity_score,
                    "rationale": (
                        "Composed the advisory specialist roster from the live "
                        "mission tasks, the authorised capability catalogue and "
                        "canonical per-task specialist scope."
                    ),
                    "spawn_recommended": bool(active_agent_ids),
                    "candidate_count": len(candidate_agent_ids),
                    "target_agent_count": (
                        plan.target_agent_count + len(reused_agent_ids)
                        if plan is not None else len(active_agent_ids)
                    ),
                    "spawned_agents": active_agent_ids,
                    "registered_agents": registered_agent_ids,
                    "reused_existing_agents": reused_agent_ids,
                    "deferred_agents": deferred_agent_ids,
                    "estimated_tokens": estimated_tokens,
                    "selection_rationale": (
                        list(plan.rationale) if plan is not None
                        else ["adaptive_roster_reused"]
                    ),
                    "agents": persisted_agents,
                    "design": dict(composition.design),
                    "validation": dict(composition.validation),
                    "diagnostics": dict(composition.diagnostics),
                    "execution_started": False,
                    "external_action_authority_granted": False,
                    "canonical_task_state_changed": False,
                }

            # A persisted Director proposal may carry a previously assessed,
            # bounded advisory roster. Reuse it rather than asking the model to
            # independently choose a second roster during the execution handoff.
            # Every assignment is revalidated against canonical task permissions
            # and the live workspace-scoped adapter registry before registration.
            if body.candidate_assignments:
                from .orchestration.swarm_planning import (
                    SwarmCandidate,
                    partition_existing_candidates,
                )
                task_scope = {
                    item["task_id"]: {
                        (str(pair.get("engine_id") or ""), str(pair.get("capability") or ""))
                        for pair in (item.get("allowed_specialists") or [])
                        if isinstance(pair, Mapping)
                    }
                    for item in selected_tasks
                }
                registered_pairs = set()
                for adapter in runtime.adapters.describe():
                    if (
                        isinstance(adapter, Mapping)
                        and adapter.get("scope_type") == "workspace"
                        and adapter.get("authority") == "none"
                    ):
                        registered_pairs.update(
                            (str(adapter.get("engine_id") or ""), str(capability))
                            for capability in (adapter.get("capabilities") or [])
                        )
                candidates = []
                seen_assignments = set()
                seen_agent_ids = set()
                for item in body.candidate_assignments:
                    pair = (item.engine_id, item.capability)
                    assignment_key = (item.task_id, item.engine_id, item.capability)
                    if (
                        item.task_id not in task_scope
                        or pair not in task_scope[item.task_id]
                        or pair not in registered_pairs
                        or assignment_key in seen_assignments
                        or item.agent_id in seen_agent_ids
                    ):
                        raise HTTPException(422, "Persisted specialist roster is outside canonical task scope")
                    seen_assignments.add(assignment_key)
                    seen_agent_ids.add(item.agent_id)
                    candidates.append(SwarmCandidate(
                        agent_id=item.agent_id,
                        task_id=item.task_id,
                        engine_id=item.engine_id,
                        capability=item.capability,
                        role=item.role,
                        priority=item.priority,
                        estimated_tokens=item.estimated_tokens,
                    ))
                if not candidates:
                    raise HTTPException(422, "Persisted specialist roster is empty")

                # Assessment retries reuse exact existing assignments and add
                # only missing specialists. A conflicting agent-ID reuse fails
                # closed; an identical assignment is not spawned twice.
                existing_agents = current.state_snapshot.get("agents", {})
                new_candidates, reused_agent_ids = partition_existing_candidates(
                    candidates,
                    existing_agents if isinstance(existing_agents, Mapping) else {},
                )
                plan = None
                snapshot = current
                if new_candidates:
                    plan, snapshot = await runtime.spawn_swarm(
                        mission_id=mission_id,
                        workspace_id=workspace_id,
                        task_ids=body.task_ids,
                        candidates=new_candidates,
                        complexity_score=(
                            body.complexity_score
                            if body.complexity_score is not None else 0.4
                        ),
                        idempotency_prefix=body.idempotency_prefix,
                        correlation_id=body.correlation_id,
                        director_id=_trusted_actor(request),
                    )

                persisted_agents = snapshot.state_snapshot.get("agents", {})
                persisted_agents = persisted_agents if isinstance(persisted_agents, Mapping) else {}
                original_candidate_ids = [item.agent_id for item in candidates]
                candidate_agent_ids = list(dict.fromkeys(
                    original_candidate_ids
                    + [item.agent_id for item in new_candidates]
                    + reused_agent_ids
                ))
                registered_agent_ids = [
                    agent_id for agent_id in candidate_agent_ids
                    if agent_id in persisted_agents
                ]
                active_agent_ids = [
                    agent_id for agent_id in registered_agent_ids
                    if str((persisted_agents.get(agent_id) or {}).get("status") or "")
                    in {"spawned", "running"}
                ]
                deferred_agent_ids = [
                    agent_id for agent_id in candidate_agent_ids
                    if agent_id not in persisted_agents
                ]
                estimated_tokens = sum(
                    int((persisted_agents.get(agent_id) or {}).get("estimated_tokens", 0) or 0)
                    for agent_id in registered_agent_ids
                )
                retry_agent_ids = [
                    agent_id for agent_id in candidate_agent_ids
                    if agent_id not in set(original_candidate_ids)
                ]
                return {
                    "accepted": True,
                    "mission_id": mission_id,
                    "mission_version": snapshot.version,
                    "complexity_score": (
                        plan.complexity_score if plan is not None
                        else (body.complexity_score if body.complexity_score is not None else 0.4)
                    ),
                    "rationale": "Reused the persisted Director-approved advisory roster, registered missing assignments, and applied one bounded read-only research retry where a prior contribution was unavailable.",
                    "spawn_recommended": bool(active_agent_ids),
                    "candidate_count": len(candidate_agent_ids),
                    "target_agent_count": (
                        plan.target_agent_count + len(reused_agent_ids)
                        if plan is not None else len(active_agent_ids)
                    ),
                    "spawned_agents": active_agent_ids,
                    "registered_agents": registered_agent_ids,
                    "retry_agents": retry_agent_ids,
                    "reused_existing_agents": reused_agent_ids,
                    "deferred_agents": deferred_agent_ids,
                    "estimated_tokens": estimated_tokens,
                    "selection_rationale": (
                        list(plan.rationale) if plan is not None
                        else ["persisted_roster_reused"]
                    ),
                    "agents": persisted_agents,
                    "execution_started": False,
                    "external_action_authority_granted": False,
                    "canonical_task_state_changed": False,
                }

            from ai.gateway import get_llm_gateway
            assessment = await assess_swarm_roster(
                gateway=get_llm_gateway(),
                workspace_id=workspace_id,
                mission_id=mission_id,
                idempotency_prefix=body.idempotency_prefix,
                tasks=selected_tasks,
                adapter_catalogue=runtime.adapters.describe(),
                existing_agents=current.state_snapshot.get("agents", {}),
            )
            if assessment.candidates:
                plan, snapshot = await runtime.spawn_swarm(
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    task_ids=body.task_ids,
                    candidates=assessment.candidates,
                    complexity_score=assessment.complexity_score,
                    idempotency_prefix=body.idempotency_prefix,
                    correlation_id=body.correlation_id,
                    director_id=_trusted_actor(request),
                )
            else:
                plan = None
                snapshot = current
            return {
                "accepted": True,
                "mission_id": mission_id,
                "mission_version": snapshot.version,
                "complexity_score": assessment.complexity_score,
                "rationale": assessment.rationale,
                "spawn_recommended": assessment.spawn_recommended,
                "candidate_count": len(assessment.candidates),
                "target_agent_count": plan.target_agent_count if plan else 0,
                "spawned_agents": [item.agent_id for item in plan.selected] if plan else [],
                "deferred_agents": [item.agent_id for item in plan.deferred] if plan else [],
                "estimated_tokens": plan.estimated_tokens if plan else 0,
                "selection_rationale": list(plan.rationale) if plan else [],
                "agents": snapshot.state_snapshot.get("agents", {}),
                "llm_provider": assessment.provider,
                "llm_model": assessment.model,
                "llm_request_id": assessment.request_id,
                "execution_started": False,
                "external_action_authority_granted": False,
                "canonical_task_state_changed": False,
            }
        except HTTPException:
            raise
        except SwarmAssessmentUnavailable as exc:
            log.warning("Director swarm assessment unavailable: %s", str(exc)[:120])
            raise HTTPException(503, "Director swarm assessment is temporarily unavailable") from exc
        except SwarmAssessmentError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director swarm assessment/registration failed: %s", type(exc).__name__)
            raise HTTPException(503, "Director swarm assessment could not be confirmed") from exc

    def _workforce_design_kwargs(body: MissionWorkforceBody) -> dict:
        return {
            "task_ids": body.task_ids or None,
            "objective": body.objective,
            "success_criteria": body.success_criteria,
            "constraints": body.constraints,
            "requested_requirements": [
                item.model_dump(exclude_none=True) for item in body.requested_requirements
            ],
            "max_replans": body.max_replans,
            "replans_used": body.replans_used,
        }

    def _workforce_planning_kwargs(body: MissionWorkforceBody) -> dict:
        return {
            **_workforce_design_kwargs(body),
            "complexity_score": body.complexity_score,
        }

    def _workforce_service():
        from .workforce import (
            ModelCapabilityInference,
            WorkforceRuntimeService,
            model_inference_enabled,
            model_inference_workspaces,
        )

        inference = getattr(app.state, "director_workforce_capability_inference", None)
        if inference is None and model_inference_enabled():
            inference = ModelCapabilityInference(
                allowed_workspaces=model_inference_workspaces()
            )
        return WorkforceRuntimeService(_get_mission_runtime(), inference=inference)

    @app.post("/missions/{mission_id}/orchestration/workforce/design")
    async def design_mission_workforce(
        mission_id: str,
        body: MissionWorkforceBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Design a capability-derived workforce without spawning agents."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        actor_id = _trusted_actor(request)
        from .workforce import WorkforceContractError, WorkforceRuntimeError

        try:
            result = await _workforce_service().design(
                mission_id=mission_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                identity_verified=True,
                **_workforce_design_kwargs(body),
            )
            return {"accepted": True, "mission_id": mission_id, **result.to_operator_view()}
        except WorkforceContractError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except WorkforceRuntimeError as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except (ValueError, LookupError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director workforce design failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission workforce design is temporarily unavailable") from exc

    @app.post("/missions/{mission_id}/orchestration/workforce/preview")
    async def preview_mission_workforce(
        mission_id: str,
        body: MissionWorkforceBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Preview the bounded runtime roster for an adaptive workforce design."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        actor_id = _trusted_actor(request)
        from .workforce import WorkforceContractError, WorkforceRuntimeError

        try:
            result = await _workforce_service().preview(
                mission_id=mission_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                identity_verified=True,
                **_workforce_planning_kwargs(body),
            )
            return {"accepted": True, "mission_id": mission_id, **result.to_operator_view()}
        except WorkforceContractError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except WorkforceRuntimeError as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except (ValueError, LookupError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director workforce preview failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission workforce preview is temporarily unavailable") from exc

    @app.post("/missions/{mission_id}/orchestration/workforce/preview-access")
    async def preview_mission_workforce_access(
        mission_id: str,
        request: Request,
        response: Response,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Temporary, audited, Design/Preview-only access for one mission.

        The route accepts no workspace and no execution input. It resolves the
        verified human principal from the canonical request context, enforces
        the fixed workspace/mission binding, the dedicated permission and the
        opt-in flag, then calls the same read-only workforce preview service as
        the standard preview route. It never admits, executes, spawns,
        dispatches, mutates or publishes anything.
        """
        from .orchestration import MissionRuntimeNotFound
        from .workforce import WorkforceContractError, WorkforceRuntimeError
        from .workforce import preview_access as access

        context = getattr(request.state, "request_context", None)
        correlation_id = access.correlation_id_for(request, context)
        audit_sink = getattr(app.state, "director_workforce_preview_audit_sink", None)

        def _context_value(name: str) -> str | None:
            value = getattr(context, name, None) if context is not None else None
            return str(value) if value else None

        async def _deny(
            reason: str,
            status_code: int,
            detail: str,
            *,
            actor_id: str | None = None,
            workspace_id: str | None = None,
            role: str | None = None,
        ):
            await access.record_preview_access(
                allowed=False,
                reason=reason,
                actor_id=actor_id,
                workspace_id=workspace_id,
                mission_id=mission_id,
                correlation_id=correlation_id,
                role=role,
                http_status=status_code,
                sink=audit_sink,
            )
            raise HTTPException(status_code, detail)

        response.headers["X-Correlation-ID"] = correlation_id
        response.headers["X-KDO-Workforce-Preview-Access"] = "design-preview-only"

        if not access.preview_access_enabled():
            await _deny(
                "preview_access_disabled",
                404,
                "Workforce preview access is not enabled",
                actor_id=_context_value("principal_id"),
                workspace_id=_context_value("workspace_id"),
                role=_context_value("role"),
            )

        try:
            await _require_auth(request, credentials)
        except HTTPException as exc:
            reason = {
                401: "authentication_required",
                403: "authentication_failed",
                503: "authentication_unavailable",
            }.get(exc.status_code, "authentication_failed")
            detail = str(exc.detail)[:200] if isinstance(exc.detail, str) else "Authentication required"
            await _deny(
                reason,
                exc.status_code,
                detail,
                actor_id=_context_value("principal_id"),
                workspace_id=_context_value("workspace_id"),
                role=_context_value("role"),
            )

        bound_context = getattr(request.state, "request_context", None)
        gateway_headers = any(
            request.headers.get(name)
            for name in (
                "X-KCPG-Context-Timestamp",
                "X-KCPG-Context-Signature",
                "X-KCPG-Context-Actor-ID",
            )
        )
        if bound_context is not None and (
            getattr(bound_context, "species_privileges", False) or gateway_headers
        ):
            try:
                from core.security.deps import require_auth_context

                await require_auth_context(request)
            except HTTPException as exc:
                await _deny(
                    "gateway_context_invalid",
                    exc.status_code,
                    "A verified human workspace identity is required",
                    actor_id=_context_value("principal_id"),
                    workspace_id=_context_value("workspace_id"),
                    role=_context_value("role"),
                )
            context = getattr(request.state, "request_context", None)

        try:
            principal = access.authorize_preview_access(
                context=getattr(request.state, "request_context", None),
                identity=getattr(request.state, "auth_identity", None),
                mission_id=mission_id,
                correlation_id=correlation_id,
            )
        except access.PreviewAccessDenied as exc:
            await _deny(
                exc.reason,
                exc.status_code,
                exc.detail,
                actor_id=_context_value("principal_id"),
                workspace_id=_context_value("workspace_id"),
                role=_context_value("role"),
            )

        limiter = getattr(app.state, "director_workforce_preview_rate_limiter", None)
        if limiter is None:
            # Fail closed: a missing limiter must never silently bypass the
            # documented rate-limit contract.
            await _deny(
                "rate_limit_unavailable",
                503,
                "Workforce preview rate limiting is unavailable",
                actor_id=principal.actor_id,
                workspace_id=principal.workspace_id,
                role=principal.role,
            )
        try:
            allowed = await asyncio.to_thread(
                limiter.is_allowed,
                access.rate_limit_key(principal),
                access.preview_access_rate_limit_per_minute(),
            )
        except Exception as exc:
            log.warning(
                "Director workforce preview rate limiter failed: %s",
                type(exc).__name__,
            )
            await _deny(
                "rate_limit_unavailable",
                503,
                "Workforce preview rate limiting is unavailable",
                actor_id=principal.actor_id,
                workspace_id=principal.workspace_id,
                role=principal.role,
            )
        if not allowed:
            await _deny(
                "rate_limited",
                429,
                "Too many workforce preview requests",
                actor_id=principal.actor_id,
                workspace_id=principal.workspace_id,
                role=principal.role,
            )

        try:
            payload = await access.read_bounded_json_body(
                request, access.preview_access_max_body_bytes()
            )
        except access.PreviewAccessDenied as exc:
            await _deny(
                exc.reason,
                exc.status_code,
                exc.detail,
                actor_id=principal.actor_id,
                workspace_id=principal.workspace_id,
                role=principal.role,
            )
        try:
            body = MissionWorkforcePreviewAccessBody.model_validate(payload)
        except ValidationError:
            await _deny(
                "invalid_request_body",
                422,
                "Invalid workforce preview request body",
                actor_id=principal.actor_id,
                workspace_id=principal.workspace_id,
                role=principal.role,
            )

        try:
            result = await _workforce_service().preview(
                mission_id=mission_id,
                workspace_id=principal.workspace_id,
                actor_id=principal.actor_id,
                identity_verified=True,
                **_workforce_planning_kwargs(body),
            )
        except MissionRuntimeNotFound:
            await _deny(
                "mission_not_found",
                404,
                "Mission not found in the permitted workspace",
                actor_id=principal.actor_id,
                workspace_id=principal.workspace_id,
                role=principal.role,
            )
        except WorkforceContractError as exc:
            await _deny(
                "workforce_contract_rejected",
                422,
                str(exc)[:200],
                actor_id=principal.actor_id,
                workspace_id=principal.workspace_id,
                role=principal.role,
            )
        except WorkforceRuntimeError as exc:
            await _deny(
                "workforce_runtime_rejected",
                409,
                str(exc)[:200],
                actor_id=principal.actor_id,
                workspace_id=principal.workspace_id,
                role=principal.role,
            )
        except (ValueError, LookupError) as exc:
            await _deny(
                "workforce_request_rejected",
                409,
                str(exc)[:200],
                actor_id=principal.actor_id,
                workspace_id=principal.workspace_id,
                role=principal.role,
            )
        except PermissionError:
            await _deny(
                "workforce_permission_denied",
                403,
                "Workforce preview is not permitted",
                actor_id=principal.actor_id,
                workspace_id=principal.workspace_id,
                role=principal.role,
            )
        except Exception as exc:
            log.warning(
                "Director workforce preview access failed: %s", type(exc).__name__
            )
            await _deny(
                "workforce_preview_unavailable",
                503,
                "Mission workforce preview is temporarily unavailable",
                actor_id=principal.actor_id,
                workspace_id=principal.workspace_id,
                role=principal.role,
            )

        operator_view = result.to_operator_view()
        design_view = operator_view.get("design") if isinstance(operator_view, dict) else None
        validation_view = operator_view.get("validation") if isinstance(operator_view, dict) else None
        preview_view = operator_view.get("preview") if isinstance(operator_view, dict) else None
        await access.record_preview_access(
            allowed=True,
            reason="preview_allowed",
            actor_id=principal.actor_id,
            workspace_id=principal.workspace_id,
            mission_id=mission_id,
            correlation_id=correlation_id,
            role=principal.role,
            http_status=200,
            sink=audit_sink,
            extra={
                "design_status": str((design_view or {}).get("status") or ""),
                "validation_status": str((validation_view or {}).get("status") or ""),
                "selected_agent_count": len((preview_view or {}).get("selected_agents") or []),
                "deferred_agent_count": len((preview_view or {}).get("deferred_agents") or []),
            },
        )
        return {
            "accepted": True,
            "mission_id": mission_id,
            **operator_view,
            "preview_access": {
                "scope": "design_preview_only",
                "workspace_id": principal.workspace_id,
                "mission_id": mission_id,
                "permission": access.PREVIEW_ACCESS_PERMISSION,
                "feature_flag": access.PREVIEW_ACCESS_ENABLED_ENV,
                "correlation_id": correlation_id,
                "mission_admission_allowed": False,
                "task_execution_allowed": False,
                "agent_spawn_allowed": False,
                "dispatch_allowed": False,
                "mutation_allowed": False,
                "publish_allowed": False,
                "execution_authority_granted": False,
            },
        }

    @app.post("/missions/{mission_id}/orchestration/workforce/spawn")
    async def spawn_mission_workforce(
        mission_id: str,
        body: MissionWorkforceSpawnBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Validate and register an adaptive advisory workforce under the runtime."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor_id = _require_human_workspace_operator(request, workspace_id)
        from .workforce import (
            WorkforceAdmissionDenied,
            WorkforceContractError,
            WorkforceRuntimeError,
        )

        try:
            result = await _workforce_service().spawn(
                mission_id=mission_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                identity_verified=True,
                idempotency_prefix=body.idempotency_prefix,
                correlation_id=body.correlation_id,
                director_id=actor_id,
                **_workforce_planning_kwargs(body),
            )
            return {"accepted": True, "mission_id": mission_id, **result.to_operator_view()}
        except WorkforceAdmissionDenied as exc:
            raise HTTPException(
                403,
                {
                    "reason": exc.reason,
                    "validation": exc.validation.to_operator_view() if exc.validation else None,
                },
            ) from exc
        except WorkforceContractError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except WorkforceRuntimeError as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except (ValueError, LookupError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director workforce spawn failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission workforce registration could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/workforce/completion")
    async def assess_mission_workforce_completion(
        mission_id: str,
        body: MissionWorkforceBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Assess evidence-backed capability completion; never completes the mission."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        actor_id = _trusted_actor(request)
        from .workforce import WorkforceContractError, WorkforceRuntimeError

        try:
            result = await _workforce_service().assess_completion(
                mission_id=mission_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                identity_verified=True,
                **_workforce_design_kwargs(body),
            )
            return {"accepted": True, "mission_id": mission_id, **result.to_operator_view()}
        except WorkforceContractError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except WorkforceRuntimeError as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except (ValueError, LookupError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director workforce completion failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission workforce completion is temporarily unavailable") from exc

    @app.post("/missions/{mission_id}/orchestration/workforce/replan")
    async def replan_mission_workforce(
        mission_id: str,
        body: MissionWorkforceReplanBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return a bounded replan decision; this endpoint never spawns agents."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        actor_id = _trusted_actor(request)
        from .workforce import WorkforceContractError, WorkforceRuntimeError

        try:
            result = await _workforce_service().replan(
                mission_id=mission_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                identity_verified=True,
                new_requirements=[
                    item.model_dump(exclude_none=True) for item in body.new_requirements
                ],
                reason=body.reason,
                severity=body.severity,
                observed_deviation=body.observed_deviation,
                evidence_refs=body.evidence_refs,
                **_workforce_design_kwargs(body),
            )
            return {"accepted": True, "mission_id": mission_id, **result.to_operator_view()}
        except WorkforceContractError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except WorkforceRuntimeError as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except (ValueError, LookupError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director workforce replan failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission workforce replan is temporarily unavailable") from exc

    @app.post("/missions/{mission_id}/orchestration/worker-wave")
    async def run_mission_worker_wave(
        mission_id: str, body: MissionWorkerWaveBody, request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Run a bounded batch of already spawned advisory specialists."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_or_advisory_swarm_director(request, workspace_id)
        if len(set(body.agent_ids)) != len(body.agent_ids):
            raise HTTPException(422, "Duplicate agent IDs are not allowed")
        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
            agents = snapshot.state_snapshot.get("agents") or {}
            derived_objectives: dict[str, str] = {}
            derived_inputs: dict[str, dict] = {}
            task_payloads_by_agent: dict[str, dict] = {}
            task_dependencies: list[dict] = []
            for agent_id in body.agent_ids:
                agent = agents.get(agent_id) or {}

                task_id = str(agent.get("task_id") or "").strip()
                if not task_id:
                    raise HTTPException(404, "Mission agent not found")
                # Hydrate from the canonical workspace/mission-scoped store. The
                # process-local Director registry is intentionally not authoritative
                # and may be empty after a restart.
                task_row, task_payload = await _get_workspace_mission_task(
                    runtime, task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
                )
                task_payloads_by_agent[agent_id] = dict(task_payload)
                context = getattr(request.state, "request_context", None)
                if (
                    context is None
                    or getattr(context, "species_privileges", False)
                    or str(getattr(context, "workspace_id", "") or "") != workspace_id
                ):
                    raise HTTPException(403, "A trusted workspace identity is required for bounded advisory execution")
                # Bind each specialist to its canonical persisted task. Client-
                # supplied objective/input text is intentionally ignored.
                description = str(
                    task_payload.get("description") or task_payload.get("title") or ""
                ).strip()
                if not description:
                    raise HTTPException(409, "Persisted mission task has no executable objective")
                criteria_value = task_payload.get("success_criteria") or []
                depends_value = task_payload.get("depends_on") or []
                criteria = list(criteria_value)[:20] if isinstance(criteria_value, (list, tuple)) else []
                depends_on = list(depends_value)[:20] if isinstance(depends_value, (list, tuple)) else []
                capability = str(
                    task_payload.get("capability") or agent.get("capability") or ""
                ).strip()
                if capability != str(agent.get("capability") or "").strip():
                    raise HTTPException(409, "Persisted mission task capability does not match its agent assignment")

                derived_objectives[agent_id] = (
                    f"Mission task: {description}\n"
                    f"Required capability: {capability}\n"
                    f"Success criteria: {json.dumps(criteria, ensure_ascii=False, default=str)}\n"
                )[:4000]
                raw_preview = task_payload.get("inputs_preview") or {}
                preview_limits = {
                    "topic": 300,
                    "brief": 3000,
                    "brand_name": 200,
                    "brand_slug": 120,
                    "audience": 800,
                    "voice": 500,
                    "platform": 40,
                    "source_material": 6000,
                }
                safe_preview = {}
                if isinstance(raw_preview, Mapping):
                    for key, limit in preview_limits.items():
                        value = raw_preview.get(key)
                        if isinstance(value, str) and len(value.strip()) <= limit:
                            safe_preview[key] = value.strip()
                # Brand identity comes from the canonical persisted task, never
                # from model-authored preview inputs or the worker request.
                task_brand_id = str(task_payload.get("brand_id") or "").strip()
                if task_brand_id:
                    safe_preview["brand_id"] = task_brand_id[:128]
                derived_inputs[agent_id] = {
                    "task_id": str(task_row.get("id") or task_id),
                    "capability": capability,
                    "success_criteria": criteria,
                    "depends_on": depends_on,
                    **safe_preview,
                }
                task_dependencies.append({"task_id": task_id, "depends_on": depends_on})
            # Phase 4 context guard: run after task-derived objectives/inputs
            # are assembled and before any durable colony claim is acquired.
            await _require_worker_wave_dispatch_context(
                runtime,
                mission_id=mission_id,
                workspace_id=workspace_id,
                agent_ids=body.agent_ids,
                wave_budget_seconds=body.timeout_seconds,
                brief=next(iter(derived_objectives.values()), mission_id),
            )
            from .orchestration.colony import run_coordinated_wave
            from .skills.wave_integration import skill_wave_integration_enabled
            from .orchestration.prompt_builder import (
                compose_wave_prompts,
                prompt_composition_enabled,
            )

            skill_wave_on = skill_wave_integration_enabled()
            prompt_composition_on = prompt_composition_enabled()
            skill_service = None
            if skill_wave_on or prompt_composition_on:
                skill_service = getattr(app.state, "director_skill_service", None)
                if skill_service is None:
                    from .skills.service import build_skill_service

                    skill_service = build_skill_service(
                        director_store=getattr(director, "store", None),
                        adapter_registry=getattr(runtime, "adapters", None),
                    )
                    app.state.director_skill_service = skill_service
                else:
                    skill_service.attach_adapter_registry(getattr(runtime, "adapters", None))

            prompt_composition: dict | None = None
            if prompt_composition_on and skill_service is not None:
                # Replace the hardcoded objective bundle with prompts composed
                # from the pinned SkillPlan + this task's own context. When the
                # flag is off, ``derived_objectives`` is untouched.
                try:
                    compositions = compose_wave_prompts(
                        skill_service,
                        mission_id=mission_id,
                        workspace_id=workspace_id,
                        agents={agent_id: agents.get(agent_id) or {} for agent_id in body.agent_ids},
                        objectives=derived_objectives,
                        inputs_by_agent=derived_inputs,
                        task_payloads=task_payloads_by_agent,
                        tasks=task_dependencies,
                        budget_seconds=body.timeout_seconds,
                        correlation_id=body.correlation_id,
                        deadline_monotonic=time.monotonic() + float(body.timeout_seconds),
                    )
                except Exception as exc:
                    log.warning(
                        "Director skill prompt composition failed: %s",
                        type(exc).__name__,
                    )
                    compositions = {}
                for agent_id, composition in compositions.items():
                    derived_objectives[agent_id] = composition.prompt
                if compositions:
                    prompt_composition = {
                        "schema_version": next(iter(compositions.values())).schema_version,
                        "enabled": True,
                        "tasks": {
                            agent_id: composition.to_evidence()
                            for agent_id, composition in sorted(compositions.items())
                        },
                        "authority": "advisory_only",
                        "execution_authority_granted": False,
                        "publish_permitted": False,
                    }

            result = await run_coordinated_wave(runtime, mission_id=mission_id, workspace_id=workspace_id,
                agent_ids=body.agent_ids, objectives=derived_objectives, inputs_by_agent=derived_inputs,
                idempotency_prefix=body.idempotency_prefix, correlation_id=body.correlation_id,
                timeout_seconds=body.timeout_seconds, director_id=_trusted_actor(request),
                skill_service=skill_service if skill_wave_on else None)
            if prompt_composition is not None:
                result["prompt_composition"] = prompt_composition
            return {"accepted": result.get("status") != "skill_gap_hold", **result}
        except HTTPException:
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director bounded worker wave failed: %s", type(exc).__name__)
            raise HTTPException(503, "Bounded worker wave could not be confirmed") from exc
    @app.get("/missions/{mission_id}/orchestration/context")
    async def get_mission_context(
        mission_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
        wave_budget_seconds: Optional[float] = None,
        agent_ids: Optional[str] = None,
    ):
        """Preview the mission's dispatch context without dispatching anything.

        This is a read-only join of the role plan, route-aware deadlines and
        precedent retrieval. It never spawns agents and never permits publishing.
        """
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        runtime = _get_mission_runtime()
        build_context = getattr(runtime, "mission_context", None)
        if not callable(build_context):
            raise HTTPException(503, "Mission context assembly is unavailable")
        selected_agents = None
        if agent_ids:
            selected_agents = [
                value.strip() for value in agent_ids.split(",") if value.strip()
            ]
        try:
            context = await build_context(
                mission_id=mission_id,
                workspace_id=workspace_id,
                agent_ids=selected_agents,
                wave_budget_seconds=wave_budget_seconds,
                brief=f"Mission {mission_id}",
            )
        except HTTPException:
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning(
                "Director mission context preview failed: %s", type(exc).__name__
            )
            raise HTTPException(503, "Mission context preview could not be confirmed") from exc
        if context is None:
            return {
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "dispatch_permitted": False,
                "publish_permitted": False,
                "reason": "context_unavailable_no_agent_route",
                "authority": "advisory_only",
            }
        return context.to_operator_view()

    @app.get("/missions/{mission_id}/orchestration/learning-signals")
    async def get_mission_learning_signals(
        mission_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """List advisory OODA learning signals for the workspace.

        Signals are never execution or publish authority; a policy change still
        requires explicit human review and activation.
        """
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        runtime = _get_mission_runtime()
        learner = getattr(runtime, "ooda_learner", None)
        signals = []
        configured = learner is not None
        storage_available = configured
        if configured:
            try:
                loaded = await asyncio.to_thread(learner.signals_for, workspace_id)
                signals = [signal.to_dict() for signal in loaded]
            except Exception as exc:
                # An unreadable durable store is not an empty signal history.
                storage_available = False
                log.warning(
                    "Director OODA signal read unavailable: %s",
                    type(exc).__name__,
                )
        return {
            "mission_id": mission_id,
            "workspace_id": workspace_id,
            "configured": configured,
            "storage_available": storage_available,
            "trusted_verifier_available": bool(
                getattr(
                    getattr(runtime, "verification_authority", None),
                    "has_trusted_verifiers",
                    False,
                )
            ),
            "status": "ready" if storage_available else (
                "not_configured" if not configured else "storage_unavailable"
            ),
            "signals": signals,
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "publish_authority_granted": False,
        }

    @app.post("/missions/{mission_id}/orchestration/advisory/finalize")
    async def finalize_mission_advisory_work(mission_id: str, request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        """Close a completed workspace advisory cycle after all Director follow-up waves."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_or_advisory_swarm_director(request, workspace_id)
        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.finalize_advisory_mission(
                mission_id=mission_id, workspace_id=workspace_id,
                idempotency_key=f"advisory-finalize:{mission_id}",
                correlation_id=f"advisory-finalize:{mission_id}",
                reason="Director completed the bounded advisory specialist cycle. Canonical tasks remain unapproved for separate governed review.",
            )
            return {"mission_id": mission_id, "status": snapshot.status, "phase": snapshot.phase, "mission_version": snapshot.version, "task_status": dict((snapshot.state_snapshot or {}).get("task_status") or {}), "authority": "none", "external_actions_permitted": False, "publishing_authority_granted": False}
        except HTTPException:
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director advisory mission finalization failed: %s", type(exc).__name__)
            raise HTTPException(503, "Advisory mission finalization could not be confirmed") from exc
    @app.post("/missions/{mission_id}/orchestration/agents/{agent_id}/execute")
    async def execute_mission_agent(
        mission_id: str,
        agent_id: str,
        body: MissionAgentExecuteBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Run one persisted specialist using only its canonical task context."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionTaskNotReady
        from .orchestration.state_machine import MissionRuntimeConflict
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            agent = (snapshot.state_snapshot.get("agents") or {}).get(agent_id) or {}
            task_id = str(agent.get("task_id") or "")
            if not task_id:
                raise HTTPException(404, "Mission agent not found")
            task_row = await runtime.store.get_workspace_task(
                task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
            )
            if task_row is None:
                raise HTTPException(404, "Mission task not found")
            task_payload = task_row.get("payload") or {}
            if not isinstance(task_payload, Mapping):
                raise HTTPException(409, "Persisted mission task context is invalid")
            description = str(
                task_payload.get("description") or task_payload.get("title") or ""
            ).strip()
            if not description:
                raise HTTPException(409, "Persisted mission task has no executable objective")
            capability = str(
                task_payload.get("capability") or agent.get("capability") or ""
            ).strip()
            criteria_value = task_payload.get("success_criteria") or []
            depends_value = task_payload.get("depends_on") or []
            criteria = list(criteria_value)[:20] if isinstance(criteria_value, (list, tuple)) else []
            depends_on = list(depends_value)[:20] if isinstance(depends_value, (list, tuple)) else []
            derived_objective = (
                f"Mission task: {description}\n"
                f"Required capability: {capability}\n"
                f"Success criteria: {json.dumps(criteria, ensure_ascii=False, default=str)}\n"
            )[:4000]
            raw_preview = task_payload.get("inputs_preview") or {}
            preview_limits = {
                "topic": 300,
                "brief": 3000,
                "brand_name": 200,
                    "brand_slug": 120,
                "audience": 800,
                "voice": 500,
                "platform": 40,
                "source_material": 6000,
            }
            safe_preview = {}
            if isinstance(raw_preview, Mapping):
                for key, limit in preview_limits.items():
                    value = raw_preview.get(key)
                    if isinstance(value, str) and len(value.strip()) <= limit:
                        safe_preview[key] = value.strip()
            task_brand_id = str(task_payload.get("brand_id") or "").strip()
            if task_brand_id:
                safe_preview["brand_id"] = task_brand_id[:128]
            derived_inputs = {
                "task_id": task_id,
                "capability": capability,
                "success_criteria": criteria,
                "depends_on": depends_on,
                **safe_preview,
            }
            prompt_composition_trace = None
            from .orchestration.prompt_builder import (
                compose_wave_prompts,
                prompt_composition_enabled,
            )
            if prompt_composition_enabled():
                skill_service = getattr(app.state, "director_skill_service", None)
                if skill_service is None:
                    from .skills.service import build_skill_service

                    skill_service = build_skill_service(
                        director_store=getattr(director, "store", None),
                        adapter_registry=getattr(runtime, "adapters", None),
                    )
                    app.state.director_skill_service = skill_service
                else:
                    skill_service.attach_adapter_registry(getattr(runtime, "adapters", None))
                try:
                    compositions = compose_wave_prompts(
                        skill_service,
                        mission_id=mission_id,
                        workspace_id=workspace_id,
                        agents={agent_id: agent},
                        objectives={agent_id: derived_objective},
                        inputs_by_agent={agent_id: derived_inputs},
                        task_payloads={agent_id: dict(task_payload)},
                        tasks=[{"task_id": task_id, "depends_on": depends_on}],
                        budget_seconds=body.timeout_seconds,
                        correlation_id=body.correlation_id,
                        deadline_monotonic=time.monotonic() + float(body.timeout_seconds),
                    )
                except Exception as exc:
                    log.warning(
                        "Director skill prompt composition failed: %s",
                        type(exc).__name__,
                    )
                    compositions = {}
                composition = compositions.get(agent_id)
                if composition is not None:
                    derived_objective = composition.prompt
                    prompt_composition_trace = composition.to_evidence()
            contribution = await runtime.execute_agent(
                mission_id=mission_id,
                workspace_id=workspace_id,
                agent_id=agent_id,
                objective=derived_objective,
                inputs=derived_inputs,
                idempotency_prefix=body.idempotency_prefix,
                correlation_id=body.correlation_id,
                timeout_seconds=body.timeout_seconds,
                director_id=_trusted_actor(request),
            )
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )

            replayed = bool(getattr(contribution, "source_metadata", {}).get("replayed", False))
            if replayed:
                follow_up = {
                    "status": "replayed",
                    "spawned_agents": [],
                    "rationale": "Persisted contribution replayed; no new assessment or dispatch was performed.",
                    "execution_started": False,
                }
            else:
                # Reassess only the same canonical task. This may register a bounded
                # advisory follow-up; it never auto-executes the newly spawned agents.
                follow_up = {"status": "not_assessed", "spawned_agents": [], "rationale": ""}
                try:
                    from ai.gateway import get_llm_gateway
                    followup_prefix = "follow-" + hashlib.sha256(
                        f"{mission_id}:{agent_id}:{body.idempotency_prefix}".encode("utf-8")
                    ).hexdigest()[:20]
                    assessment = await assess_swarm_roster(
                        gateway=get_llm_gateway(),
                        workspace_id=workspace_id,
                        mission_id=mission_id,
                        idempotency_prefix=followup_prefix,
                        tasks=[{
                            "task_id": task_id,
                            "description": description,
                            "capability": capability,
                            "sector": str(task_payload.get("sector") or ""),
                            "status": str(task_row.get("status") or ""),
                            "depends_on": depends_on,
                            "success_criteria": criteria,
                            "impact_score": task_payload.get("impact_score"),
                            "mission_priority": task_payload.get("mission_priority"),
                        }],
                        adapter_catalogue=runtime.adapters.describe(),
                        existing_agents=snapshot.state_snapshot.get("agents", {}),
                    )
                    if assessment.candidates:
                        plan, snapshot = await runtime.spawn_swarm(
                            mission_id=mission_id,
                            workspace_id=workspace_id,
                            task_ids=[task_id],
                            candidates=assessment.candidates,
                            complexity_score=assessment.complexity_score,
                            idempotency_prefix=followup_prefix,
                            correlation_id=body.correlation_id,
                            director_id=_trusted_actor(request),
                        )
                        follow_up = {
                            "status": "spawned" if plan.selected else "no_capacity",
                            "complexity_score": assessment.complexity_score,
                            "rationale": assessment.rationale,
                            "spawned_agents": [item.agent_id for item in plan.selected],
                            "deferred_agents": [item.agent_id for item in plan.deferred],
                            "execution_started": False,
                        }
                    else:
                        follow_up = {
                            "status": "not_needed",
                            "complexity_score": assessment.complexity_score,
                            "rationale": assessment.rationale,
                            "spawned_agents": [],
                            "execution_started": False,
                        }
                except SwarmAssessmentUnavailable:
                    follow_up = {"status": "assessment_unavailable", "spawned_agents": [], "execution_started": False}
                except (SwarmAssessmentError, ValueError, LookupError, PermissionError) as exc:
                    log.warning("Director follow-up swarm was rejected: %s", str(exc)[:120])
                    follow_up = {"status": "rejected", "reason": str(exc)[:160], "spawned_agents": [], "execution_started": False}
                except Exception as exc:
                    log.warning("Director follow-up swarm assessment failed: %s", type(exc).__name__)
                    follow_up = {"status": "unavailable", "spawned_agents": [], "execution_started": False}

            return {
                "accepted": True,
                "mission_id": mission_id,
                "agent_id": agent_id,
                "agent": agent,
                "contribution_status": contribution.status,
                "follow_up": follow_up,
                "replayed": replayed,
                "execution_started": not replayed,
                "external_action_authority_granted": False,
                "canonical_task_state_changed": False,
                **(
                    {"prompt_composition": prompt_composition_trace}
                    if prompt_composition_trace
                    else {}
                ),
            }
        except HTTPException:
            raise
        except (MissionTaskNotReady, MissionRuntimeConflict, ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director advisory agent execution failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission advisory agent execution could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/tasks/{task_id}/recovery-review")
    async def review_mission_task_recovery(
        mission_id: str,
        task_id: str,
        body: MissionTaskRecoveryReviewBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        task = await _load_visible_task(task_id, request, mission_id=mission_id)
        _require_workspace_task_operator(task, request)
        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.review_task_recovery(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                operator_id=_trusted_actor(request),
                decision=body.decision,
                reason=body.reason,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
            )
            return {
                "accepted": True,
                "mission_id": mission_id,
                "task_id": task_id,
                "mission_version": snapshot.version,
                "decision": body.decision,
                "execution_authority_changed": False,
            }
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission recovery review failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission recovery review could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/tasks/{task_id}/reconcile")
    async def reconcile_mission_task_attempt(
        mission_id: str,
        task_id: str,
        body: MissionTaskReconciliationBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Inspect and journal exact-attempt reconciliation; never replay execution."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        task = await _load_visible_task(task_id, request, mission_id=mission_id)
        _require_workspace_task_operator(task, request)
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionTaskNotReady
        try:
            reconciliation = await runtime.reconcile_and_record_task_attempt(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                correlation_id=body.correlation_id,
            )
            result = reconciliation.result if isinstance(reconciliation.result, Mapping) else {}
            return {
                "accepted": True,
                "mission_id": mission_id,
                "task_id": task_id,
                "attempt_id": reconciliation.attempt_id,
                "engine_id": reconciliation.engine_id,
                "status": reconciliation.status,
                "authoritative": reconciliation.authoritative,
                "evidence_ref": reconciliation.evidence_ref,
                "result": {
                    "summary": str(result.get("summary") or "")[:5000],
                    "completed_at": str(result.get("completed_at") or "")[:64],
                },
                "execution_authority_changed": False,
            }
        except (MissionTaskNotReady, ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission attempt reconciliation failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission attempt reconciliation could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/tasks/{task_id}/execute")
    async def execute_mission_task(
        mission_id: str,
        task_id: str,
        body: MissionTaskExecuteBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        await _load_visible_task(task_id, request, mission_id=mission_id)
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionTaskNotReady
        try:
            contribution = await runtime.execute_approved_task(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                engine_id=body.engine_id,
                objective=body.objective,
                inputs=body.inputs,
                idempotency_prefix=body.idempotency_prefix,
                correlation_id=body.correlation_id,
                estimated_tokens=body.estimated_tokens,
                timeout_seconds=body.timeout_seconds,
                operator_id=_trusted_actor(request),
            )
            return {"accepted": True, "mission_id": mission_id, "task_id": task_id,
                    "engine_id": contribution.engine_id, "status": contribution.status,
                    "summary": contribution.summary, "confidence": contribution.confidence,
                    "evidence": list(contribution.evidence), "limitations": list(contribution.limitations)}
        except (MissionTaskNotReady, ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission task execution failed: %s", type(exc).__name__)
            raise HTTPException(503, "Native engine execution could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/tasks/{task_id}/verify")
    async def verify_mission_task(
        mission_id: str,
        task_id: str,
        body: MissionTaskVerificationBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Record operator evidence that a completed task met its criteria.

        Verification is a lifecycle transition only: it never invokes an engine,
        adapter, or capability handler. Mission completion is derived separately
        from persisted, verified task outcomes.
        """
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        actor_id = _trusted_actor(request, fallback="")
        if not actor_id:
            raise HTTPException(403, "A trusted signed operator identity is required for task verification")
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionRuntimeNotFound
        from .orchestration.state_machine import MissionTransitionRejected
        try:
            _, task_payload = await _get_workspace_mission_task(
                runtime, task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
            )
            current = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            current_task_status = (
                current.state_snapshot.get("task_status") or {}
            ).get(task_id)
            if task_payload.get("status") == "verified" or current_task_status == "verified":
                return {
                    "accepted": True,
                    "mission_id": mission_id,
                    "task_id": task_id,
                    "mission_version": current.version,
                    "mission_status": current.status,
                    "task_status": "verified",
                    "verification_recorded": False,
                    "replayed": True,
                    "verification_actor_id": (
                        _persisted_verification_attester(current.state_snapshot, task_id) or None
                    ),
                    **_persisted_verification_status(current.state_snapshot, task_id),
                    "execution_authority_changed": False,
                    "adapter_invoked": False,
                }
            if current.status in {"completed", "partial", "failed", "cancelled"}:
                raise HTTPException(409, "Mission is not accepting task verification")
            if getattr(director.store, "supabase", None) is not None:
                await _wp13_hydrate_task_evidence(
                    runtime,
                    workspace_id=workspace_id,
                    mission_id=mission_id,
                    task_id=task_id,
                    verification=body.verification,
                )
            snapshot = await runtime.verify_task(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                verification_ref=body.verification_ref,
                actor_id=actor_id,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
                auto_complete=body.auto_complete,
                verification=body.verification,
            )
            state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, Mapping) else {}
            task_status = (state.get("task_status") or {}).get(task_id)
            # The state machine rejects operator verification unless the committed
            # event's attested_by equals this trusted actor, so the caller identity
            # is the persisted attester when the snapshot does not carry it.
            verification_actor = (
                _persisted_verification_attester(snapshot.state_snapshot, task_id) or actor_id
            )
            return {
                "accepted": True,
                "mission_id": mission_id,
                "task_id": task_id,
                "mission_version": snapshot.version,
                "mission_status": snapshot.status,
                "task_status": task_status,
                "verification_recorded": True,
                "verification_actor_id": verification_actor,
                **_persisted_verification_status(snapshot.state_snapshot, task_id),
                "completion_derived": bool(body.auto_complete and snapshot.status == "completed"),
                "execution_authority_changed": False,
                "adapter_invoked": False,
            }
        except HTTPException:
            raise
        except MissionRuntimeNotFound as exc:
            raise HTTPException(404, "Mission not found") from exc
        except MissionTransitionRejected as exc:
            from fastapi.responses import JSONResponse

            return JSONResponse(
                status_code=409,
                content={
                    "accepted": False,
                    "mission_id": mission_id,
                    "task_id": task_id,
                    "task_status": "unverified",
                    "verification_recorded": False,
                    "verification_provenance": "unverified",
                    "verification_status": "blocked",
                    "verification_blocked": True,
                    "verification_reference_independently_validated": False,
                    "verification_error": str(exc)[:200],
                    "verification_configuration": _verification_configuration_status(runtime),
                    "execution_authority_changed": False,
                    "adapter_invoked": False,
                },
            )
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission task verification failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission task verification could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/tasks/{task_id}/handoff")
    async def request_mission_task_handoff(
        mission_id: str,
        task_id: str,
        body: MissionTaskHandoffBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Record an operator-mediated request to transfer task ownership.

        The authenticated workspace operator is the journal actor. The source
        engine is derived from the persisted assignment, and the recipient is
        validated against the registered adapter. This route does not represent
        independent engine authentication and never invokes an adapter/action.
        Acceptance requires another operator action and fresh task approval.
        """
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        task = await _load_visible_task(task_id, request, mission_id=mission_id)
        _require_workspace_task_operator(task, request)
        operator_id = _trusted_actor(request, fallback="")
        if not operator_id:
            raise HTTPException(403, "Authenticated human operator identity is required")
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionRuntimeNotFound
        from .orchestration.state_machine import MissionRuntimeConflict, MissionTransitionRejected
        try:
            current = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            assignment = (
                current.state_snapshot.get("task_assignments") or {}
            ).get(task_id) or {}
            actor_engine_id = str(assignment.get("engine_id") or "")
            if not actor_engine_id:
                raise HTTPException(409, "Mission task has no assigned source engine")
            snapshot = await runtime.request_handoff(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                operator_id=operator_id,
                actor_engine_id=actor_engine_id,
                to_engine_id=body.to_engine_id,
                reason=body.reason,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
            )
            state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, dict) else {}
            pending = (state.get("pending_handoffs") or {}).get(task_id)
            return {
                "accepted": True,
                "mission_id": mission_id,
                "task_id": task_id,
                "mission_version": snapshot.version,
                "mission_status": snapshot.status,
                "from_engine": actor_engine_id,
                "to_engine": body.to_engine_id,
                "requested_by": operator_id,
                "pending_handoff": pending or None,
                "handoff_accepted": False,
                "execution_authority_changed": False,
                "adapter_invoked": False,
            }
        except HTTPException:
            raise
        except MissionRuntimeNotFound as exc:
            raise HTTPException(404, "Mission not found") from exc
        except MissionRuntimeConflict as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except (MissionTransitionRejected, ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission task handoff request failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission task handoff could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/tasks/{task_id}/handoff/accept")
    async def accept_mission_task_handoff(
        mission_id: str,
        task_id: str,
        body: MissionTaskHandoffAcceptanceBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Record operator acceptance of a pending engine ownership transfer.

        The recipient is derived from the pending handoff, not from request
        input. The authenticated workspace operator is the journal actor;
        the recipient engine is recorded separately, not authenticated as
        an independent caller. Ownership changes only after this operator
        action, and the task returns to ``approval_required``.
        """
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        task = await _load_visible_task(task_id, request, mission_id=mission_id)
        _require_workspace_task_operator(task, request)
        operator_id = _trusted_actor(request, fallback="")
        if not operator_id:
            raise HTTPException(403, "Authenticated human operator identity is required")
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionRuntimeNotFound
        from .orchestration.state_machine import MissionRuntimeConflict, MissionTransitionRejected
        try:
            current = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            pending = (
                current.state_snapshot.get("pending_handoffs") or {}
            ).get(task_id)
            recipient_engine_id = str(pending or "").strip()
            if not recipient_engine_id:
                # Acceptance may have committed while the response was lost.
                # Recover the recipient from the exact durable event identified
                # by this idempotency key, then let the runtime verify replay
                # identity. Never infer a recipient from the caller.
                find_event = getattr(getattr(runtime, "store", None), "find_event", None)
                prior_acceptance = None
                if callable(find_event):
                    prior_acceptance = await find_event(
                        mission_id=mission_id,
                        scope_type="workspace",
                        workspace_id=workspace_id,
                        idempotency_key=body.idempotency_key,
                        event_type="task.handoff.accepted",
                        task_id=task_id,
                    )
                recipient_engine_id = str(
                    (prior_acceptance or {}).get("recipient_id")
                    or ((prior_acceptance or {}).get("payload") or {}).get("engine_id")
                    or ""
                ).strip()
                if not recipient_engine_id:
                    raise HTTPException(409, "No pending handoff or matching prior acceptance exists")
            snapshot = await runtime.accept_handoff(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                operator_id=operator_id,
                actor_engine_id=recipient_engine_id,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
            )
            state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, dict) else {}
            return {
                "accepted": True,
                "mission_id": mission_id,
                "task_id": task_id,
                "mission_version": snapshot.version,
                "mission_status": snapshot.status,
                "to_engine": recipient_engine_id,
                "accepted_by": operator_id,
                "task_status": (state.get("task_status") or {}).get(task_id),
                "handoff_accepted": True,
                "execution_authority_changed": False,
                "adapter_invoked": False,
            }
        except HTTPException:
            raise
        except MissionRuntimeNotFound as exc:
            raise HTTPException(404, "Mission not found") from exc
        except MissionRuntimeConflict as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except (MissionTransitionRejected, ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission task handoff acceptance failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission task handoff acceptance could not be confirmed") from exc


    @app.get("/missions/{mission_id}/orchestration/tasks/{task_id}/evidence")
    async def get_mission_task_evidence(
        mission_id: str,
        task_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return canonical task evidence plus indexed advisory swarm contributions."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionRuntimeNotFound
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            if task_id not in set(snapshot.task_ids):
                raise HTTPException(404, "Mission task not found")
            task_row, task_payload = await _get_workspace_mission_task(
                runtime, task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
            )
            state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, dict) else {}
            task_results = state.get("task_results")
            task_result = (
                task_results.get(task_id)
                if isinstance(task_results, dict) and isinstance(task_results.get(task_id), dict)
                else {}
            )
            return {
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "mission_version": snapshot.version,
                "task_id": task_id,
                "task_status": task_row.get("status"),
                "task_capability": task_payload.get("capability"),
                "task_result": task_result,
                "agent_contributions": list(task_result.get("agent_contributions") or []),
                "read_only": True,
                "execution_authority_granted": False,
            }
        except HTTPException:
            raise
        except MissionRuntimeNotFound as exc:
            raise HTTPException(404, "Mission not found") from exc
        except Exception as exc:
            log.warning("Director mission task evidence read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission task evidence is temporarily unavailable") from exc

    @app.get("/missions/{mission_id}/orchestration/verification-configuration")
    async def get_mission_verification_configuration(
        mission_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Report the current trust boundary without exposing key material.

        Independent verification stays blocked until a trusted canonical
        workspace/mission/task-scoped evidence source is connected. Request
        supplied evidence is never trusted as that source.
        """
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionRuntimeNotFound

        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            await _wp13_hydrate_mission_evidence(
                runtime, workspace_id=workspace_id, mission_id=mission_id
            )
            return {
                "mission_id": mission_id,
                "workspace_id": workspace_id,
                "mission_version": snapshot.version,
                **_verification_configuration_status(runtime),
                "read_only": True,
                "execution_authority_granted": False,
            }
        except HTTPException:
            raise
        except MissionRuntimeNotFound as exc:
            raise HTTPException(404, "Mission not found") from exc
        except Exception as exc:
            log.warning(
                "Director verification configuration read failed: %s",
                type(exc).__name__,
            )
            raise HTTPException(
                503, "Verification configuration is temporarily unavailable"
            ) from exc

    def _wp13_store(runtime):
        from .organisational_intelligence_persistence import MissionEventOrganisationalIntelligenceStore
        return MissionEventOrganisationalIntelligenceStore(
            runtime.store,
            evidence_registry=getattr(runtime, "evidence_registry", None),
        )

    def _wp13_tenant_id(request, workspace_id: str) -> str:
        context = getattr(request.state, "request_context", None)
        tenant_id = str(getattr(context, "tenant_id", "") or workspace_id).strip()
        if not tenant_id:
            raise HTTPException(403, "A trusted tenant identity is required")
        return tenant_id

    def _wp13_require_trusted_source(runtime):
        status = _verification_configuration_status(runtime)
        if status.get("verification_blocked"):
            raise HTTPException(
                503,
                detail={
                    "error": "wp13_trusted_evidence_source_unavailable",
                    "verification_configuration": status,
                    "execution_authority_granted": False,
                },
            )

    async def _wp13_hydrate_task_evidence(
        runtime, *, workspace_id: str, mission_id: str, task_id: str,
        verification=None,
    ):
        """Load only producer-signed canonical evidence for this exact task."""
        runtime.trusted_evidence_source_connected = False
        supabase = getattr(director.store, "supabase", None)
        if supabase is None:
            return None
        try:
            from core.event_provenance_runtime import build_durable_event_provenance_verifier
            from .wp13_evidence_source import FacebookMissionTaskEvidenceSource
            verifier = build_durable_event_provenance_verifier()
            if verifier is None:
                return None
            source = FacebookMissionTaskEvidenceSource(supabase, verifier)
            result = await source.hydrate(
                runtime,
                registry=runtime.evidence_registry,
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
                verification=verification,
            )
            runtime.trusted_evidence_source_connected = result.connected
            return result
        except Exception as exc:
            log.warning("Director WP13 canonical evidence hydration failed: %s", type(exc).__name__)
            return None

    async def _wp13_hydrate_mission_evidence(runtime, *, workspace_id: str, mission_id: str):
        snapshot = await runtime.load_snapshot(
            mission_id=mission_id, workspace_id=workspace_id
        )
        state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, Mapping) else {}
        task_results = state.get("task_results")
        task_ids = set(task_results.keys()) if isinstance(task_results, Mapping) else set()
        for item in state.get("evidence_refs") or ():
            if isinstance(item, Mapping) and item.get("task_id"):
                task_ids.add(str(item["task_id"]))
        connected = False
        for task_id in sorted(task_ids):
            result = await _wp13_hydrate_task_evidence(
                runtime,
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
            )
            connected = connected or bool(result and result.connected)
        runtime.trusted_evidence_source_connected = connected
        return snapshot

    def _wp13_require_content_bound_evidence(
        runtime, *, evidence_refs, workspace_id: str, mission_id: str,
        task_id: str, expected_content_hash: str,
    ):
        registry = getattr(runtime, "evidence_registry", None)
        if registry is None:
            raise HTTPException(503, "Trusted evidence registry is unavailable")
        try:
            verified = registry.validate_refs(
                tuple(evidence_refs),
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
            )
        except Exception as exc:
            raise HTTPException(409, "Evidence references are not independently verified") from exc
        expected_refs = set(str(item) for item in evidence_refs)
        required_hashes = {
            expected_content_hash,
            *(item.content_hash for item in verified.evidence),
        }
        bound = any(
            required_hashes.issubset(set(item.checked_evidence_hashes))
            and expected_refs.issubset(set(item.evidence_refs))
            for item in verified.verifications
        )
        if not bound:
            raise HTTPException(
                409,
                "The independent verifier signature does not bind the exact memory or outcome content",
            )

    async def _wp13_assert_mission_scope(runtime, *, mission_id: str, workspace_id: str):
        try:
            await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        except Exception as exc:
            from .orchestration.runtime import MissionRuntimeNotFound
            if isinstance(exc, MissionRuntimeNotFound):
                raise HTTPException(404, "Mission not found") from exc
            raise HTTPException(503, "Mission scope could not be verified") from exc

    @app.post("/missions/{mission_id}/organisational-memory")
    async def write_organisational_memory(
        mission_id: str,
        body: OrganisationalMemoryBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Record advisory memory only after canonical evidence is independently verified."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        hydration = await _wp13_hydrate_task_evidence(
            runtime, workspace_id=workspace_id, mission_id=mission_id, task_id=body.task_id
        )
        if hydration is None or not hydration.connected:
            raise HTTPException(503, "Trusted canonical task evidence source is unavailable")
        _wp13_require_trusted_source(runtime)
        from .organisational_intelligence import build_memory_record
        try:
            expected_hash = "sha256:" + hashlib.sha256(body.content.encode("utf-8")).hexdigest()
            _wp13_require_content_bound_evidence(
                runtime,
                evidence_refs=body.evidence_refs,
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=body.task_id,
                expected_content_hash=expected_hash,
            )
            record = build_memory_record(
                record_id=body.record_id,
                tenant_id=_wp13_tenant_id(request, workspace_id),
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=body.task_id,
                kind=body.kind,
                content=body.content,
                evidence_refs=tuple(body.evidence_refs),
                verified=True,
                supersedes=body.supersedes,
            )
            stored = await _wp13_store(runtime).write_memory(record)
            return {
                "accepted": True,
                "record": stored.to_dict(),
                "advisory": True,
                "execution_authority_granted": False,
            }
        except HTTPException:
            raise
        except PermissionError as exc:
            raise HTTPException(403, "Organisational memory access denied") from exc
        except (ValueError, LookupError) as exc:
            raise HTTPException(409, str(exc)[:240]) from exc
        except Exception as exc:
            log.warning("Director WP13 memory write failed: %s", type(exc).__name__)
            raise HTTPException(503, "Organisational memory could not be persisted") from exc

    @app.get("/missions/{mission_id}/organisational-memory")
    async def list_organisational_memory(
        mission_id: str,
        request: Request,
        kind: Optional[str] = None,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """List evidence-backed memory for the authenticated workspace and mission."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        runtime = _get_mission_runtime()
        await _wp13_assert_mission_scope(runtime, mission_id=mission_id, workspace_id=workspace_id)
        await _wp13_hydrate_mission_evidence(runtime, workspace_id=workspace_id, mission_id=mission_id)
        _wp13_require_trusted_source(runtime)
        if kind is not None and kind not in {"context", "goal", "knowledge", "outcome"}:
            raise HTTPException(422, "Invalid organisational memory kind")
        try:
            records = await _wp13_store(runtime).query_memory(
                tenant_id=_wp13_tenant_id(request, workspace_id),
                workspace_id=workspace_id,
                kind=kind,
            )
            scoped = tuple(item for item in records if item.mission_id == mission_id)
            return {
                "workspace_id": workspace_id,
                "mission_id": mission_id,
                "records": [item.to_dict() for item in scoped],
                "count": len(scoped),
                "advisory": True,
                "execution_authority_granted": False,
            }
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Director WP13 memory read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Organisational memory is temporarily unavailable") from exc

    @app.get("/missions/{mission_id}/organisational-memory/{record_id}")
    async def get_organisational_memory(
        mission_id: str,
        record_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        runtime = _get_mission_runtime()
        await _wp13_assert_mission_scope(runtime, mission_id=mission_id, workspace_id=workspace_id)
        await _wp13_hydrate_mission_evidence(runtime, workspace_id=workspace_id, mission_id=mission_id)
        _wp13_require_trusted_source(runtime)
        try:
            record = await _wp13_store(runtime).read_memory(
                record_id=record_id,
                tenant_id=_wp13_tenant_id(request, workspace_id),
                workspace_id=workspace_id,
            )
            if record.mission_id != mission_id:
                raise HTTPException(404, "Organisational memory record not found")
            return {
                "record": record.to_dict(),
                "advisory": True,
                "execution_authority_granted": False,
            }
        except HTTPException:
            raise
        except LookupError as exc:
            raise HTTPException(404, "Organisational memory record not found") from exc
        except PermissionError as exc:
            raise HTTPException(403, "Organisational memory access denied") from exc
        except Exception as exc:
            log.warning("Director WP13 memory detail read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Organisational memory is temporarily unavailable") from exc

    @app.post("/missions/{mission_id}/organisational-goals")
    async def record_organisational_goal(
        mission_id: str,
        body: OrganisationalGoalOutcomeBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Record a measured goal outcome only when task-scoped evidence is trusted."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        hydration = await _wp13_hydrate_task_evidence(
            runtime, workspace_id=workspace_id, mission_id=mission_id, task_id=body.task_id
        )
        if hydration is None or not hydration.connected:
            raise HTTPException(503, "Trusted canonical task evidence source is unavailable")
        _wp13_require_trusted_source(runtime)
        from .organisational_intelligence import GoalOutcome
        try:
            canonical_outcome = json.dumps(
                {
                    "goal_id": body.goal_id,
                    "workspace_id": workspace_id,
                    "mission_id": mission_id,
                    "task_id": body.task_id,
                    "metric": body.metric,
                    "target": body.target,
                    "actual": body.actual,
                    "achieved": body.actual >= body.target,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            expected_hash = "sha256:" + hashlib.sha256(
                canonical_outcome.encode("utf-8")
            ).hexdigest()
            _wp13_require_content_bound_evidence(
                runtime,
                evidence_refs=body.evidence_refs,
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=body.task_id,
                expected_content_hash=expected_hash,
            )
            outcome = GoalOutcome(
                goal_id=body.goal_id,
                tenant_id=_wp13_tenant_id(request, workspace_id),
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=body.task_id,
                metric=body.metric,
                target=body.target,
                actual=body.actual,
                evidence_refs=tuple(body.evidence_refs),
                verified=True,
            )
            stored = await _wp13_store(runtime).record_goal(outcome)
            return {
                "accepted": True,
                "outcome": stored.to_dict(),
                "advisory": True,
                "execution_authority_granted": False,
            }
        except HTTPException:
            raise
        except PermissionError as exc:
            raise HTTPException(403, "Organisational goal outcome access denied") from exc
        except (ValueError, LookupError) as exc:
            raise HTTPException(409, str(exc)[:240]) from exc
        except Exception as exc:
            log.warning("Director WP13 goal write failed: %s", type(exc).__name__)
            raise HTTPException(503, "Organisational goal outcome could not be persisted") from exc

    @app.get("/missions/{mission_id}/organisational-goals")
    async def list_organisational_goals(
        mission_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        runtime = _get_mission_runtime()
        await _wp13_assert_mission_scope(runtime, mission_id=mission_id, workspace_id=workspace_id)
        await _wp13_hydrate_mission_evidence(runtime, workspace_id=workspace_id, mission_id=mission_id)
        _wp13_require_trusted_source(runtime)
        try:
            outcomes = await _wp13_store(runtime).list_goals(
                tenant_id=_wp13_tenant_id(request, workspace_id),
                workspace_id=workspace_id,
            )
            scoped = tuple(item for item in outcomes if item.mission_id == mission_id)
            return {
                "workspace_id": workspace_id,
                "mission_id": mission_id,
                "outcomes": [item.to_dict() for item in scoped],
                "count": len(scoped),
                "advisory": True,
                "execution_authority_granted": False,
            }
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("Director WP13 goal read failed: %s", type(exc).__name__)
            raise HTTPException(503, "Organisational goal outcomes are temporarily unavailable") from exc

    @app.post("/missions/{mission_id}/orchestration/tasks/{task_id}/promote-advisory")
    async def promote_advisory_task_evidence(
        mission_id: str,
        task_id: str,
        body: MissionAdvisoryPromotionBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Verify a read-only task from a trusted independent advisory review.

        This never invokes an adapter or grants execution authority. It fails
        closed unless the capability is classified read_only and the supplied
        verification record was issued by a trusted verifier.
        """
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        actor_id = _trusted_actor(request, fallback="")
        if not actor_id:
            raise HTTPException(403, "A trusted signed operator identity is required for advisory verification")
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionRuntimeNotFound
        from .orchestration.state_machine import MissionTransitionRejected
        try:
            _, task_payload = await _get_workspace_mission_task(
                runtime, task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
            )
            current = await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
            current_task_status = (
                current.state_snapshot.get("task_status") or {}
            ).get(task_id)
            if task_payload.get("status") == "verified" or current_task_status == "verified":
                task_result = (
                    (current.state_snapshot.get("task_results") or {}).get(task_id) or {}
                )
                return {
                    "accepted": True,
                    "mission_id": mission_id,
                    "task_id": task_id,
                    "mission_version": current.version,
                    "mission_status": current.status,
                    "task_status": "verified",
                    "verification_recorded": False,
                    "replayed": True,
                    "verification_actor_id": (
                        _persisted_verification_attester(
                            current.state_snapshot, task_id
                        )
                        or None
                    ),
                    **_persisted_verification_status(
                        current.state_snapshot, task_id
                    ),
                    "advisory": True,
                    "authority": "none",
                    "execution_authority_changed": False,
                    "adapter_invoked": False,
                    "task_result": task_result,
                }
            if current.status in {"completed", "partial", "failed", "cancelled"}:
                raise HTTPException(409, "Mission is not accepting advisory verification")
            if getattr(director.store, "supabase", None) is not None:
                await _wp13_hydrate_task_evidence(
                    runtime,
                    workspace_id=workspace_id,
                    mission_id=mission_id,
                    task_id=task_id,
                    verification=body.verification,
                )
            snapshot = await runtime.promote_advisory_task(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                agent_id=body.agent_id,
                verification_ref=body.verification_ref,
                actor_id=actor_id,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
                auto_complete=body.auto_complete,
                verification=body.verification,
            )
            task_status = (snapshot.state_snapshot.get("task_status") or {}).get(task_id)
            task_result = (snapshot.state_snapshot.get("task_results") or {}).get(task_id) or {}
            return {
                "accepted": True,
                "mission_id": mission_id,
                "task_id": task_id,
                "mission_version": snapshot.version,
                "mission_status": snapshot.status,
                "task_status": task_status,
                "verification_recorded": True,
                "verification_actor_id": (
                    _persisted_verification_attester(snapshot.state_snapshot, task_id) or actor_id
                ),
                **_persisted_verification_status(snapshot.state_snapshot, task_id),
                "advisory": True,
                "authority": "none",
                "completion_derived": bool(body.auto_complete and snapshot.status == "completed"),
                "execution_authority_changed": False,
                "adapter_invoked": False,
                "task_result": task_result,
            }
        except HTTPException:
            raise
        except MissionRuntimeNotFound as exc:
            raise HTTPException(404, "Mission not found") from exc
        except MissionTransitionRejected as exc:
            from fastapi.responses import JSONResponse

            return JSONResponse(
                status_code=409,
                content={
                    "accepted": False,
                    "mission_id": mission_id,
                    "task_id": task_id,
                    "task_status": "unverified",
                    "verification_recorded": False,
                    "verification_provenance": "unverified",
                    "verification_status": "blocked",
                    "verification_blocked": True,
                    "verification_reference_independently_validated": False,
                    "verification_error": str(exc)[:200],
                    "verification_configuration": _verification_configuration_status(runtime),
                    "advisory": True,
                    "authority": "none",
                    "execution_authority_changed": False,
                    "adapter_invoked": False,
                },
            )
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director advisory task promotion failed: %s", type(exc).__name__)
            raise HTTPException(503, "Advisory task verification could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/complete")
    async def complete_workspace_mission(
        mission_id: str,
        body: MissionCompletionBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Derive mission completion from persisted, verified task outcomes.

        The state machine rejects completion unless every mission task is
        verified and no collaboration, handoff, question, or agent is active.
        This route never executes an engine or external action.
        """
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionRuntimeNotFound
        from .orchestration.state_machine import MissionTransitionRejected
        try:
            current = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            if current.status == "completed":
                return {
                    "accepted": True,
                    "mission_id": mission_id,
                    "mission_version": current.version,
                    "mission_status": "completed",
                    "completion_derived": False,
                    "replayed": True,
                    "execution_authority_changed": False,
                    "adapter_invoked": False,
                }
            if current.status in {"partial", "failed", "cancelled"}:
                raise HTTPException(409, "Mission is already terminal and cannot be completed")
            snapshot = await runtime.complete_mission(
                mission_id=mission_id,
                workspace_id=workspace_id,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
            )
            state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, dict) else {}
            task_status = dict(state.get("task_status") or {})
            return {
                "accepted": True,
                "mission_id": mission_id,
                "mission_version": snapshot.version,
                "mission_status": snapshot.status,
                "completion_derived": snapshot.status == "completed",
                "health_gate_required": True,
                "verified_task_count": sum(
                    1 for value in task_status.values() if value == "verified"
                ),
                "task_count": len(snapshot.task_ids),
                "replayed": False,
                "execution_authority_changed": False,
                "adapter_invoked": False,
            }
        except HTTPException:
            raise
        except MissionRuntimeNotFound as exc:
            raise HTTPException(404, "Mission not found") from exc
        except MissionTransitionRejected as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission completion failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission completion could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/messages")
    async def ask_mission_engine(
        mission_id: str,
        body: MissionEngineMessageBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        try:
            task = await _load_canonical_workspace_task(
                runtime, task_id=body.task_id, workspace_id=workspace_id, mission_id=mission_id
            )
            _require_workspace_task_operator(task, request)
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            assignment = (snapshot.state_snapshot.get("task_assignments") or {}).get(body.task_id) or {}
            actor_engine_id = str(assignment.get("engine_id") or "")
            if not actor_engine_id:
                raise HTTPException(409, "Mission task has no assigned source engine")
            updated = await runtime.ask_engine(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=body.task_id,
                actor_engine_id=actor_engine_id,
                recipient_engine_id=body.recipient_engine_id,
                question=body.question,
                message_id=body.message_id,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
                round_number=body.round_number,
                context=body.context,
                recipient_capability=body.recipient_capability,
                recipient_inputs=body.recipient_inputs,
            )
            updated_state = getattr(updated, "state_snapshot", {}) or {}
            return {"accepted": True, "mission_id": mission_id, "task_id": body.task_id,
                    "message_id": body.message_id, "from_engine": actor_engine_id,
                    "to_engine": body.recipient_engine_id, "round_number": body.round_number,
                    "mission_version": updated.version,
                    "status": (
                        "pending_response"
                        if body.message_id in (updated_state.get("pending_questions") or {})
                        else "already_recorded"
                    )}
        except HTTPException:
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director engine question failed: %s", type(exc).__name__)
            raise HTTPException(503, "Engine question could not be durably recorded") from exc

    @app.post("/missions/{mission_id}/orchestration/messages/{message_id}/answer")
    async def answer_mission_engine(
        mission_id: str,
        message_id: str,
        body: MissionEngineAnswerBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            pending = (snapshot.state_snapshot.get("pending_questions") or {}).get(message_id)
            task_id = str((pending or {}).get("task_id") or "")
            if not task_id:
                question_event = await runtime.store.find_event_by_message_id(
                    mission_id=mission_id,
                    scope_type="workspace",
                    workspace_id=workspace_id,
                    event_type="engine.question.asked",
                    message_id=message_id,
                )
                task_id = str((question_event or {}).get("task_id") or "")
            if not task_id:
                raise HTTPException(404, "Pending engine question not found")
            if hasattr(runtime.store, "get_workspace_task"):
                task = await _load_canonical_workspace_task(
                    runtime, task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
                )
            else:
                task = await _load_visible_task(task_id, request, mission_id=mission_id)
            _require_workspace_task_operator(task, request)
            contribution = await runtime.answer_engine_question(
                mission_id=mission_id,
                workspace_id=workspace_id,
                question_message_id=message_id,
                answer_message_id=body.answer_message_id,
                correlation_id=body.correlation_id,
                idempotency_prefix=body.idempotency_prefix,
            )
            return {"accepted": True, "mission_id": mission_id, "task_id": task_id,
                    "message_id": body.answer_message_id, "in_reply_to": message_id,
                    "engine_id": contribution.engine_id, "status": contribution.status,
                    "summary": contribution.summary, "confidence": contribution.confidence,
                    "evidence": list(contribution.evidence), "limitations": list(contribution.limitations),
                    "replayed": bool(getattr(contribution, "source_metadata", {}).get("replayed"))}
        except HTTPException:
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director engine answer failed: %s", type(exc).__name__)
            raise HTTPException(503, "Engine response could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/messages/{message_id}/reconcile")
    async def reconcile_mission_engine_question(
        mission_id: str,
        message_id: str,
        body: MissionEngineQuestionReconciliationBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Resolve one uncertain engine question without dispatching any engine."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionTaskNotReady
        from .orchestration.state_machine import MissionRuntimeConflict
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            pending = (snapshot.state_snapshot.get("pending_questions") or {}).get(message_id)
            task_id = str((pending or {}).get("task_id") or "")
            if not task_id:
                question_event = await runtime.store.find_event_by_message_id(
                    mission_id=mission_id,
                    scope_type="workspace",
                    workspace_id=workspace_id,
                    event_type="engine.question.asked",
                    message_id=message_id,
                )
                task_id = str((question_event or {}).get("task_id") or "")
            if not task_id:
                raise HTTPException(404, "Engine question not found")
            task = await _load_visible_task(task_id, request, mission_id=mission_id)
            _require_workspace_task_operator(task, request)
            updated = await runtime.reconcile_engine_question(
                mission_id=mission_id,
                workspace_id=workspace_id,
                question_message_id=message_id,
                resolution=body.resolution,
                operator_id=_trusted_actor(request),
                reason=body.reason,
                answer=body.answer,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
            )
            return {
                "accepted": True,
                "mission_id": mission_id,
                "task_id": task_id,
                "question_message_id": message_id,
                "resolution": body.resolution,
                "mission_version": updated.version,
                "execution_authority_changed": False,
                "engine_dispatched": False,
            }
        except HTTPException:
            raise
        except (MissionTaskNotReady, MissionRuntimeConflict, ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director engine question reconciliation failed: %s", type(exc).__name__)
            raise HTTPException(503, "Engine question reconciliation could not be confirmed") from exc

    @app.post("/missions/{mission_id}/orchestration/tasks/{task_id}/challenges")
    async def raise_mission_challenge(
        mission_id: str,
        task_id: str,
        body: MissionChallengeBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Record a challenge with the authenticated human operator as its attestor."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        task = await _load_visible_task(task_id, request, mission_id=mission_id)
        _require_workspace_task_operator(task, request)
        actor_id = _trusted_actor(request, fallback="")
        if not actor_id:
            raise HTTPException(403, "A trusted human operator identity is required to record a challenge")
        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            assignment = (snapshot.state_snapshot.get("task_assignments") or {}).get(task_id) or {}
            if not assignment.get("engine_id"):
                raise HTTPException(409, "Mission task has no assigned source engine")
            updated = await runtime.raise_challenge(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                actor_type="operator",
                actor_id=actor_id,
                challenge_id=body.challenge_id,
                claim_id=body.claim_id,
                challenge=body.challenge,
                evidence_refs=body.evidence_refs,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
                round_number=body.round_number,
            )
            return {
                "accepted": True,
                "mission_id": mission_id,
                "task_id": task_id,
                "challenge_id": body.challenge_id,
                "claim_id": body.claim_id,
                "challenger_engine": None,
                "challenger_actor_id": actor_id,
                "challenger_actor_type": "operator",
                "mission_version": updated.version,
                "authority": "none",
                "execution_authority_changed": False,
                "adapter_invoked": False,
            }
        except HTTPException:
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission challenge failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission challenge could not be durably recorded") from exc

    @app.post("/missions/{mission_id}/orchestration/disagreements")
    async def detect_mission_disagreement(
        mission_id: str,
        body: MissionDisagreementBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Record a structured disagreement attested by the authenticated operator."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        if body.task_id:
            task = await _load_visible_task(body.task_id, request, mission_id=mission_id)
            _require_workspace_task_operator(task, request)
        actor_id = _trusted_actor(request, fallback="")
        if not actor_id:
            raise HTTPException(403, "A trusted human operator identity is required to record a disagreement")
        runtime = _get_mission_runtime()
        try:
            updated = await runtime.detect_disagreement(
                mission_id=mission_id,
                workspace_id=workspace_id,
                disagreement_id=body.disagreement_id,
                summary=body.summary,
                claim_ids=body.claim_ids,
                positions={
                    engine_id: {
                        "position": position.position,
                        "evidence_refs": position.evidence_refs,
                    }
                    for engine_id, position in body.positions.items()
                },
                evidence_refs=body.evidence_refs,
                actor_id=actor_id,
                actor_type="operator",
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
                task_id=body.task_id,
                round_number=body.round_number,
            )
            return {
                "accepted": True,
                "mission_id": mission_id,
                "task_id": body.task_id,
                "disagreement_id": body.disagreement_id,
                "detected_by": actor_id,
                "detected_by_type": "operator",
                "mission_version": updated.version,
                "authority": "none",
                "execution_authority_changed": False,
                "adapter_invoked": False,
            }
        except HTTPException:
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission disagreement failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission disagreement could not be durably recorded") from exc

    @app.post("/missions/{mission_id}/orchestration/disagreements/{disagreement_id}/resolve")
    async def resolve_mission_disagreement(
        mission_id: str,
        disagreement_id: str,
        body: MissionDisagreementResolutionBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Resolve an open disagreement as a trusted operator/director."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        actor_id = _trusted_actor(request, fallback="")
        if not actor_id:
            raise HTTPException(403, "A trusted operator identity is required to resolve a disagreement")
        runtime = _get_mission_runtime()
        try:
            updated = await runtime.resolve_disagreement(
                mission_id=mission_id,
                workspace_id=workspace_id,
                disagreement_id=disagreement_id,
                resolution=body.resolution,
                actor_id=actor_id,
                actor_type="operator",
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
            )
            return {
                "accepted": True,
                "mission_id": mission_id,
                "disagreement_id": disagreement_id,
                "mission_version": updated.version,
                "resolution_provenance": "operator_or_director_attested",
                "authority": "none",
                "execution_authority_changed": False,
                "adapter_invoked": False,
            }
        except HTTPException:
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director mission disagreement resolution failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission disagreement resolution could not be confirmed") from exc

    @app.get("/missions/{mission_id}/orchestration/collaboration")
    async def get_mission_collaboration(
        mission_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return the read-only collaboration ledger for one mission."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        runtime = _get_mission_runtime()
        from .orchestration.runtime import MissionRuntimeNotFound
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
            return {
                "mission_id": mission_id,
                "mission_version": snapshot.version,
                "mission_status": snapshot.status,
                "mission_phase": snapshot.phase,
                "collaboration": summarize_collaboration(snapshot.state_snapshot),
            }
        except MissionRuntimeNotFound as exc:
            raise HTTPException(404, "Mission not found") from exc
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director collaboration projection failed: %s", type(exc).__name__)
            raise HTTPException(503, "Mission collaboration projection is temporarily unavailable") from exc

    # ── Core ─────────────────────────────────────────────────────────

    @app.get("/health")
    async def health_check():
        return {
            "status": "healthy" if director.running else "stopped",
            "version": director.VERSION,
        }

    @app.get("/status")
    async def get_status(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return director.status()

    @app.get("/platform/cognition/authority")
    async def get_platform_cognition_authority(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return platform-wide cognition authority state for operators."""
        await _require_auth(request, credentials)
        _require_platform_scope(request)
        return director.cognition_authority_state()

    @app.post("/platform/cognition/assessment")
    async def run_platform_cognition_assessment(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Run one governed, advisory-only platform cognition assessment."""
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        try:
            return await director.assess_cognition(
                actor=_trusted_actor(request, fallback="platform-operator"),
            )
        except RuntimeError as exc:
            if str(exc) == "cognition_assessment_rate_limited":
                raise HTTPException(
                    status_code=429,
                    detail="A cognition assessment was run recently; retry after 10 seconds",
                    headers={"Retry-After": "10"},
                ) from exc
            log.warning("Director cognition assessment unavailable: %s", str(exc)[:200])
            raise HTTPException(503, "Director cognition assessment is unavailable") from exc
        except Exception as exc:
            log.exception("Director cognition assessment failed")
            raise HTTPException(503, "Director cognition assessment failed") from exc

    @app.post("/workspace/cognition/assessment")
    async def run_workspace_cognition_assessment(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Run an advisory-only cognition assessment for the authenticated workspace."""
        await _require_auth(request, credentials, write=True)
        workspace_id = _workspace_id(request)
        context = getattr(request.state, "request_context", None)
        if not workspace_id or context is None:
            raise HTTPException(403, "A trusted workspace identity is required")
        try:
            return await director.assess_workspace_cognition(
                workspace_id=workspace_id,
                actor=_trusted_actor(request, fallback="workspace-operator"),
            )
        except ValueError as exc:
            raise HTTPException(403, str(exc)) from exc
        except RuntimeError as exc:
            if str(exc) == "workspace_cognition_assessment_rate_limited":
                raise HTTPException(
                    429,
                    "A workspace cognition assessment was run recently; retry after 10 seconds",
                    headers={"Retry-After": "10"},
                ) from exc
            log.warning("Workspace cognition assessment unavailable: %s", str(exc)[:200])
            raise HTTPException(503, "Workspace cognition assessment is unavailable") from exc
        except Exception as exc:
            log.exception("Workspace cognition assessment failed")
            raise HTTPException(503, "Workspace cognition assessment failed") from exc

    @app.post("/platform/cognition/authority/mode")
    async def set_platform_cognition_authority_mode(
        body: CognitionAuthorityModeBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Change the platform-wide cognition mode with an audit reason."""
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        try:
            change = await director.set_cognition_mode(
                body.mode,
                reason=body.reason,
                actor=_trusted_actor(request, fallback="platform-operator"),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            log.warning("Director cognition mode change could not be persisted: %s", str(exc)[:200])
            raise HTTPException(503, str(exc)[:200]) from exc
        return {
            **director.cognition_authority_state(),
            "change": change,
        }

    @app.get("/organism/state")
    async def get_organism_state(
        request: Request,
        max_age_seconds: int = 300,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Expose current observations with explicit provenance and freshness."""
        await _require_auth(request, credentials)
        if max_age_seconds < 1 or max_age_seconds > 86400:
            raise HTTPException(400, "max_age_seconds must be between 1 and 86400")
        return director.organism_state(max_age_seconds=max_age_seconds)

    @app.get("/engineering-awareness")
    async def get_engineering_awareness(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return a read-only, evidence-labelled snapshot of KDO engineering changes."""
        await _require_auth(request, credentials)
        context = getattr(request.state, "request_context", None)
        if context is not None and not getattr(context, "species_privileges", False):
            role = str(getattr(context, "role", "") or "").lower()
            if role != "owner":
                raise HTTPException(
                    status_code=403,
                    detail="Engineering Awareness contains platform repository and deployment metadata and requires workspace owner or platform authority",
                )
        try:
            from .engineering_awareness import build_engineering_awareness
            from .engineering_ledger import persist_engineering_snapshot
            snapshot = await build_engineering_awareness()
            supervisor_evidence = read_meta_health_evidence()
            snapshot["supervisor_observation_evidence"] = supervisor_evidence
            decision_context = director.decision_context(max_age_seconds=300)
            snapshot["supervisor_evidence_reconciliation"] = reconcile_supervisor_evidence(
                decision_context, supervisor_evidence
            )["supervisor_evidence_reconciliation"]
            snapshot["ledger"] = await persist_engineering_snapshot(snapshot)
            return snapshot
        except Exception as exc:
            log.exception("Director engineering awareness unavailable")
            raise HTTPException(
                503,
                detail={
                    "code": "ENGINEERING_AWARENESS_UNAVAILABLE",
                    "message": "Engineering change evidence could not be loaded.",
                    "retryable": True,
                    "side_effects": False,
                },
            ) from exc

    @app.get("/engineering-awareness/ledger")
    async def get_engineering_awareness_ledger(
        request: Request,
        limit: int = 100,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Read persisted engineering history without contacting source providers."""
        await _require_auth(request, credentials)
        if limit < 1 or limit > 200:
            raise HTTPException(400, "limit must be between 1 and 200")
        context = getattr(request.state, "request_context", None)
        if context is not None and not getattr(context, "species_privileges", False):
            role = str(getattr(context, "role", "") or "").lower()
            if role != "owner":
                raise HTTPException(
                    status_code=403,
                    detail="Engineering ledger contains platform metadata and requires workspace owner or platform authority",
                )
        try:
            from .engineering_ledger import read_engineering_ledger
            return await read_engineering_ledger(limit=limit)
        except Exception as exc:
            log.exception("Director engineering ledger unavailable")
            raise HTTPException(
                503,
                detail={
                    "code": "ENGINEERING_LEDGER_UNAVAILABLE",
                    "message": "Persisted engineering history could not be loaded.",
                    "retryable": True,
                    "side_effects": False,
                },
            ) from exc

    @app.get("/supervision/state")
    async def get_persistent_supervisor_state(
        request: Request,
        transition_offset: int = 0,
        transition_limit: int = 50,
        receipt_offset: int = 0,
        receipt_limit: int = 100,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Read one caller-scoped page of durable Director supervisory evidence."""
        await _require_auth(request, credentials)
        if (
            transition_offset < 0 or transition_offset > 1_000_000
            or receipt_offset < 0 or receipt_offset > 1_000_000
            or transition_limit < 1 or transition_limit > 100
            or receipt_limit < 1 or receipt_limit > 100
        ):
            raise HTTPException(400, "Supervisor evidence pagination bounds are invalid")
        identity = _persistent_supervisor_identity(request)
        store = _persistent_supervisor_store()
        try:
            state = await store.load_state(
                identity,
                transition_offset=transition_offset,
                transition_limit=transition_limit,
                receipt_offset=receipt_offset,
                receipt_limit=receipt_limit,
            )
            if state is None:
                return {
                    "status": "uninitialized",
                    "supervisor_id": identity.supervisor_id,
                    "scope_type": identity.scope.scope_type.value,
                    "scope_id": identity.scope.scope_id,
                    "authority": "advisory",
                    "grants_execution_authority": False,
                }
            return {
                **state,
                "supervisor_id": identity.supervisor_id,
                "scope_type": identity.scope.scope_type.value,
                "scope_id": identity.scope.scope_id,
                "authority": "advisory",
                "grants_execution_authority": False,
            }
        except ValueError as exc:
            raise HTTPException(400, str(exc)[:160]) from exc
        except Exception as exc:
            log.warning("Persistent Director supervisor state unavailable: %s", type(exc).__name__)
            raise HTTPException(
                503,
                detail={
                    "code": "PERSISTENT_SUPERVISOR_STATE_UNAVAILABLE",
                    "message": "Persistent Director supervisory state could not be read.",
                    "retryable": True,
                    "side_effects": False,
                },
            ) from exc

    @app.post("/supervision/cycles/{cycle_id}/reconcile")
    async def reconcile_persistent_supervisor_cycle(
        cycle_id: str,
        body: PersistentSupervisorReconciliationBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Record a human-reviewed, evidence-referenced closure of an unknown cycle.

        The operation only transitions outcome_unknown to failed. It never
        retries providers, recreates work or grants execution authority.
        """
        await _require_auth(request, credentials, write=True)
        actor_id = _require_supervisor_reconciliation_operator(request)
        identity = _persistent_supervisor_identity(request)
        store = _persistent_supervisor_store()
        try:
            result = await store.reconcile_unknown_cycle(
                identity=identity,
                cycle_id=cycle_id,
                expected_version=body.expected_version,
                idempotency_key=body.idempotency_key,
                actor_id=actor_id,
                evidence_refs=body.evidence_refs,
                reason_code=body.reason_code,
            )
            return {
                **result,
                "authority": "advisory",
                "grants_execution_authority": False,
                "provider_replay_performed": False,
            }
        except ValueError as exc:
            raise HTTPException(400, str(exc)[:160]) from exc
        except Exception as exc:
            log.warning("Persistent Director cycle reconciliation unavailable: %s", type(exc).__name__)
            raise HTTPException(
                503,
                detail={
                    "code": "PERSISTENT_SUPERVISOR_RECONCILIATION_UNAVAILABLE",
                    "message": "The supervisory cycle could not be reconciled. Its existing state is unchanged unless the database acknowledged the transaction.",
                    "retryable": False,
                    "side_effects": "unknown",
                },
            ) from exc


    @app.get("/decision-context")
    async def get_decision_context(
        request: Request,
        max_age_seconds: int = 300,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return the evidence context used to explain Director planning."""
        await _require_auth(request, credentials)
        if max_age_seconds < 1 or max_age_seconds > 86400:
            raise HTTPException(400, "max_age_seconds must be between 1 and 86400")
        context = director.decision_context(max_age_seconds=max_age_seconds)
        supervisor_evidence = read_meta_health_evidence()
        return reconcile_supervisor_evidence(context, supervisor_evidence)

    @app.post("/strategic-plans")
    async def create_strategic_plan(
        body: StrategicObjectiveBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Create a validated advisory plan from a platform objective."""
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        creator = _trusted_human_actor(request)
        objective = body.dict(exclude_none=True)
        source_run_id = objective.get("source_collaboration_run_id")
        if source_run_id:
            workspace_id = _workspace_id(request)
            if not workspace_id:
                raise HTTPException(400, "A trusted workspace context is required for collaboration provenance")
            try:
                from services.supabase import supabase_service
                db = supabase_service.service_client
                if db is None:
                    raise RuntimeError("persistent collaboration storage unavailable")
                query = (db.table("director_collaboration_runs")
                    .select("id,workspace_id,objective,requested_engines,status,consultations,synthesis,evidence_summary,completed_at")
                    .eq("id", source_run_id)
                    .eq("workspace_id", workspace_id)
                    .limit(1))
                result = await asyncio.to_thread(lambda: query.execute())
                rows = list(getattr(result, "data", None) or [])
            except Exception as exc:
                log.exception("Unable to verify strategic-plan collaboration provenance")
                raise HTTPException(503, "Collaboration provenance could not be verified") from exc
            if not rows:
                raise HTTPException(404, "Source collaboration run not found in this workspace")
            source_run = rows[0]
            if source_run.get("status") != "completed" or not source_run.get("completed_at"):
                raise HTTPException(409, "Only completed collaboration runs can be strategic-plan sources")
            evidence_summary = source_run.get("evidence_summary")
            if not isinstance(evidence_summary, dict):
                raise HTTPException(409, "Source collaboration evidence summary is unavailable")
            recommendation = evidence_summary.get("recommendation")
            comparison = evidence_summary.get("comparison")
            if not isinstance(recommendation, dict) or recommendation.get("status") != "available":
                raise HTTPException(409, "A completed Director recommendation is required")
            if not isinstance(comparison, dict) or comparison.get("status") != "available":
                raise HTTPException(409, "A completed structured collaboration evidence comparison is required")
            canonical_source = {
                "schema_version": "kdo.director.collaboration-provenance.v1",
                "run_id": str(source_run["id"]),
                "workspace_id": str(source_run["workspace_id"]),
                "status": source_run["status"],
                "completed_at": source_run["completed_at"],
                "objective": source_run.get("objective") or "",
                "requested_engines": source_run.get("requested_engines") or [],
                "consultations": source_run.get("consultations") or [],
                "synthesis": source_run.get("synthesis") or "",
                "comparison": comparison,
                "recommendation": recommendation,
            }
            canonical_json = json.dumps(
                canonical_source, sort_keys=True, separators=(",", ":"),
                ensure_ascii=False, default=str,
            )
            objective["source_collaboration_provenance"] = {
                "schema_version": canonical_source["schema_version"],
                "run_id": canonical_source["run_id"],
                "workspace_id": canonical_source["workspace_id"],
                "completed_at": canonical_source["completed_at"],
                "sha256": hashlib.sha256(canonical_json.encode("utf-8")).hexdigest(),
                "consultation_count": len(canonical_source["consultations"])
                    if isinstance(canonical_source["consultations"], list) else 0,
                "evidence_comparison_status": str(comparison.get("status") or "unknown")[:64],
                "recommendation_status": recommendation["status"],
            }
        try:
            plan = await director.create_strategic_plan(objective, created_by=creator)
        except StrategicPlannerUnavailable as exc:
            # Provider failures occur before persistence. Return an explicit
            # no-side-effect retry contract so KCPG can safely reconcile the
            # transaction instead of treating the 503 as an unknown outcome.
            raise HTTPException(503, detail={
                "code": "STRATEGIC_PLANNER_UNAVAILABLE",
                "message": str(exc)[:200],
                "retryable": True,
                "side_effects": False,
            })
        except StrategicPlanningError as exc:
            # Preserve a safe, machine-readable validation code in logs so an
            # advisory plan rejection can be diagnosed without logging the
            # objective, prompt, or model-generated content.
            validation_code = re.sub(
                r"[^A-Za-z0-9_.-]", "_",
                str(exc).strip() or "strategic_plan_validation_rejected",
            )[:120]
            request_id = (
                request.headers.get("x-request-id")
                or request.headers.get("x-correlation-id")
                or "unknown"
            )
            log.warning(
                "strategic_plan_creation_rejected request_id=%s validation_code=%s",
                str(request_id)[:128],
                validation_code,
            )
            raise HTTPException(400, validation_code)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            raise HTTPException(503, str(exc))
        if plan.get("status") == "unavailable":
            raise HTTPException(
                503,
                detail="Strategic planner is not configured; no plan was generated.",
            )
        return plan

    @app.patch("/strategic-plans/{plan_id}/revise")
    async def revise_strategic_plan(
        plan_id: str,
        body: StrategicPlanRevisionBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Rebuild an unadmitted advisory proposal in place under platform authority."""
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        actor = _trusted_human_actor(request)
        try:
            return await director.revise_strategic_plan(
                plan_id,
                success_criteria=body.success_criteria,
                constraints=body.constraints,
                expected_source_context_fingerprint=body.expected_source_context_fingerprint,
                expected_revision=body.expected_revision,
                idempotency_key=body.idempotency_key,
                reason=body.reason,
                actor=actor,
            )
        except StrategicPlannerUnavailable as exc:
            raise HTTPException(503, detail={
                "code": "STRATEGIC_PLANNER_UNAVAILABLE",
                "message": str(exc)[:200],
                "retryable": True,
                "side_effects": False,
            })
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'"))
        except ValueError as exc:
            code = str(exc)
            status = 409 if code in {
                "strategic_plan_not_revisable",
                "strategic_plan_revision_conflict",
                "strategic_plan_revision_idempotency_conflict",
                "strategic_plan_already_admitted",
            } else 400
            raise HTTPException(status, code)
        except RuntimeError as exc:
            raise HTTPException(503, str(exc))

    @app.get("/strategic-plans")
    async def list_strategic_plans(
        request: Request,
        limit: int = 50,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        _require_platform_scope(request)
        if limit < 1 or limit > 100:
            raise HTTPException(400, "limit must be between 1 and 100")
        return {"plans": await director.list_strategic_plans(limit=limit)}

    @app.get("/strategic-plans/{plan_id}")
    async def get_strategic_plan(
        plan_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        _require_platform_scope(request)
        plan = await director.load_strategic_plan(plan_id)
        if plan is None:
            raise HTTPException(404, "strategic plan not found")
        return plan

    @app.get("/strategic-plans/{plan_id}/verification")
    async def verify_strategic_plan(
        plan_id: str,
        request: Request,
        max_age_seconds: int = 300,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return an independent, read-only verification report for a stored plan."""
        await _require_auth(request, credentials)
        _require_platform_scope(request)
        if max_age_seconds < 1 or max_age_seconds > 86400:
            raise HTTPException(400, "max_age_seconds must be between 1 and 86400")
        plan = await director.load_strategic_plan(plan_id)
        if plan is None:
            raise HTTPException(404, "strategic plan not found")
        return await director.verify_strategic_plan(
            plan, max_age_seconds=max_age_seconds
        )

    @app.post("/strategic-plans/{plan_id}/stage")
    async def stage_strategic_mission(
        plan_id: str,
        body: StrategicMissionAdmissionBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Stage an operator-parameterized plan as workspace-owned approval tasks."""
        await _require_auth(request, credentials, write=True)
        workspace_id = _workspace_id(request)
        if not workspace_id:
            raise HTTPException(400, "A trusted workspace context is required")
        plan = await director.load_strategic_plan(plan_id)
        if plan is None:
            raise HTTPException(404, "Strategic plan not found")
        plan_objective = plan.get("objective") if isinstance(plan, dict) else None
        if isinstance(plan_objective, dict):
            source_run_id = plan_objective.get("source_collaboration_run_id")
            provenance = plan_objective.get("source_collaboration_provenance")
        else:
            source_run_id, provenance = None, None
        if source_run_id:
            if not isinstance(provenance, dict):
                raise HTTPException(409, "Strategic plan collaboration provenance is missing")
            try:
                from services.supabase import supabase_service
                db = supabase_service.service_client
                if db is None:
                    raise RuntimeError("persistent collaboration storage unavailable")
                query = (db.table("director_collaboration_runs")
                    .select("id,workspace_id,objective,requested_engines,status,consultations,synthesis,evidence_summary,completed_at")
                    .eq("id", source_run_id)
                    .eq("workspace_id", workspace_id)
                    .limit(1))
                result = await asyncio.to_thread(lambda: query.execute())
                rows = list(getattr(result, "data", None) or [])
            except Exception as exc:
                log.exception("Unable to re-verify collaboration provenance before mission admission")
                raise HTTPException(503, "Collaboration provenance could not be re-verified") from exc
            if not rows:
                raise HTTPException(409, "Source collaboration run is no longer available in this workspace")
            source_run = rows[0]
            summary = source_run.get("evidence_summary") or {}
            comparison = summary.get("comparison") if isinstance(summary, dict) else None
            recommendation = summary.get("recommendation") if isinstance(summary, dict) else None
            if (
                source_run.get("status") != "completed"
                or not source_run.get("completed_at")
                or not isinstance(comparison, dict)
                or comparison.get("status") != "available"
                or not isinstance(recommendation, dict)
                or recommendation.get("status") != "available"
            ):
                raise HTTPException(409, "Source collaboration run is no longer a complete recommendation")
            canonical_source = {
                "schema_version": "kdo.director.collaboration-provenance.v1",
                "run_id": str(source_run["id"]),
                "workspace_id": str(source_run["workspace_id"]),
                "status": source_run["status"],
                "completed_at": source_run["completed_at"],
                "objective": source_run.get("objective") or "",
                "requested_engines": source_run.get("requested_engines") or [],
                "consultations": source_run.get("consultations") or [],
                "synthesis": source_run.get("synthesis") or "",
                "comparison": comparison,
                "recommendation": recommendation,
            }
            canonical_json = json.dumps(
                canonical_source, sort_keys=True, separators=(",", ":"),
                ensure_ascii=False, default=str,
            )
            current_digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
            if (
                provenance.get("run_id") != str(source_run["id"])
                or provenance.get("workspace_id") != workspace_id
                or provenance.get("sha256") != current_digest
            ):
                raise HTTPException(409, "Source collaboration record changed after strategic-plan creation")
        try:
            return await director.stage_strategic_mission(
                plan_id=plan_id,
                workspace_id=workspace_id,
                idempotency_key=body.idempotency_key,
                step_parameters=body.step_parameters,
                actor=_trusted_actor(request),
            )
        except AdmissionDenied as exc:
            raise HTTPException(403, str(exc))
        except AdmissionError as exc:
            raise HTTPException(422, str(exc))
        except KeyError:
            raise HTTPException(404, "Strategic plan not found")
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        except RuntimeError as exc:
            log.error("Director mission admission unavailable: %s", str(exc)[:200])
            raise HTTPException(503, "Durable mission admission is unavailable")

    @app.post("/admission/approvals")
    async def grant_admission_approval(
        body: AdmissionApprovalBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Grant a scoped approval for an existing plan, with two-person control."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        approver = _trusted_human_actor(request)
        plan = await director.load_strategic_plan(body.subject_id)
        if not isinstance(plan, dict):
            raise HTTPException(404, "Strategic plan not found")
        # The requester comes only from server-stamped plan provenance. A
        # request body can never nominate a different requester to bypass
        # the distinct-approver requirement.
        requester = str(plan.get("created_by") or "").strip()
        if not requester:
            raise HTTPException(409, "Strategic plan requester identity is unavailable")
        try:
            return await director.grant_admission_approval(
                scope=body.scope,
                workspace_id=workspace_id,
                subject_id=body.subject_id,
                requested_by=requester,
                approved_by=approver,
                reason=body.reason,
                ttl_seconds=body.ttl_seconds,
            )
        except AdmissionDenied as exc:
            raise HTTPException(403, str(exc))
        except AdmissionError as exc:
            raise HTTPException(422, str(exc))
        except RuntimeError as exc:
            log.error("Director admission approval persistence unavailable: %s", str(exc)[:200])
            raise HTTPException(503, "Admission approval storage is unavailable")

    @app.get("/admission/approvals")
    async def list_admission_approvals(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """List active admission approvals for this workspace only."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        try:
            return {"approvals": await director.active_admission_approvals(workspace_id=workspace_id)}
        except RuntimeError as exc:
            log.error("Director admission approval list unavailable: %s", str(exc)[:200])
            raise HTTPException(503, "Admission approval storage is unavailable")

    @app.get("/admission/approvals/audit")
    async def get_admission_audit(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Export bounded admission audit events for this workspace only."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        try:
            return {"events": await director.admission_audit_events(workspace_id=workspace_id)}
        except RuntimeError as exc:
            log.error("Director admission audit read unavailable: %s", str(exc)[:200])
            raise HTTPException(503, "Admission audit storage is unavailable")

    @app.get("/admission/check")
    async def check_admission_approval(
        request: Request,
        scope: str,
        subject_id: str,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Check whether this workspace holds an active approval for a subject."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        try:
            return await director.check_admission_approval(
                scope=scope,
                workspace_id=workspace_id,
                subject_id=subject_id,
            )
        except AdmissionError as exc:
            raise HTTPException(422, str(exc))
        except RuntimeError as exc:
            log.error("Director admission check unavailable: %s", str(exc)[:200])
            raise HTTPException(503, "Admission approval storage is unavailable")

    @app.post("/admission/approvals/{approval_id}/revoke")
    async def revoke_admission_approval(
        approval_id: str,
        body: AdmissionRevocationBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Revoke an approval belonging to this workspace."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor = _trusted_human_actor(request)
        try:
            return await director.revoke_admission_approval(
                approval_id=approval_id,
                workspace_id=workspace_id,
                revoked_by=actor,
                reason=body.reason,
            )
        except AdmissionDenied as exc:
            raise HTTPException(404, str(exc))
        except AdmissionError as exc:
            raise HTTPException(422, str(exc))
        except RuntimeError as exc:
            log.error("Director admission revocation unavailable: %s", str(exc)[:200])
            raise HTTPException(503, "Admission approval storage is unavailable")

    @app.get("/missions/graph")
    async def get_mission_graph(
        request: Request,
        mission_id: Optional[str] = None,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Expose the task graph, scoped to the caller.

        Workspace callers read the canonical persisted task rows so the graph
        survives a process restart. Platform callers keep the startup-restored
        in-memory view.
        """
        await _require_auth(request, credentials)
        workspace_id = _workspace_id(request)
        context = getattr(request.state, "request_context", None)
        species_privileges = bool(getattr(context, "species_privileges", False))
        if workspace_id and not species_privileges:
            try:
                return await director.canonical_mission_graph(
                    workspace_id=workspace_id, mission_id=mission_id
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except RuntimeError as exc:
                log.warning("Director mission graph read failed: %s", type(exc).__name__)
                raise HTTPException(503, "Mission graph is temporarily unavailable") from exc
        graph = director.mission_graph(mission_id=mission_id)
        visible_ids = {
            node["task_id"] for node in graph["nodes"]
            if _task_in_workspace(director.tasks.get(node["task_id"]), request)
        }
        graph["nodes"] = [node for node in graph["nodes"] if node["task_id"] in visible_ids]
        graph["edges"] = [
            edge for edge in graph["edges"]
            if edge["dependent"] in visible_ids and edge["prerequisite"] in visible_ids
        ]
        return graph

    @app.post("/tasks/{task_id}/dependencies/{dependency_id}")
    async def add_mission_dependency(
        task_id: str,
        dependency_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Add a prerequisite edge; both tasks must be visible in this workspace."""
        await _require_auth(request, credentials, write=True)
        await _load_visible_task(task_id, request)
        await _load_visible_task(dependency_id, request)
        try:
            return await director.add_task_dependency(task_id, dependency_id)
        except KeyError:
            raise HTTPException(404, "task or dependency not found")
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        except RuntimeError as exc:
            log.error("Director dependency persistence was not confirmed: %s", str(exc)[:160])
            raise HTTPException(503, "Dependency persistence could not be confirmed; reconcile task graph before retrying") from exc

    @app.get("/briefing")
    async def get_briefing(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return director.briefings[-1] if director.briefings else director.briefing()

    @app.get("/tasks/{task_id}/recovery-assessment")
    async def get_task_recovery_assessment(
        task_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return scoped recovery guidance; this endpoint never retries tasks."""
        await _require_auth(request, credentials)
        await _load_visible_task(task_id, request)
        assessment = director.assess_task_recovery(task_id)
        visible_dependencies = []
        for dependency in assessment["dependencies"]:
            dependency_task = director.tasks.get(dependency["task_id"])
            if dependency_task is not None and not _task_in_workspace(dependency_task, request):
                raise HTTPException(404, "task not found")
            visible_dependencies.append(dependency)
        assessment["dependencies"] = visible_dependencies
        return assessment

    @app.post("/tasks/{task_id}/verify-outcome")
    async def verify_task_outcome(
        task_id: str,
        request: Request,
        max_age_seconds: int = 300,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Reconcile completed tasks against fresh structured observer evidence."""
        await _require_auth(request, credentials, write=True)
        if max_age_seconds < 1 or max_age_seconds > 86400:
            raise HTTPException(400, "max_age_seconds must be between 1 and 86400")
        await _load_visible_task(task_id, request)
        try:
            return await director.evaluate_task_success_criteria(task_id, max_age_seconds=max_age_seconds)
        except KeyError:
            raise HTTPException(404, "task not found")
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.post("/platform/tasks/{task_id}/verify-outcome")
    async def verify_platform_task_outcome(
        task_id: str,
        request: Request,
        max_age_seconds: int = 300,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Verify only platform-owned tasks under explicit platform authority."""
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        if max_age_seconds < 1 or max_age_seconds > 86400:
            raise HTTPException(400, "max_age_seconds must be between 1 and 86400")
        task = director.tasks.get(task_id)
        if (
            task is None
            or getattr(task, "workspace_id", None)
            or getattr(task, "scope_type", "platform") != "platform"
        ):
            raise HTTPException(404, "platform task not found")
        try:
            return await director.evaluate_task_success_criteria(task_id, max_age_seconds=max_age_seconds)
        except KeyError:
            raise HTTPException(404, "platform task not found")
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/tasks")
    async def get_tasks(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return [safe(asdict(t)) for t in director.tasks.values() if _task_in_workspace(t, request)]

    @app.get("/approvals")
    async def get_approvals(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return [
            safe(asdict(t)) for t in director.tasks.values()
            if t.status == Status.APPROVAL and _task_in_workspace(t, request)
        ]

    @app.post("/tasks/{task_id}/approve")
    async def approve_task(
        task_id: str,
        body: ApprovalBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        task = await _load_visible_task(task_id, request)
        _require_workspace_task_operator(task, request)
        try:
            trusted_actor = _trusted_actor(request, body.actor)
            if (
                _mission_runtime_enabled()
                and task is not None
                and task.mission_id
                and task.workspace_id
            ):
                # Mission task approval is one database transaction: canonical
                # task status/provenance and the append-only mission event.
                # Reuse the durable timestamp on a retry rather than creating a
                # second approval identity.
                approved_at = (
                    task.approved_at
                    if task.status == Status.APPROVED
                    and task.approved_by == trusted_actor
                    and task.approved_at is not None
                    else datetime.now(timezone.utc)
                )
                runtime = _get_mission_runtime()
                await runtime.approve_task(
                    mission_id=task.mission_id,
                    workspace_id=task.workspace_id,
                    task_id=task.id,
                    operator_id=trusted_actor,
                    approved_at=approved_at,
                    idempotency_key=f"director-task-approval:{task.id}:{approved_at.isoformat()}",
                    correlation_id=task.correlation_id,
                )
                # Re-read the canonical row so a retry after an ambiguous RPC
                # response restores the original committed timestamp, not the
                # timestamp generated by the retrying HTTP request.
                canonical = await runtime.store.get_workspace_task(
                    task_id=task.id,
                    workspace_id=task.workspace_id,
                    mission_id=task.mission_id,
                )
                canonical_payload = (canonical or {}).get("payload") or {}
                if (
                    not canonical
                    or canonical.get("status") != "approved"
                    or canonical_payload.get("approved_by") != trusted_actor
                    or not canonical_payload.get("approved_at")
                ):
                    raise RuntimeError("canonical_approval_readback_failed")
                canonical_approved_at = datetime.fromisoformat(
                    str(canonical_payload["approved_at"]).replace("Z", "+00:00")
                )
                if canonical_approved_at.tzinfo is None:
                    canonical_approved_at = canonical_approved_at.replace(tzinfo=timezone.utc)
                # Update process memory only after durable commit and read-back.
                task.status = Status.APPROVED
                task.approved_at = canonical_approved_at
                task.approved_by = trusted_actor
                return safe(asdict(task))

            # Legacy non-mission tasks retain their established persistence path.
            previous = (
                task.status if task is not None else None,
                task.approved_at if task is not None else None,
                task.approved_by if task is not None else None,
            )
            approved = director.approve(task_id, trusted_actor)
            try:
                persisted = await director.store.save_task(approved)
            except Exception as exc:
                approved.status, approved.approved_at, approved.approved_by = previous
                log.error(
                    "Director task approval persistence raised; retry required: task=%s error=%s",
                    task_id,
                    type(exc).__name__,
                )
                raise HTTPException(503, "Task approval persistence outcome is uncertain; retry required") from exc
            if not persisted:
                approved.status, approved.approved_at, approved.approved_by = previous
                raise HTTPException(503, "Task approval could not be durably persisted")
            return safe(asdict(approved))
        except KeyError:
            raise HTTPException(404, "Task not found")
        except ValueError as e:
            raise HTTPException(409, str(e))
        except HTTPException:
            raise
        except Exception as exc:
            log.error(
                "Director task approval failed before acknowledgement: task=%s error=%s",
                task_id,
                type(exc).__name__,
            )
            raise HTTPException(503, "Task approval was not acknowledged; retry after checking canonical state") from exc

    @app.post("/tasks/{task_id}/reject")
    async def reject_task(
        task_id: str,
        body: RejectBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        task = await _load_visible_task(task_id, request)
        _require_workspace_task_operator(task, request)
        previous = (
            task.status,
            task.error,
        )
        try:
            trusted_actor = _trusted_actor(request, body.actor)
            if _mission_runtime_enabled() and task is not None and task.mission_id and task.workspace_id:
                from .orchestration.runtime import MissionTaskNotReady
                from .orchestration.state_machine import MissionTransitionRejected

                reason = f"Rejected by {trusted_actor}: {body.reason or 'Task rejected by operator'}"[:1000]
                runtime = _get_mission_runtime()
                try:
                    await runtime.cancel_task(
                        mission_id=task.mission_id,
                        workspace_id=task.workspace_id,
                        task_id=task.id,
                        operator_id=trusted_actor,
                        reason=reason,
                        idempotency_key="director-task-cancel:" + hashlib.sha256(
                            f"{task.id}:{trusted_actor}".encode("utf-8")
                        ).hexdigest(),
                        correlation_id=str(task.correlation_id or task.id)[:128],
                    )
                except (MissionTaskNotReady, MissionTransitionRejected, ValueError, LookupError) as exc:
                    raise HTTPException(409, str(exc)[:200]) from exc
                except Exception as exc:
                    log.warning("Director mission task cancellation failed: %s", type(exc).__name__)
                    raise HTTPException(503, "Mission task cancellation could not be confirmed") from exc
                rejected = director.tasks.get(task_id)
                if rejected is None:
                    raise HTTPException(404, "Task not found")
                canonical = await runtime.store.get_workspace_task(
                    task_id=task.id,
                    workspace_id=task.workspace_id,
                    mission_id=task.mission_id,
                )
                if not canonical or canonical.get("status") != "cancelled":
                    raise HTTPException(503, "Task cancellation is not yet confirmed in canonical storage")
                # Rebuild the in-memory projection from the durable row so
                # retries cannot overwrite the original cancellation reason.
                rejected.status = Status.CANCELLED
                canonical_payload = canonical.get("payload") if isinstance(canonical.get("payload"), dict) else {}
                rejected.error = str(canonical_payload.get("error") or "")[:2000]
                return safe(asdict(rejected))

            rejected = director.reject(task_id, trusted_actor, body.reason)
            if not await director.store.save_task(rejected):
                rejected.status, rejected.error = previous
                raise HTTPException(503, "Task rejection could not be durably persisted")
            return safe(asdict(rejected))
        except KeyError:
            raise HTTPException(404, "Task not found")

    @app.get("/engines")
    async def get_engines(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return {
            "engines": {
                name: {
                    "name": name,
                    "status": obs.status.value,
                    "sector": obs.sector.value,
                    "issues": len(obs.issues),
                }
                for name, obs in director.observations.items()
            },
            "total": len(director.observations),
        }

    @app.get("/catalog")
    async def get_catalog(
        request: Request,
        workspace_id: Optional[str] = None,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Read-only capability inventory projected from existing sources.

        Reports what exists, its trust classification, evidence freshness and
        execution binding. It never executes and never grants authority.

        The inventory is a global, non-sensitive *type* catalog. An optional
        ``workspace_id`` narrows the access check to that workspace; it never
        returns tenant connections, credentials or provider state. A caller
        that is not a platform operator may only name its own workspace.
        """
        await _require_auth(request, credentials)
        context = getattr(request.state, "request_context", None)
        if workspace_id:
            # ``workspace_id`` is an access-check scope only. It never selects
            # or filters inventory: the catalog is always the global, non-tenant
            # type catalog below.
            if context is not None:
                platform_operator = bool(
                    getattr(context, "species_privileges", False)
                    or str(getattr(context, "platform_role", "") or "").lower() == "super_admin"
                )
                context_workspace = str(getattr(context, "workspace_id", "") or "")
                if not platform_operator and context_workspace != str(workspace_id):
                    raise HTTPException(
                        status_code=403,
                        detail="Workspace access denied for catalog scope",
                    )
            # With no request_context the caller authenticated with the legacy
            # platform master/service credential, which is not workspace bound.
            # The returned inventory is still global types only.
        snapshot = director.capability_registry_snapshot()
        diff = getattr(director, "_capability_registry_diff", None) or {}
        return {
            **snapshot,
            "catalog_scope": "global_type_catalog",
            "tenant_inventory_included": False,
            "diff": diff,
        }

    # ── Diagnostics ──────────────────────────────────────────────────

    @app.get("/diagnostics")
    async def get_diagnostics(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return {
            "root_cause": director.current_root_cause.__dict__ if director.current_root_cause else None,
            "impact": director.current_impact,
            "cascading_predictions": director.current_predictions[:5],
            "recovery_plans": director.recovery_coordinator.get_recovery_plans(),
            "evidence_gate": director.last_diagnosis_evidence,
        }

    @app.get("/diagnostics/root-cause")
    async def get_root_cause(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        result = director.current_root_cause
        return {
            "status": "found" if result else "none",
            "data": safe(asdict(result)) if result else None,
        }

    @app.get("/diagnostics/cascading")
    async def get_cascading(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return {"predictions": director.current_predictions}

    @app.get("/diagnostics/impact")
    async def get_impact(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return director.current_impact

    @app.get("/diagnostics/recovery-plans")
    async def get_recovery_plans(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return {"recovery_plans": director.recovery_coordinator.get_recovery_plans()}

    # ── Decisions & Alerts ───────────────────────────────────────────

    @app.get("/decisions")
    async def get_decisions(
        request: Request,
        limit: int = 50,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        platform_decisions = [
            decision for decision in director.decisions
            if director._is_process_global_decision_record(safe(asdict(decision)))
        ]
        return [safe(asdict(d)) for d in platform_decisions[-limit:]]

    @app.get("/evaluation")
    async def get_decision_evaluation(
        request: Request,
        limit: int = 100,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return read-only decision-quality metrics for persisted traces."""
        await _require_auth(request, credentials)
        _require_platform_scope(request)
        if limit < 1 or limit > 500:
            raise HTTPException(400, "limit must be between 1 and 500")
        return director.evaluate_decisions(limit=limit)

    @app.get("/alerts")
    async def get_alerts(
        request: Request,
        limit: int = 50,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        return {"alerts": list(director._alert_history)[-limit:]}

    # ── Capabilities ─────────────────────────────────────────────────

    @app.get("/capabilities")
    async def get_capabilities(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        catalog = director.capability_catalog()
        issue_counts = {}
        for item in catalog.values():
            for issue in item["issues"]:
                issue_counts[issue] = issue_counts.get(issue, 0) + 1

        by_sector = {}
        for item in catalog.values():
            sector = item["sector"]
            row = by_sector.setdefault(sector, {"total": 0, "ready": 0, "not_ready": 0, "runtime_bound": 0})
            row["total"] += 1
            row["ready"] += int(bool(item["ready"]))
            row["not_ready"] += int(not item["ready"])
            row["runtime_bound"] += int(bool(item["runtime_binding_confirmed"]))

        summary = {
            "total": len(catalog),
            "binding_report_available": bool(getattr(director, "capability_binding_report", {})),
            "binding_reported_at": getattr(director, "capability_binding_at", None),
            "runtime_bound": sum(1 for item in catalog.values() if item["runtime_binding_confirmed"]),
            "runtime_binding_unconfirmed": sum(1 for item in catalog.values() if not item["runtime_binding_confirmed"]),
            "runtime_dependencies_verified": sum(1 for item in catalog.values() if item["runtime_dependencies_verified"]),
            "runtime_dependencies_unverified": sum(1 for item in catalog.values() if not item["runtime_dependencies_verified"]),
            "ready": sum(1 for item in catalog.values() if item["ready"]),
            "not_ready": sum(1 for item in catalog.values() if not item["ready"]),
            "proposal_capable": sum(1 for item in catalog.values() if item["proposal_capable"]),
            "missing_governed_handoff": issue_counts.get("governed_handoff_missing", 0),
            "approval_required": sum(1 for item in catalog.values() if item["approval_required"]),
            "missing_outcome_verification": issue_counts.get("outcome_verification_missing", 0),
            "missing_production_handler": issue_counts.get("production_handler_missing", 0),
            "disabled": issue_counts.get("disabled", 0),
            "safety_blocked": issue_counts.get("safety_blocked_handler", 0),
            "issue_counts": dict(sorted(issue_counts.items())),
            "by_sector": dict(sorted(by_sector.items())),
            "execution_paths": {
                path: sum(1 for item in catalog.values() if item["execution_path"] == path)
                for path in sorted({item["execution_path"] for item in catalog.values()})
            },
            # Binding evidence is not an integration test. Keep this explicit
            # until deployment-specific dependency probes provide evidence.
            "end_to_end_runtime_verified": False,
            "readiness_scope": "static_wiring_and_contracts_only",
        }
        return {"capabilities": catalog, "summary": summary}

    @app.post("/capabilities/{cap_name}/toggle")
    async def toggle_capability(
        cap_name: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        cap = director.capabilities.get(cap_name)
        if not cap:
            raise HTTPException(404, f"Unknown capability: {cap_name}")
        cap.enabled = not cap.enabled
        return {"capability": cap_name, "enabled": cap.enabled}

    @app.post("/capabilities/{cap_name}/execute")
    async def execute_capability_endpoint(
        cap_name: str,
        body: dict,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Manually invoke a capability. Useful for testing."""
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        result = await director.execute_capability(cap_name, body.get("params", {}))
        return result

    # ── Proposals and Signals (v5.5) ─────────────────────────────────

    @app.get("/proposals")
    async def list_proposals(
        request: Request,
        status: Optional[str] = None,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        result = [
            safe(asdict(p))
            for p in director.proposals.values()
            if _proposal_in_workspace(p, request)
            and (status is None or p.status.value == status)
        ]
        return {"proposals": result, "count": len(result)}

    @app.get("/proposals/{proposal_id}")
    async def get_proposal(
        proposal_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        proposal = director.proposals.get(proposal_id)
        if proposal is None or not _proposal_in_workspace(proposal, request):
            raise HTTPException(404, f"Proposal {proposal_id} not found")
        return safe(asdict(proposal))

    @app.post("/proposals/{proposal_id}/approve")
    async def approve_proposal(
        proposal_id: str,
        body: dict,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        try:
            proposal = director.proposals.get(proposal_id)
            if proposal is None or not _proposal_in_workspace(proposal, request):
                raise HTTPException(404, f"Proposal {proposal_id} not found")
            task = director.approve_proposal(
                proposal_id,
                actor=_trusted_actor(request, body.get("actor", "admin")),
            )

            # Approval is not execution authority. Execution is left to the
            # Director scheduler, which is the single place that invokes the
            # capability's governed handoff. Calling the handoff here as well
            # would create a second path and could execute the same proposal
            # twice (API request + scheduler pass).
            return {
                "ok": True,
                "execution": {
                    "status": "deferred",
                    "reason": "awaiting_governed_scheduler_handoff",
                    "note": "Approval was recorded; execution has not been claimed.",
                },
                "proposal": safe(asdict(director.proposals[proposal_id])),
                "task": safe(asdict(task)),
            }
        except KeyError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.post("/proposals/{proposal_id}/reject")
    async def reject_proposal(
        proposal_id: str,
        body: dict,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        try:
            existing = director.proposals.get(proposal_id)
            if existing is None or not _proposal_in_workspace(existing, request):
                raise HTTPException(404, f"Proposal {proposal_id} not found")
            proposal = director.reject_proposal(
                proposal_id,
                actor=_trusted_actor(request, body.get("actor", "admin")),
                reason=body.get("reason", ""),
            )
            return {"ok": True, "proposal": safe(asdict(proposal))}
        except KeyError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.get("/signals")
    async def list_signals(
        request: Request,
        limit: int = 50,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        recent = sorted(
            (signal for signal in director.signals.values()
             if _workspace_id(request) is None
             or getattr(getattr(request.state, "request_context", None), "species_privileges", False)
             or getattr(signal, "workspace_id", None) == _workspace_id(request)),
            key=lambda s: s.detected_at,
            reverse=True,
        )[:limit]
        return {
            "signals": [safe(asdict(s)) for s in recent],
            "count": len(recent),
            "total": sum(
                1 for signal in director.signals.values()
                if _workspace_id(request) is None
                or getattr(getattr(request.state, "request_context", None), "species_privileges", False)
                or getattr(signal, "workspace_id", None) == _workspace_id(request)
            ),
        }

    @app.post("/detectors/run")
    async def run_detectors(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Force a detector run (useful for testing)."""
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        await director._run_detectors()
        return {
            "ok": True,
            "signals": len(director.signals),
            "proposals": len(director.proposals),
        }

    # ── Control ──────────────────────────────────────────────────────

    @app.post("/observe")
    async def run_observe(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        await director._observe_async()
        return director.status()

    @app.post("/plan")
    async def run_plan(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        return await director._build_plan_async()

    @app.post("/start")
    async def run_start(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        await director.start()
        return director.status()

    @app.post("/stop")
    async def run_stop(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        await director.stop()
        return director.status()

    # ── Intelligence ─────────────────────────────────────────────────

    @app.get("/outlook")
    async def get_outlook(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        outlook = director.generate_strategic_outlook()
        return safe(asdict(outlook)) if outlook else {"error": "Insufficient data"}

    @app.get("/allocation")
    async def get_allocation(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return [safe(asdict(a)) for a in director.allocate_attention()]

    @app.get("/summary")
    async def get_summary(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return {"summary": director.generate_executive_summary()}

    @app.get("/initiatives")
    async def get_initiatives(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return {"initiatives": director.generate_initiatives()}

    @app.get("/correlations")
    async def get_correlations(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return {"correlations": director.correlate_observations()}

    @app.get("/daily-briefing")
    async def get_daily_briefing(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        director._send_daily_briefing()
        return {"ok": True, "message": "Daily briefing sent"}

    # ── Learning Audit ───────────────────────────────────────────────

    @app.get("/learning/report")
    async def get_learning_report(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        return director.learning_loop.get_learning_report()

    @app.post("/learning/rebuild")
    async def rebuild_learning(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials, write=True)
        before = len(director.learning_loop.signals)
        await director._replay_learning_history()
        after = len(director.learning_loop.signals)
        return {
            "ok": True,
            "signals_loaded": after - before,
            "signals_total": after,
            "capabilities_tracked": len(director.learning_loop.capability_stats),
            "targets_tracked": len(director.learning_loop.target_failure_counts),
        }

    @app.get("/learning/capability/{capability}")
    async def get_capability_learning(
        capability: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        all_time = director.learning_loop.get_success_rate(capability)
        recent = director.learning_loop.get_recent_success_rate(capability)
        avg_duration = director.learning_loop.get_avg_duration_ms(capability)

        context_breakdown = {}
        for ctx_key, stats in director.learning_loop.context_stats.items():
            if not ctx_key.endswith(f":{capability}") and f":{capability}:" not in ctx_key:
                continue
            parts = ctx_key.split(":")
            if len(parts) < 2:
                continue
            sector_name = parts[0]
            target = parts[2] if len(parts) >= 3 else None
            key = f"{sector_name}:{target}" if target else sector_name
            total = stats["successes"] + stats["failures"]
            context_breakdown[key] = {
                "successes": stats["successes"],
                "failures": stats["failures"],
                "success_rate": round(stats["successes"] / total, 3) if total > 0 else None,
                "total": total,
            }

        time_breakdown = {}
        for time_key, stats in director.learning_loop.time_stats.items():
            if f":{capability}:" not in time_key:
                continue
            parts = time_key.split(":")
            if len(parts) < 3:
                continue
            time_bucket = parts[-1]
            time_breakdown.setdefault(time_bucket, {"successes": 0, "failures": 0})
            time_breakdown[time_bucket]["successes"] += stats["successes"]
            time_breakdown[time_bucket]["failures"] += stats["failures"]

        for bucket, stats in time_breakdown.items():
            total = stats["successes"] + stats["failures"]
            stats["success_rate"] = round(stats["successes"] / total, 3) if total > 0 else None
            stats["total"] = total

        recent_failures = list(director.learning_loop.failure_patterns.get(capability, []))[-10:]

        time_context = director.learning_loop._get_time_context()
        should_escalate = False
        should_skip = False
        for sector in Sector:
            if director.learning_loop.should_escalate(sector, capability):
                should_escalate = True
            if director.learning_loop.should_skip(sector, capability):
                should_skip = True

        return {
            "capability": capability,
            "all_time_success_rate": round(all_time, 3) if all_time is not None else None,
            "recent_success_rate": round(recent, 3) if recent is not None else None,
            "avg_duration_ms": round(avg_duration, 1) if avg_duration is not None else None,
            "context_breakdown": context_breakdown,
            "time_of_day_breakdown": time_breakdown,
            "current_time_context": time_context,
            "recent_failures": [
                {
                    "timestamp": f.get("timestamp").isoformat() if f.get("timestamp") else None,
                    "error": f.get("error"),
                    "error_class": f.get("error_class"),
                    "context": f.get("context"),
                    "target": f.get("target"),
                }
                for f in recent_failures
            ],
            "current_trust": {
                "should_escalate": should_escalate,
                "should_skip": should_skip,
                "verdict": (
                    "skip" if should_skip
                    else "escalate" if should_escalate
                    else "trust"
                ),
            },
        }

    @app.get("/learning/contexts")
    async def get_all_contexts(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        contexts = {}
        for ctx_key, stats in director.learning_loop.context_stats.items():
            total = stats["successes"] + stats["failures"]
            contexts[ctx_key] = {
                "successes": stats["successes"],
                "failures": stats["failures"],
                "success_rate": round(stats["successes"] / total, 3) if total > 0 else None,
                "total": total,
                "verdict": (
                    "skip" if total >= 3 and (stats["successes"] / total) < 0.2
                    else "escalate" if total >= 3 and (stats["successes"] / total) < 0.5
                    else "trust" if total >= 3
                    else "insufficient_data"
                ),
            }
        return {"total_contexts": len(contexts), "contexts": contexts}

    @app.get("/learning/time-patterns")
    async def get_time_patterns(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        by_capability: Dict[str, Dict[str, Dict[str, int]]] = {}
        for time_key, stats in director.learning_loop.time_stats.items():
            parts = time_key.split(":")
            if len(parts) < 3:
                continue
            capability_name = parts[1]
            time_bucket = parts[-1]
            by_capability.setdefault(capability_name, {})
            by_capability[capability_name].setdefault(time_bucket, {"successes": 0, "failures": 0})
            by_capability[capability_name][time_bucket]["successes"] += stats["successes"]
            by_capability[capability_name][time_bucket]["failures"] += stats["failures"]

        result = {}
        for capability, buckets in by_capability.items():
            result[capability] = {}
            for bucket, stats in buckets.items():
                total = stats["successes"] + stats["failures"]
                result[capability][bucket] = {
                    "successes": stats["successes"],
                    "failures": stats["failures"],
                    "success_rate": round(stats["successes"] / total, 3) if total > 0 else None,
                    "total": total,
                }

        return {
            "current_time_context": director.learning_loop._get_time_context(),
            "current_day_context": director.learning_loop._get_day_context(),
            "patterns": result,
        }

    @app.get("/learning/failures")
    async def get_recent_failures(
        request: Request,
        limit: int = 50,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        recent = [s for s in director.learning_loop.signals if s.outcome == "failure"]
        recent = list(reversed(recent))[:limit]
        return {
            "total_recent_failures": len(recent),
            "failures": [
                {
                    "capability": s.capability,
                    "sector": s.sector.value,
                    "timestamp": s.timestamp.isoformat(),
                    "error": s.error_type,
                    "duration_ms": round(s.duration_ms, 1),
                    "context": s.context,
                    "target": s.context.get("target") if isinstance(s.context, dict) else None,
                    "error_class": s.context.get("error_class") if isinstance(s.context, dict) else None,
                }
                for s in recent
            ],
        }

    @app.get("/learning/verification")
    async def get_verification_report(
        request: Request,
        limit: int = 50,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Show recent VERIFIED vs INEFFECTIVE outcomes."""
        await _require_auth(request, credentials)
        platform_decisions = [
            decision for decision in director.decisions
            if director._is_process_global_decision_record(safe(asdict(decision)))
        ]
        verified = [
            safe(asdict(d)) for d in platform_decisions
            if d.outcome == "verified"
        ][-limit:]
        ineffective = [
            safe(asdict(d)) for d in platform_decisions
            if d.outcome == "ineffective"
        ][-limit:]
        total_verified = len([d for d in platform_decisions if d.outcome == "verified"])
        total_ineffective = len([d for d in platform_decisions if d.outcome == "ineffective"])
        return {
            "verified_count": total_verified,
            "ineffective_count": total_ineffective,
            "verified_recent": verified,
            "ineffective_recent": ineffective,
            "effective_rate": (
                total_verified / (total_verified + total_ineffective)
                if (total_verified + total_ineffective) > 0 else None
            ),
        }

    @app.get("/learning/targets")
    async def get_learning_targets(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        targets = []
        for tkey, count in director.learning_loop.target_failure_counts.items():
            if ":" not in tkey:
                continue
            capability, target = tkey.split(":", 1)
            last_error = director.learning_loop.target_last_error.get(tkey, "UNKNOWN")
            targets.append({
                "capability": capability,
                "target": target,
                "failure_count": count,
                "last_error_class": last_error,
                "is_permanent_error": last_error in LearningLoop.PERMANENT_ERROR_CLASSES,
                "would_skip": count >= 3 or last_error in LearningLoop.PERMANENT_ERROR_CLASSES,
            })
        targets.sort(key=lambda x: (x["capability"], x["target"]))
        return {"total_targets": len(targets), "targets": targets}

    @app.get("/learning/slowest")
    async def get_slowest_capabilities(
        request: Request,
        limit: int = 10,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        durations = []
        for capability in director.learning_loop.duration_stats.keys():
            avg_ms = director.learning_loop.get_avg_duration_ms(capability)
            if avg_ms is not None:
                durations.append({
                    "capability": capability,
                    "avg_duration_ms": round(avg_ms, 1),
                    "sample_size": len(director.learning_loop.duration_stats[capability]),
                })
        durations.sort(key=lambda x: x["avg_duration_ms"], reverse=True)
        return {"total_tracked": len(durations), "slowest": durations[:limit]}

    @app.post("/learning/reset/{capability}")
    async def reset_capability_learning(
        capability: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        _require_platform_scope(request)
        director.learning_loop.capability_stats.pop(capability, None)
        director.learning_loop.duration_stats.pop(capability, None)
        director.learning_loop.failure_patterns.pop(capability, None)
        keys_to_remove = [
            k for k in director.learning_loop.context_stats.keys()
            if k.endswith(f":{capability}") or f":{capability}:" in k
        ]
        for k in keys_to_remove:
            del director.learning_loop.context_stats[k]
        time_keys_to_remove = [
            k for k in director.learning_loop.time_stats.keys()
            if f":{capability}:" in k
        ]
        for k in time_keys_to_remove:
            del director.learning_loop.time_stats[k]
        target_keys_to_remove = [
            k for k in director.learning_loop.target_failure_counts.keys()
            if k.startswith(f"{capability}:")
        ]
        for k in target_keys_to_remove:
            del director.learning_loop.target_failure_counts[k]
            director.learning_loop.target_last_error.pop(k, None)
        director.learning_loop.signals = type(director.learning_loop.signals)(
            [s for s in director.learning_loop.signals if s.capability != capability],
            maxlen=director.learning_loop.signals.maxlen or 1000,
        )
        log.info("Learning reset for capability: %s", capability)
        return {
            "ok": True,
            "capability": capability,
            "message": f"Learning data cleared for {capability}",
        }

    # ── OODA Introspection ───────────────────────────────────────────

    async def _get_autonomous_loop():
        try:
            from core.autonomous_loop import get_autonomous_loop
            return await get_autonomous_loop()
        except Exception:
            return None

    @app.get("/ooda/state")
    async def get_ooda_state(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        loop = await _get_autonomous_loop()
        if loop is None:
            return {"ok": False, "status": "unavailable", "message": "Autonomous Loop is not running in this process."}
        try:
            return {"ok": True, "state": loop.get_ooda_state()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/ooda/world-model")
    async def get_world_model(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        loop = await _get_autonomous_loop()
        if loop is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "world_model": loop.get_world_model()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/ooda/priorities")
    async def get_ooda_priorities(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        loop = await _get_autonomous_loop()
        if loop is None:
            return {"ok": False, "status": "unavailable"}
        try:
            priorities = dict(sorted(
                loop._observation_priorities.items(),
                key=lambda x: x[1],
                reverse=True,
            ))
            return {"ok": True, "priorities": priorities}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/ooda/action-preferences")
    async def get_ooda_action_preferences(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        loop = await _get_autonomous_loop()
        if loop is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "preferences": loop.get_action_preferences()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/ooda/causal-insights")
    async def get_ooda_causal_insights(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        loop = await _get_autonomous_loop()
        if loop is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "insights": loop.get_causal_insights()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/ooda/learner-report")
    async def get_ooda_learner_report(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        loop = await _get_autonomous_loop()
        if loop is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "report": loop.get_learner_report()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/ooda/intelligence-report")
    async def get_ooda_intelligence_report(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        loop = await _get_autonomous_loop()
        if loop is None:
            return {"ok": False, "status": "unavailable"}
        try:
            report = await loop.get_intelligence_report()
            return {"ok": True, "report": report}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    # ── Meta Engine Introspection ────────────────────────────────────

    async def _get_meta_engine():
        try:
            from services.meta_engine import meta_engine
            return meta_engine
        except Exception:
            return None

    @app.get("/meta/status")
    async def get_meta_status(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        meta = await _get_meta_engine()
        if meta is None:
            return {"ok": False, "status": "unavailable", "message": "Meta Engine not initialized in this process."}
        try:
            return {"ok": True, "status": meta.get_status()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/meta/impact")
    async def get_meta_impact(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        meta = await _get_meta_engine()
        if meta is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "impact": meta.get_impact_assessment()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/meta/topology")
    async def get_meta_topology(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        meta = await _get_meta_engine()
        if meta is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "topology": meta.get_topology()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/meta/root-cause")
    async def get_meta_root_cause(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        meta = await _get_meta_engine()
        if meta is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "root_cause": meta.get_root_cause()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/meta/cascading")
    async def get_meta_cascading(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        meta = await _get_meta_engine()
        if meta is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "predictions": meta.get_cascading_predictions()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/meta/recovery-plans")
    async def get_meta_recovery_plans(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        meta = await _get_meta_engine()
        if meta is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "plans": meta.get_recovery_plans()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/meta/alerts")
    async def get_meta_alerts(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        meta = await _get_meta_engine()
        if meta is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "alerts": meta.get_alerts()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/meta/incidents")
    async def get_meta_incidents(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        meta = await _get_meta_engine()
        if meta is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "incidents": meta.get_incidents()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/meta/learning/report")
    async def get_meta_learning_report(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None):
        await _require_auth(request, credentials)
        meta = await _get_meta_engine()
        if meta is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "report": meta.get_learning_report()}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/meta/learning/engine/{engine_name}")
    async def get_meta_engine_pattern(
        engine_name: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        meta = await _get_meta_engine()
        if meta is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "pattern": meta.get_engine_pattern(engine_name)}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    @app.get("/meta/engine/{engine_name}")
    async def get_meta_engine_report(
        engine_name: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        meta = await _get_meta_engine()
        if meta is None:
            return {"ok": False, "status": "unavailable"}
        try:
            return {"ok": True, "report": meta.get_engine_report(engine_name)}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)[:300]}


    @app.get("/platform-state")
    async def get_platform_state(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Read the authoritative platform snapshot; tenant scopes are denied."""
        await _require_auth(request, credentials)
        _require_platform_scope(request)
        context = getattr(request.state, "request_context", None)
        # A tenant role (including workspace owner/admin) is never sufficient
        # for platform-wide state. Only the trusted platform/species privilege
        # or a separately authenticated platform token may read this snapshot.
        if context is not None and not getattr(context, "species_privileges", False):
            raise HTTPException(
                status_code=403,
                detail="Platform State requires platform operator privileges",
            )
        try:
            from services.supabase import get_service_client_from_settings
            from core.platform_state_reader import PlatformStateReader

            client = await asyncio.to_thread(get_service_client_from_settings)
            snapshot = await PlatformStateReader(client).get_snapshot()
        except Exception:
            log.warning("Platform State read unavailable", exc_info=True)
            raise HTTPException(
                status_code=503,
                detail="Platform State is temporarily unavailable",
            )
        if snapshot is None:
            return {
                "status": "uninitialized",
                "scope_type": "platform",
                "scope_id": "platform",
                "revision": 0,
                "services": [],
                "capabilities": [],
            }
        return {
            "status": "available",
            "scope_type": snapshot.scope_type,
            "scope_id": snapshot.scope_id,
            "revision": snapshot.revision,
            "schema_version": snapshot.schema_version,
            "updated_at": snapshot.updated_at.isoformat(),
            "services": [
                {
                    "service_id": item.service_id,
                    "owner": item.owner,
                    "readiness": item.readiness.value,
                    "observed_at": item.observed_at.isoformat() if item.observed_at else None,
                    "source_version": item.source_version,
                    "dependencies": list(item.dependencies),
                    "capabilities": list(item.capabilities),
                    "critical": item.critical,
                    "reason": item.reason,
                    "evidence": [
                        {
                            "source": evidence.source,
                            "observed_at": evidence.observed_at.isoformat(),
                            "source_version": evidence.source_version,
                            "correlation_id": evidence.correlation_id,
                            "reference": evidence.reference,
                        }
                        for evidence in item.evidence
                    ],
                }
                for item in snapshot.services
            ],
            "capabilities": [
                {
                    "capability_id": item.capability_id,
                    "owner_service": item.owner_service,
                    "readiness": item.readiness.value,
                    "observed_at": item.observed_at.isoformat() if item.observed_at else None,
                    "reason": item.reason,
                }
                for item in snapshot.capabilities
            ],
        }

    from .workload_identity_api import install_director_workload_identity
    install_director_workload_identity(app, redis_client=redis_client)

    from .skills.api import register_skill_routes
    register_skill_routes(
        app,
        director=director,
        require_auth=_require_auth,
        require_workspace_mission=_require_workspace_mission,
        require_human_operator=_require_human_workspace_operator,
        get_runtime=_get_mission_runtime,
    )

    from .mcp_routes import register_director_mcp_routes
    register_director_mcp_routes(
        app,
        director=director,
        get_runtime=_get_mission_runtime,
    )

    return app


# ═══════════════════════════════════════════════════════════════════════════
# SINGLETON
# ═══════════════════════════════════════════════════════════════════════════

director: Optional[Director] = None
_lock = asyncio.Lock()


async def init_director(supabase_client=None, auto_start: bool = True, strategic_planner=None) -> Director:
    global director
    async with _lock:
        if director is None:
            director = Director(supabase_client=supabase_client, strategic_planner=strategic_planner)
        elif strategic_planner is not None:
            director.strategic_planner = strategic_planner
        if auto_start and not director.running:
            await director.start()
    return director


async def get_director() -> Optional[Director]:
    return director


async def shutdown_director() -> None:
    global director
    if director is not None:
        await director.stop()
        director = None


# ═══════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="Kanyoza Director")
    parser.add_argument("--api", action="store_true", help="Run as API server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args()

    d = Director()

    if args.api:
        import uvicorn
        app = create_app(d)

        async def _startup():
            await d.start()

        @app.on_event("startup")
        async def _on_startup():
            await _startup()

        @app.on_event("shutdown")
        async def _on_shutdown():
            await d.stop()

        uvicorn.run(app, host=args.host, port=args.port)
    else:
        async def _run():
            await d.start()
            try:
                while d.running:
                    await asyncio.sleep(5)
            except KeyboardInterrupt:
                await d.stop()

        asyncio.run(_run())


if __name__ == "__main__":
    main()


__all__ = [
    "create_app",
    "director",
    "init_director",
    "get_director",
    "shutdown_director",
]
