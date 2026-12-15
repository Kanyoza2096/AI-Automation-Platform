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
from datetime import datetime, timedelta, timezone
import hmac
import hashlib
import json
import logging
import math
import os
import re
from typing import Dict, Mapping, Optional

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
from pydantic import BaseModel, Field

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
from .orchestration.recovery_summary import summarize_recovery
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


class DomainOnboardingBody(BaseModel):
    description: str = Field(..., min_length=1, max_length=50000)
    business_type: Optional[str] = Field(default=None, max_length=128)
    industry: Optional[str] = Field(default=None, max_length=128)
    declared_capabilities: list[str] = Field(default_factory=list, max_length=64)
    evidence_refs: list[str] = Field(default_factory=list, max_length=20)


class MultiOrganisationWorkspaceRegistrationBody(BaseModel):
    policy_version: str = Field(..., min_length=1, max_length=128)


class CrossTenantResourceBindingBody(BaseModel):
    resource_type: str = Field(..., pattern="^mission$")
    resource_id: str = Field(..., min_length=1, max_length=128)


class CrossTenantGrantCreateBody(BaseModel):
    target_tenant_id: str = Field(..., min_length=1, max_length=128)
    target_workspace_id: str = Field(..., min_length=1, max_length=128)
    resource_type: str = Field(..., pattern="^mission$")
    resource_id: str = Field(..., min_length=1, max_length=128)
    reason: str = Field(..., min_length=3, max_length=500)
    ttl_seconds: int = Field(default=3600, ge=60, le=604800)
    decision_id: str = Field(..., min_length=1, max_length=128)


class CrossTenantGrantRevokeBody(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)


class ControlledAutonomyPolicyBody(BaseModel):
    level: str = Field(..., pattern="^L[0-3]$")
    risk_ceiling: str = Field(..., pattern="^(low|medium|high|critical)$")
    policy_version: str = Field(..., min_length=1, max_length=128)
    expires_at: str = Field(..., min_length=20, max_length=64)
    enabled: bool = True
    allowed_actions: list[str] = Field(..., min_length=1, max_length=100)
    expected_revision: Optional[int] = Field(default=None, ge=1)


class ControlledAutonomyRevokeBody(BaseModel):
    expected_revision: int = Field(..., ge=1)
    reason: str = Field(..., min_length=3, max_length=500)


class CrossDomainCertificationCaseBody(BaseModel):
    task_id: str = Field(..., min_length=1, max_length=128)
    domain_key: str = Field(..., min_length=1, max_length=128)
    capability: str = Field(..., min_length=1, max_length=128)
    evidence_refs: list[str] = Field(..., min_length=1, max_length=20)
    verification_id: str = Field(..., min_length=1, max_length=128)
    action_contract_ref: Optional[str] = Field(default=None, max_length=128)


class CrossDomainCertificationBody(BaseModel):
    mission_id: str = Field(..., min_length=1, max_length=128)
    cases: list[CrossDomainCertificationCaseBody] = Field(..., min_length=1, max_length=12)
    staging_evidence_refs: list[str] = Field(..., min_length=1, max_length=20)
    staging_verification_id: str = Field(..., min_length=1, max_length=128)
    operator_acceptance: str = Field(..., min_length=8, max_length=1000)
    operator_acceptance_evidence_ref: str = Field(..., min_length=1, max_length=128)
    failure_injection: bool = False
    rollback_evidence_ref: Optional[str] = Field(default=None, max_length=128)
    rollback_verification_id: Optional[str] = Field(default=None, max_length=128)


class DomainShadowCertificationBody(BaseModel):
    mission_id: str = Field(..., min_length=1, max_length=128)
    verification_id: str = Field(..., min_length=1, max_length=128)


class OrganisationalMemoryWriteBody(BaseModel):
    mission_id: str = Field(..., min_length=1, max_length=128)
    task_id: str = Field(..., min_length=1, max_length=128)
    kind: str = Field(..., pattern="^(context|goal|knowledge|outcome)$")
    content: str = Field(..., min_length=1, max_length=4000)
    evidence_refs: list[str] = Field(..., min_length=1, max_length=20)
    supersedes: Optional[str] = Field(default=None, min_length=1, max_length=128)


class OrganisationalGoalWriteBody(BaseModel):
    mission_id: str = Field(..., min_length=1, max_length=128)
    task_id: str = Field(..., min_length=1, max_length=128)
    metric: str = Field(..., min_length=1, max_length=128)
    target: float
    actual: float
    evidence_refs: list[str] = Field(..., min_length=1, max_length=20)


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


class MissionWorkerWaveReconciliationBody(BaseModel):
    reason: str = Field(..., min_length=1, max_length=1000)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=8, max_length=128)


class MissionWorkerWaveBatchReconciliationBody(MissionWorkerWaveReconciliationBody):
    max_waves: int = Field(5, ge=1, le=25)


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
    one-time DPoP proof. This helper is used only by the advisory swarm
    assessment and bounded worker-wave routes; it grants no task approval,
    governed execution, publishing, deployment or external-action authority.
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


def create_app(director: Director, *, redis_client=None):
    """Create FastAPI app with full authentication."""
    from fastapi import FastAPI, HTTPException
    from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
    from pydantic import BaseModel, Field
    from dataclasses import asdict

    app = FastAPI(title="Kanyoza Director", version=director.VERSION)
    security = HTTPBearer(auto_error=False)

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
            r"/missions/[^/]{1,128}/orchestration/(?:swarm/assess|worker-wave)",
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

            try:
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
            # Evidence must be registered by a trusted evidence source before a
            # verification reference can satisfy completion. An empty registry
            # is intentional fail-closed state, not a permissive default.
            evidence_registry = EvidenceRegistry(
                verification_authority=verification_authority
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
        from .evidence_verification import TRUSTED_EVIDENCE_SOURCE_CONNECTED

        authority = getattr(runtime, "verification_authority", None)
        registry = getattr(runtime, "evidence_registry", None)
        trusted_keys = bool(
            authority is not None
            and getattr(authority, "has_trusted_verifiers", False)
        )
        trusted_evidence_source = bool(TRUSTED_EVIDENCE_SOURCE_CONNECTED)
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
            return {
                "workspace_id": workspace_id,
                "proposal": rows[0],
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
                if not description or not capability:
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
                derived_inputs[agent_id] = {
                    "task_id": str(task_row.get("id") or task_id),
                    "capability": capability,
                    "success_criteria": criteria,
                    "depends_on": depends_on,
                    **safe_preview,
                }
            from .orchestration.worker_loop import run_spawned_wave
            result = await run_spawned_wave(runtime, mission_id=mission_id, workspace_id=workspace_id,
                agent_ids=body.agent_ids, objectives=derived_objectives, inputs_by_agent=derived_inputs,
                idempotency_prefix=body.idempotency_prefix, correlation_id=body.correlation_id,
                timeout_seconds=body.timeout_seconds, director_id=_trusted_actor(request))
            return {"accepted": True, **result}
        except HTTPException:
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except Exception as exc:
            log.warning("Director bounded worker wave failed: %s", type(exc).__name__)
            raise HTTPException(503, "Bounded worker wave could not be confirmed") from exc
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
            derived_inputs = {
                "task_id": task_id,
                "capability": capability,
                "success_criteria": criteria,
                "depends_on": depends_on,
            }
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

    def _organisational_intelligence_service():
        runtime = _get_mission_runtime()
        from services.supabase import supabase_service
        from .organisational_intelligence import PersistentOrganisationalIntelligence
        from .organisational_intelligence_store import (
            SupabaseOrganisationalIntelligenceStore,
        )

        client = getattr(supabase_service, "service_client", None)
        if client is None:
            raise HTTPException(503, "Organisational intelligence storage is unavailable")
        try:
            store = SupabaseOrganisationalIntelligenceStore(client)
            return PersistentOrganisationalIntelligence(
                store=store,
                evidence_registry=runtime.evidence_registry,
            )
        except Exception as exc:
            log.warning(
                "Organisational intelligence service unavailable: %s",
                type(exc).__name__,
            )
            raise HTTPException(503, "Organisational intelligence is not ready") from exc

    def _trusted_tenant_id(request, workspace_id: str) -> str:
        context = getattr(request.state, "request_context", None)
        tenant_id = str(getattr(context, "tenant_id", "") or "").strip()
        if not tenant_id:
            metadata = getattr(context, "metadata", None)
            if isinstance(metadata, dict):
                tenant_id = str(metadata.get("tenant_id") or "").strip()
        # Current KDO AuthIdentity has a trusted workspace binding but does not
        # yet carry a canonical organisation/tenant ID. Use a namespaced
        # workspace scope, never a caller-supplied tenant, until WP-14's durable
        # tenant identity provider is connected.
        return tenant_id or ("workspace:" + str(workspace_id))

    @app.post("/organisational-intelligence/memory")
    async def write_organisational_memory(
        body: OrganisationalMemoryWriteBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Persist verified organisational memory; caller booleans are never accepted."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        tenant_id = _trusted_tenant_id(request, workspace_id)
        runtime = _get_mission_runtime()
        try:
            task = await runtime.store.get_workspace_task(
                task_id=body.task_id,
                workspace_id=workspace_id,
                mission_id=body.mission_id,
            )
        except Exception as exc:
            raise HTTPException(503, "Memory evidence task state is unavailable") from exc
        if not isinstance(task, Mapping) or str(task.get("status") or "") not in {"completed", "verified"}:
            raise HTTPException(409, "Organisational memory requires a completed task in this workspace")
        service = _organisational_intelligence_service()
        from .organisational_intelligence import build_memory_record
        canonical = {
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "mission_id": body.mission_id,
            "task_id": body.task_id,
            "kind": body.kind,
            "content": body.content,
            "evidence_refs": list(body.evidence_refs),
            "supersedes": body.supersedes,
        }
        record_id = "orgmem_" + hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:32]
        record = build_memory_record(
            record_id=record_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            mission_id=body.mission_id,
            task_id=body.task_id,
            kind=body.kind,
            content=body.content,
            evidence_refs=tuple(body.evidence_refs),
            verified=True,
            supersedes=body.supersedes,
        )
        try:
            saved = await service.write(record)
        except Exception as exc:
            code = str(exc)
            status = 422 if "evidence" in code or "verified" in code else 503
            log.warning(
                "Organisational memory write rejected: %s",
                type(exc).__name__,
            )
            raise HTTPException(status, code[:180]) from exc
        return {
            **saved.to_dict(),
            "persistence": "confirmed",
            "authority": "none",
        }

    @app.get("/organisational-intelligence/memory")
    async def list_organisational_memory(
        request: Request,
        kind: Optional[str] = None,
        limit: int = 100,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        tenant_id = _trusted_tenant_id(request)
        if limit < 1 or limit > 500:
            raise HTTPException(422, "limit must be between 1 and 500")
        service = _organisational_intelligence_service()
        try:
            records = await service.query(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                kind=kind,
                limit=limit,
            )
        except Exception as exc:
            code = str(exc)
            status = 422 if "kind_invalid" in code else 503
            raise HTTPException(status, code[:180]) from exc
        return {
            "records": [item.to_dict() for item in records],
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "count": len(records),
            "execution_authority_granted": False,
        }

    @app.post("/organisational-intelligence/goals")
    async def record_organisational_goal(
        body: OrganisationalGoalWriteBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Record a measurable goal outcome only after WP-04 evidence validation."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        _trusted_human_actor(request)
        tenant_id = _trusted_tenant_id(request)
        runtime = _get_mission_runtime()
        try:
            task = await runtime.store.get_workspace_task(
                task_id=body.task_id,
                workspace_id=workspace_id,
                mission_id=body.mission_id,
            )
        except Exception as exc:
            raise HTTPException(503, "Goal outcome task state is unavailable") from exc
        if not isinstance(task, Mapping) or str(task.get("status") or "") not in {"completed", "verified"}:
            raise HTTPException(409, "Goal outcome requires a completed task in this workspace")
        service = _organisational_intelligence_service()
        from .organisational_intelligence import GoalOutcome
        canonical = {
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "mission_id": body.mission_id,
            "task_id": body.task_id,
            "metric": body.metric,
            "target": body.target,
            "actual": body.actual,
            "evidence_refs": list(body.evidence_refs),
        }
        goal_id = "orggoal_" + hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:32]
        outcome = GoalOutcome(
            goal_id=goal_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            mission_id=body.mission_id,
            task_id=body.task_id,
            metric=body.metric,
            target=body.target,
            actual=body.actual,
            evidence_refs=tuple(body.evidence_refs),
            verified=True,
        )
        try:
            saved = await service.record_goal(outcome)
        except Exception as exc:
            code = str(exc)
            status = 422 if "evidence" in code or "verified" in code else 503
            log.warning(
                "Organisational goal write rejected: %s",
                type(exc).__name__,
            )
            raise HTTPException(status, code[:180]) from exc
        return {
            **saved.to_dict(),
            "persistence": "confirmed",
            "authority": "none",
        }

    @app.get("/organisational-intelligence/goals")
    async def list_organisational_goals(
        request: Request,
        limit: int = 100,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        tenant_id = _trusted_tenant_id(request)
        if limit < 1 or limit > 500:
            raise HTTPException(422, "limit must be between 1 and 500")
        service = _organisational_intelligence_service()
        try:
            outcomes = await service.goals(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                limit=limit,
            )
        except Exception as exc:
            raise HTTPException(503, "Organisational goal history is unavailable") from exc
        return {
            "goals": [item.to_dict() for item in outcomes],
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "count": len(outcomes),
            "execution_authority_granted": False,
        }

    def _domain_profile_store():
        from services.supabase import supabase_service
        from .organisational_intelligence_store import (
            SupabaseOrganisationalIntelligenceStore,
        )
        client = getattr(supabase_service, "service_client", None)
        if client is None:
            raise HTTPException(503, "Domain profile storage is unavailable")
        try:
            return SupabaseOrganisationalIntelligenceStore(client)
        except Exception as exc:
            raise HTTPException(503, "Domain profile storage is unavailable") from exc

    def _domain_onboarding_service(runtime):
        from .domain_onboarding import DomainOnboardingService
        return DomainOnboardingService(
            verification_authority=runtime.verification_authority,
            evidence_registry=runtime.evidence_registry,
        )

    @app.post("/domain-onboarding/proposals")
    async def propose_workspace_domain(
        body: DomainOnboardingBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Persist a domain proposal; proposal never enables capabilities or execution."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor = _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        available_specialists = []
        available_capabilities = set()
        for engine_id, adapter in getattr(runtime.adapters, "_adapters", {}).items():
            for capability in getattr(adapter, "capabilities", ()) or ():
                capability_name = str(capability)
                available_capabilities.add(capability_name)
                available_specialists.append({
                    "engine_id": str(engine_id),
                    "capability": capability_name,
                })
        if body.evidence_refs:
            try:
                runtime.evidence_registry.validate_refs(
                    tuple(body.evidence_refs), workspace_id=workspace_id
                )
            except Exception as exc:
                raise HTTPException(422, "Domain provenance evidence is not independently verified") from exc
        service = _domain_onboarding_service(runtime)
        try:
            profile = service.propose(
                workspace_id=workspace_id,
                description=body.description,
                business_type=body.business_type or "",
                industry=body.industry or "",
                declared_capabilities=tuple(body.declared_capabilities),
                available_capabilities=tuple(sorted(available_capabilities)),
                available_specialists=tuple(available_specialists),
                evidence_refs=tuple(body.evidence_refs),
                source="trusted_operator_description",
            )
            saved = await _domain_profile_store().create_domain_profile(
                workspace_id=workspace_id,
                domain_key=profile.domain_key,
                profile=profile.to_dict(),
                updated_by=actor,
            )
        except Exception as exc:
            code = str(exc)
            status = 409 if "already_exists" in code else 422
            log.warning("Domain onboarding proposal rejected: %s", type(exc).__name__)
            raise HTTPException(status, code[:180]) from exc
        return {
            **saved["profile"],
            "profile_revision": saved["revision"],
            "persistence": "confirmed",
            "execution_authority_granted": False,
        }

    @app.get("/domain-onboarding/{domain_key}")
    async def get_workspace_domain_profile(
        domain_key: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        saved = await _domain_profile_store().get_domain_profile(
            workspace_id=workspace_id,
            domain_key=domain_key,
        )
        if saved is None:
            raise HTTPException(404, "Domain profile not found in this workspace")
        return {
            **saved["profile"],
            "profile_revision": saved["revision"],
            "updated_by": saved["updated_by"],
            "updated_at": saved.get("updated_at"),
            "execution_authority_granted": False,
        }

    @app.post("/domain-onboarding/{domain_key}/confirm")
    async def confirm_workspace_domain_profile(
        domain_key: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor = _require_human_workspace_operator(request, workspace_id)
        store = _domain_profile_store()
        saved = await store.get_domain_profile(
            workspace_id=workspace_id,
            domain_key=domain_key,
        )
        if saved is None:
            raise HTTPException(404, "Domain profile not found in this workspace")
        from .domain_onboarding import DomainOnboardingService, DomainProfile
        try:
            profile = DomainProfile.from_dict(saved["profile"])
            confirmed = DomainOnboardingService().confirm(
                profile, operator_id=actor
            )
            updated = await store.update_domain_profile(
                workspace_id=workspace_id,
                domain_key=domain_key,
                profile=confirmed.to_dict(),
                expected_revision=saved["revision"],
                updated_by=actor,
            )
        except Exception as exc:
            code = str(exc)
            status = 409 if "revision_conflict" in code or "already_confirmed" in code else 422
            raise HTTPException(status, code[:180]) from exc
        return {
            **updated["profile"],
            "profile_revision": updated["revision"],
            "persistence": "confirmed",
            "execution_authority_granted": False,
        }

    @app.post("/domain-onboarding/{domain_key}/shadow-certify")
    async def certify_workspace_domain_shadow_mission(
        domain_key: str,
        body: DomainShadowCertificationBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor = _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        saved = await _domain_profile_store().get_domain_profile(
            workspace_id=workspace_id,
            domain_key=domain_key,
        )
        if saved is None:
            raise HTTPException(404, "Domain profile not found in this workspace")
        try:
            mission = await runtime.store.get_mission(
                mission_id=body.mission_id,
                scope_type="workspace",
                workspace_id=workspace_id,
            )
        except Exception as exc:
            raise HTTPException(503, "Mission verification state is unavailable") from exc
        if mission is None:
            raise HTTPException(404, "Mission not found in this workspace")
        verification = runtime.evidence_registry.get_verification(body.verification_id)
        if verification is None:
            raise HTTPException(404, "Independent verification record not found")
        from .domain_onboarding import DomainProfile
        try:
            profile = DomainProfile.from_dict(saved["profile"])
            certified = _domain_onboarding_service(runtime).certify_shadow_mission(
                profile,
                mission_id=body.mission_id,
                mission_status=str(mission.get("status") or ""),
                verification=verification,
                evidence_refs=tuple(verification.evidence_refs),
                external_actions_authorized=False,
            )
            updated = await _domain_profile_store().update_domain_profile(
                workspace_id=workspace_id,
                domain_key=domain_key,
                profile=certified.to_dict(),
                expected_revision=saved["revision"],
                updated_by=actor,
            )
        except Exception as exc:
            code = str(exc)
            status = 409 if "revision_conflict" in code else 422
            raise HTTPException(status, code[:180]) from exc
        return {
            **updated["profile"],
            "profile_revision": updated["revision"],
            "persistence": "confirmed",
            "execution_authority_granted": False,
            "external_action_authority_granted": False,
        }

    def _registered_action_kernel_contract_refs() -> tuple[str, ...]:
        refs: set[str] = set()
        for capability in getattr(director, "capabilities", {}).values():
            handler = getattr(capability, "action_kernel_handler", None)
            kernel = getattr(handler, "__self__", None)
            registered = getattr(kernel, "registered_action_types", None)
            if callable(registered):
                refs.update(
                    str(value).strip()
                    for value in registered()
                    if str(value).strip()
                )
        return tuple(sorted(refs))

    @app.post("/cross-domain-certifications")
    async def certify_cross_domain_mission(
        body: CrossDomainCertificationBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Certify an integrated mission from signed task, staging and acceptance evidence."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor = _require_human_workspace_operator(request, workspace_id)
        runtime = _get_mission_runtime()
        store = _domain_profile_store()
        try:
            mission = await runtime.store.get_mission(
                mission_id=body.mission_id,
                scope_type="workspace",
                workspace_id=workspace_id,
            )
        except Exception as exc:
            raise HTTPException(503, "Mission certification state is unavailable") from exc
        if mission is None:
            raise HTTPException(404, "Mission not found in this workspace")
        if str(mission.get("status") or "") not in {"completed", "verified"}:
            raise HTTPException(409, "Cross-domain certification requires a completed mission")

        from .cross_domain_certification import (
            CertificationCase,
            CertificationRequest,
            CrossDomainCertification,
        )
        from .domain_onboarding import DomainProfile

        cases = []
        canonical_cases = []
        for item in body.cases:
            saved_profile = await store.get_domain_profile(
                workspace_id=workspace_id,
                domain_key=item.domain_key,
            )
            if saved_profile is None:
                raise HTTPException(409, "Every case requires a persisted workspace domain profile")
            profile = DomainProfile.from_dict(saved_profile["profile"])
            if (
                not profile.supported
                or not profile.operator_confirmed
                or profile.capability_gaps
                or item.capability not in profile.declared_capabilities
            ):
                raise HTTPException(409, "Every case requires a confirmed domain with the declared capability")
            try:
                task = await runtime.store.get_workspace_task(
                    task_id=item.task_id,
                    workspace_id=workspace_id,
                    mission_id=body.mission_id,
                )
            except Exception as exc:
                raise HTTPException(503, "Mission task certification state is unavailable") from exc
            if task is None:
                raise HTTPException(404, "Certification task not found in this mission")
            task_payload = task.get("payload") if isinstance(task, dict) else None
            if (
                str(task.get("status") or "") not in {"completed", "verified"}
                or not isinstance(task_payload, dict)
                or str(task_payload.get("capability") or "") != item.capability
            ):
                raise HTTPException(409, "Certification case must match a completed mission task and capability")
            verification = runtime.evidence_registry.get_verification(item.verification_id)
            if verification is None:
                raise HTTPException(422, "Case verification record is unavailable")
            claim = None
            for ref in item.evidence_refs:
                evidence = runtime.evidence_registry.get_evidence(ref)
                provenance = getattr(evidence, "provenance", {}) or {}
                candidate = provenance.get("certification_case")
                if isinstance(candidate, dict):
                    claim = candidate
                    break
            if (
                not isinstance(claim, dict)
                or str(claim.get("case_id") or "") != item.task_id
                or str(claim.get("domain") or "") != item.domain_key
                or str(claim.get("capability") or "") != item.capability
            ):
                raise HTTPException(422, "Case evidence does not contain a bound domain/capability outcome")
            case = CertificationCase(
                case_id=item.task_id,
                domain=item.domain_key,
                capability=item.capability,
                expected=str(claim.get("expected") or ""),
                actual=str(claim.get("actual") or ""),
                verification_result=str(verification.result),
                independent=bool(verification.independent),
                evidence_refs=tuple(item.evidence_refs),
                external_action=bool(item.action_contract_ref),
                action_contract_ref=item.action_contract_ref,
                verification=verification,
            )
            cases.append(case)
            canonical_cases.append({
                "task_id": item.task_id,
                "domain_key": item.domain_key,
                "capability": item.capability,
                "evidence_refs": list(item.evidence_refs),
                "verification_id": item.verification_id,
                "action_contract_ref": item.action_contract_ref,
            })

        staging_verification = runtime.evidence_registry.get_verification(
            body.staging_verification_id
        )
        if staging_verification is None:
            raise HTTPException(422, "Staging verification record is unavailable")
        rollback_verification = (
            runtime.evidence_registry.get_verification(body.rollback_verification_id)
            if body.rollback_verification_id else None
        )
        if body.failure_injection and (
            not body.rollback_evidence_ref
            or not rollback_verification
            or body.rollback_evidence_ref not in body.staging_evidence_refs
        ):
            raise HTTPException(422, "Failure-injection certification requires signed rollback evidence")
        action_contract_refs = _registered_action_kernel_contract_refs()
        certification = CrossDomainCertification(
            verification_authority=runtime.verification_authority,
            evidence_registry=runtime.evidence_registry,
            action_contract_refs=action_contract_refs,
        )
        certification_request = CertificationRequest(
            workspace_id=workspace_id,
            mission_id=body.mission_id,
            cases=tuple(cases),
            staging_evidence_refs=tuple(body.staging_evidence_refs),
            operator_acceptance=body.operator_acceptance,
            rollback_recorded=bool(body.rollback_evidence_ref and rollback_verification),
            failure_injection=body.failure_injection,
            staging_verification=staging_verification,
            operator_acceptance_by=actor,
            operator_acceptance_evidence_ref=body.operator_acceptance_evidence_ref,
            rollback_evidence_ref=body.rollback_evidence_ref or "",
            rollback_verification=rollback_verification,
        )
        result = certification.certify(certification_request)
        canonical_request = {
            "workspace_id": workspace_id,
            "mission_id": body.mission_id,
            "cases": canonical_cases,
            "staging_evidence_refs": list(body.staging_evidence_refs),
            "staging_verification_id": body.staging_verification_id,
            "operator_acceptance_sha256": "sha256:" + hashlib.sha256(
                body.operator_acceptance.strip().encode("utf-8")
            ).hexdigest(),
            "operator_acceptance_evidence_ref": body.operator_acceptance_evidence_ref,
            "operator_acceptance_by": actor,
            "failure_injection": body.failure_injection,
            "rollback_evidence_ref": body.rollback_evidence_ref,
            "rollback_verification_id": body.rollback_verification_id,
        }
        request_fingerprint = hashlib.sha256(
            json.dumps(canonical_request, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        certification_id = "cert_" + hashlib.sha256(
            f"{workspace_id}|{body.mission_id}|{request_fingerprint}".encode("utf-8")
        ).hexdigest()[:32]
        payload = {
            **result.to_dict(),
            "certification_id": certification_id,
            "request_fingerprint": request_fingerprint,
            "created_by": actor,
            "execution_authority_granted": False,
        }
        try:
            saved = await store.save_cross_domain_certification(
                certification_id=certification_id,
                workspace_id=workspace_id,
                mission_id=body.mission_id,
                request_fingerprint=request_fingerprint,
                certified=result.certified,
                payload=payload,
                created_by=actor,
            )
        except Exception as exc:
            code = str(exc)
            status = 409 if "already_recorded" in code else 503
            raise HTTPException(status, code[:180]) from exc
        return {
            **saved["payload"],
            "persistence": "confirmed",
            "created_at": saved.get("created_at"),
        }

    @app.get("/cross-domain-certifications/{mission_id}")
    async def get_cross_domain_certification(
        mission_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        saved = await _domain_profile_store().get_cross_domain_certification(
            workspace_id=workspace_id,
            mission_id=mission_id,
        )
        if saved is None:
            raise HTTPException(404, "Cross-domain certification not found in this workspace")
        return {
            **saved["payload"],
            "created_by": saved["created_by"],
            "created_at": saved.get("created_at"),
            "persistence": "confirmed",
        }

    def _require_human_workspace_admin(request, workspace_id: str) -> str:
        actor = _require_human_workspace_operator(request, workspace_id)
        context = getattr(request.state, "request_context", None)
        role = str(getattr(context, "role", "viewer") or "viewer").strip().lower()
        platform_role = str(
            getattr(context, "platform_role", "") or ""
        ).strip().lower()
        if role not in {"admin", "owner"} and platform_role != "super_admin":
            raise HTTPException(403, "A workspace admin or owner is required")
        return actor

    def _controlled_autonomy_policy_store():
        from services.supabase import supabase_service
        from .controlled_autonomy_store import SupabaseControlledAutonomyPolicyStore
        client = getattr(supabase_service, "service_client", None)
        if client is None:
            raise HTTPException(503, "Controlled autonomy policy storage is unavailable")
        try:
            return SupabaseControlledAutonomyPolicyStore(client)
        except Exception as exc:
            raise HTTPException(503, "Controlled autonomy policy storage is unavailable") from exc

    @app.get("/controlled-autonomy/policy")
    async def get_controlled_autonomy_policy(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        saved = await _controlled_autonomy_policy_store().get(workspace_id)
        if saved is None:
            return {
                "configured": False,
                "workspace_id": workspace_id,
                "execution_authority_granted": False,
            }
        return {
            "configured": True,
            **saved,
            "execution_authority_granted": False,
            "approval_authority": "canonical_action_kernel_decision_gate",
        }

    @app.post("/controlled-autonomy/policy")
    async def configure_controlled_autonomy_policy(
        body: ControlledAutonomyPolicyBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor = _require_human_workspace_admin(request, workspace_id)
        actions = tuple(sorted(set(str(value).strip() for value in body.allowed_actions)))
        if any(not value for value in actions):
            raise HTTPException(422, "allowed_actions contains an empty action")
        registered = set(_registered_action_kernel_contract_refs())
        if not registered:
            raise HTTPException(503, "Canonical Action Kernel action contracts are unavailable")
        if not set(actions).issubset(registered):
            raise HTTPException(422, "Policy contains an unregistered Action Kernel action")
        try:
            expires_at = datetime.fromisoformat(body.expires_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(422, "expires_at must be an ISO-8601 timestamp") from exc
        now = datetime.now(timezone.utc)
        if expires_at.tzinfo is None or not now < expires_at <= now + timedelta(days=90):
            raise HTTPException(422, "expires_at must be in the next 90 days and include a timezone")
        policy = {
            "level": body.level,
            "risk_ceiling": body.risk_ceiling,
            "policy_version": body.policy_version,
            "expires_at": expires_at.astimezone(timezone.utc).isoformat(),
            "enabled": bool(body.enabled),
            "revoked": False,
        }
        store = _controlled_autonomy_policy_store()
        current = await store.get(workspace_id)
        try:
            if current is None:
                if body.expected_revision is not None:
                    raise HTTPException(409, "No existing policy matches expected_revision")
                saved = await store.create(
                    workspace_id=workspace_id,
                    policy=policy,
                    allowed_actions=list(actions),
                    updated_by=actor,
                )
            else:
                if body.expected_revision is None or body.expected_revision != current["revision"]:
                    raise HTTPException(409, "expected_revision is required and must match the current policy")
                if body.policy_version == current["policy"].get("policy_version"):
                    raise HTTPException(422, "policy_version must change when updating a policy")
                saved = await store.update(
                    workspace_id=workspace_id,
                    policy=policy,
                    allowed_actions=list(actions),
                    expected_revision=body.expected_revision,
                    updated_by=actor,
                )
        except HTTPException:
            raise
        except Exception as exc:
            code = str(exc)
            status = 409 if "already_configured" in code or "revision_conflict" in code else 503
            raise HTTPException(status, code[:180]) from exc
        return {
            "configured": True,
            **saved,
            "execution_authority_granted": False,
            "approval_authority": "canonical_action_kernel_decision_gate",
        }

    @app.post("/controlled-autonomy/policy/revoke")
    async def revoke_controlled_autonomy_policy(
        body: ControlledAutonomyRevokeBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor = _require_human_workspace_admin(request, workspace_id)
        store = _controlled_autonomy_policy_store()
        current = await store.get(workspace_id)
        if current is None:
            raise HTTPException(404, "Controlled autonomy policy is not configured")
        if current["revision"] != body.expected_revision:
            raise HTTPException(409, "expected_revision does not match current policy")
        policy = {
            **current["policy"],
            "enabled": False,
            "revoked": True,
            "revocation_reason": body.reason,
        }
        try:
            saved = await store.update(
                workspace_id=workspace_id,
                policy=policy,
                allowed_actions=current["allowed_actions"],
                expected_revision=body.expected_revision,
                updated_by=actor,
            )
        except Exception as exc:
            raise HTTPException(409, "Controlled autonomy policy revision conflict") from exc
        return {
            "configured": True,
            **saved,
            "execution_authority_granted": False,
            "approval_authority": "canonical_action_kernel_decision_gate",
        }

    @app.get("/command-center/truth")
    async def get_command_center_truth(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Return a workspace-scoped, source-backed, read-only operations snapshot."""
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        from .command_center_truth import CommandCenterReadModel

        observed_at = datetime.now(timezone.utc)
        model = CommandCenterReadModel(now=lambda: observed_at)

        # Director state: use the existing authoritative status projection and
        # expose only a small operational summary, not the raw internal object.
        try:
            raw_status = director.status()
            if not isinstance(raw_status, Mapping):
                raise ValueError("director_status_payload_invalid")
            director_payload = {
                "running": bool(director.running),
                "version": str(director.VERSION),
                "status": str(raw_status.get("status") or (
                    "running" if director.running else "stopped"
                )),
                "workspace_id": workspace_id,
            }
            model.publish(
                workspace_id=workspace_id,
                section="director",
                source="Director.status",
                payload=director_payload,
                observed_at=observed_at,
            )
        except Exception as exc:
            log.warning("Command-center Director status unavailable: %s", type(exc).__name__)
            model.publish(
                workspace_id=workspace_id,
                section="director",
                source="Director.status",
                payload=None,
                observed_at=observed_at,
            )

        # Capability inventory is the Director's existing catalogue. Summarise
        # it without implying that every listed capability is runtime-bound.
        try:
            catalog = director.capability_catalog()
            if not isinstance(catalog, Mapping):
                raise ValueError("director_capability_catalog_invalid")
            by_sector: dict[str, dict[str, int]] = {}
            issue_counts: dict[str, int] = {}
            ready = 0
            runtime_bound = 0
            for item in catalog.values():
                if not isinstance(item, Mapping):
                    continue
                sector = str(item.get("sector") or "unknown")
                sector_row = by_sector.setdefault(
                    sector, {"total": 0, "ready": 0, "runtime_bound": 0}
                )
                sector_row["total"] += 1
                is_ready = bool(item.get("ready"))
                is_bound = bool(item.get("runtime_binding_confirmed"))
                ready += int(is_ready)
                runtime_bound += int(is_bound)
                sector_row["ready"] += int(is_ready)
                sector_row["runtime_bound"] += int(is_bound)
                for issue in item.get("issues") or ():
                    issue_name = str(issue)
                    issue_counts[issue_name] = issue_counts.get(issue_name, 0) + 1
            model.publish(
                workspace_id=workspace_id,
                section="capabilities",
                source="Director.capability_catalog",
                payload={
                    "total": len(catalog),
                    "ready": ready,
                    "not_ready": max(0, len(catalog) - ready),
                    "runtime_bound": runtime_bound,
                    "runtime_binding_unconfirmed": max(0, len(catalog) - runtime_bound),
                    "by_sector": by_sector,
                    "issue_counts": issue_counts,
                },
                observed_at=observed_at,
            )
        except Exception as exc:
            log.warning("Command-center capability inventory unavailable: %s", type(exc).__name__)
            model.publish(
                workspace_id=workspace_id,
                section="capabilities",
                source="Director.capability_catalog",
                payload=None,
                observed_at=observed_at,
            )

        runtime = None
        try:
            runtime = _get_mission_runtime()
            mission_page = await runtime.store.list_workspace_missions(
                workspace_id=workspace_id,
                limit=100,
                offset=0,
            )
            missions = [
                item for item in (mission_page.get("missions") or ())
                if isinstance(item, Mapping)
            ]
            by_status: dict[str, int] = {}
            for mission in missions:
                status_value = str(mission.get("status") or "unknown")
                by_status[status_value] = by_status.get(status_value, 0) + 1
            model.publish(
                workspace_id=workspace_id,
                section="missions",
                source="MissionRuntimeStore.list_workspace_missions",
                payload={
                    "count": len(missions),
                    "by_status": by_status,
                    "has_more": bool(mission_page.get("has_more")),
                    "recent": [
                        {
                            "mission_id": str(item.get("mission_id") or ""),
                            "status": str(item.get("status") or "unknown"),
                            "phase": str(item.get("phase") or "unknown"),
                            "version": item.get("version"),
                            "updated_at": item.get("updated_at"),
                        }
                        for item in missions[:10]
                    ],
                },
                observed_at=observed_at,
            )
        except Exception as exc:
            log.warning("Command-center mission inventory unavailable: %s", type(exc).__name__)
            model.publish(
                workspace_id=workspace_id,
                section="missions",
                source="MissionRuntimeStore.list_workspace_missions",
                payload=None,
                observed_at=observed_at,
            )

        if runtime is not None:
            try:
                state_rows = await runtime.store.list_adaptive_learning_state(
                    workspace_id=workspace_id
                )
                signal_rows = await runtime.store.list_ooda_learning_signals(
                    workspace_id=workspace_id,
                    limit=500,
                )
                model.publish(
                    workspace_id=workspace_id,
                    section="learning",
                    source="MissionRuntimeStore.adaptive_learning_and_ooda",
                    payload={
                        "adaptive_state_count": len(state_rows),
                        "ooda_signal_count": len(signal_rows),
                        "learning_is_advisory": True,
                        "execution_authority_granted": False,
                    },
                    observed_at=observed_at,
                )
            except Exception as exc:
                log.warning("Command-center learning inventory unavailable: %s", type(exc).__name__)
                model.publish(
                    workspace_id=workspace_id,
                    section="learning",
                    source="MissionRuntimeStore.adaptive_learning_and_ooda",
                    payload=None,
                    observed_at=observed_at,
                )

            resource_controller = getattr(runtime, "resource_controller", None)
            if resource_controller is None:
                model.publish(
                    workspace_id=workspace_id,
                    section="resources",
                    source="MissionOrchestrationRuntime.resource_controller",
                    payload=None,
                    observed_at=observed_at,
                )
            else:
                model.publish(
                    workspace_id=workspace_id,
                    section="resources",
                    source="MissionOrchestrationRuntime.resource_controller",
                    payload={
                        "configured": True,
                        "durable": bool(getattr(resource_controller, "durable", False)),
                        "lease_ttl_seconds": int(
                            getattr(getattr(resource_controller, "_ttl", None), "total_seconds", lambda: 0)()
                        ),
                        "execution_authority_granted": False,
                    },
                    observed_at=observed_at,
                )
        else:
            for section_name, source_name in (
                ("learning", "MissionRuntimeStore.adaptive_learning_and_ooda"),
                ("resources", "MissionOrchestrationRuntime.resource_controller"),
            ):
                model.publish(
                    workspace_id=workspace_id,
                    section=section_name,
                    source=source_name,
                    payload=None,
                    observed_at=observed_at,
                )

        # Organisational memory is read from the same durable, tenant-fenced
        # store used by its write API. Only counts/kinds are exposed here.
        try:
            tenant_id = _trusted_tenant_id(request, workspace_id)
            intelligence = _organisational_intelligence_service()
            records = await intelligence.query(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                limit=100,
            )
            goals = await intelligence.goals(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                limit=100,
            )
            kinds: dict[str, int] = {}
            for record in records:
                kinds[record.kind] = kinds.get(record.kind, 0) + 1
            model.publish(
                workspace_id=workspace_id,
                section="organisational_intelligence",
                source="SupabaseOrganisationalIntelligenceStore",
                payload={
                    "memory_record_count": len(records),
                    "memory_by_kind": kinds,
                    "verified_goal_outcome_count": len(goals),
                    "records_are_evidence_gated": True,
                },
                observed_at=observed_at,
            )
        except Exception as exc:
            log.warning("Command-center organisational intelligence unavailable: %s", type(exc).__name__)
            model.publish(
                workspace_id=workspace_id,
                section="organisational_intelligence",
                source="SupabaseOrganisationalIntelligenceStore",
                payload=None,
                observed_at=observed_at,
            )

        return model.snapshot(workspace_id).to_dict()

    def _multi_org_identity_scope(request, workspace_id: str):
        context = getattr(request.state, "request_context", None)
        tenant_id = str(getattr(context, "tenant_id", None) or "").strip()
        raw_session_id = str(getattr(context, "session_id", None) or "").strip()
        raw_principal_id = str(getattr(context, "principal_id", "") or "").strip()
        session_expires_at = str(
            getattr(context, "session_expires_at", None) or ""
        ).strip()
        if (
            not tenant_id
            or not raw_session_id
            or not raw_principal_id
            or not session_expires_at
            or str(getattr(context, "workspace_id", "") or "") != workspace_id
            or str(getattr(context, "principal_type", "") or "") != "human"
            or str(getattr(context, "auth_method", "") or "") != "supabase_jwt"
            or bool(getattr(context, "species_privileges", False))
        ):
            raise HTTPException(
                403,
                "A canonical Supabase tenant identity and verified session binding are required",
            )
        try:
            expires_at = datetime.fromisoformat(
                session_expires_at.replace("Z", "+00:00")
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(403, "Verified Supabase session expiry is invalid") from exc
        if expires_at.tzinfo is None or expires_at <= datetime.now(timezone.utc):
            raise HTTPException(403, "Verified Supabase session is expired or invalid")

        # V8.3 keys principals and sessions globally; scope the local mirror
        # deterministically to tenant/workspace so one Supabase account can
        # legitimately belong to several organisations without cross-binding.
        scope = f"{tenant_id}|{workspace_id}"
        scoped_principal = "supabase:" + hashlib.sha256(
            f"{raw_principal_id}|{scope}".encode("utf-8")
        ).hexdigest()[:48]
        scoped_session = "supabase-session:" + hashlib.sha256(
            f"{raw_session_id}|{scoped_principal}|{scope}".encode("utf-8")
        ).hexdigest()[:48]

        platform = _get_multi_organisation_platform()
        authority = getattr(
            getattr(platform._boundary, "identity_verifier", None),
            "authority",
            None,
        )
        if authority is None:
            raise HTTPException(503, "Durable identity verifier is unavailable")
        from services.v83_identity_access_hardening import IdentityAccessViolation

        try:
            authority.validate_session(
                scoped_session,
                tenant_id,
                workspace_id,
                now=datetime.now(timezone.utc).isoformat(),
            )
        except IdentityAccessViolation as exc:
            # Only an absent record may be enrolled from this already-validated
            # Supabase JWT. Expired, revoked, tampered or scope-mismatched
            # sessions are never recreated.
            if str(exc) != "session_unknown":
                raise HTTPException(403, "Verified workspace session is not active") from exc
            try:
                existing_identity = authority.get_identity(scoped_principal)
                if existing_identity is None:
                    authority.register_identity(
                        scoped_principal,
                        tenant_id,
                        workspace_id,
                        assurance_level="supabase_jwt",
                    )
                elif (
                    existing_identity.tenant_id != tenant_id
                    or existing_identity.workspace_id != workspace_id
                ):
                    raise HTTPException(403, "Verified identity scope mismatch")
                authority.open_session(
                    scoped_session,
                    scoped_principal,
                    tenant_id,
                    workspace_id,
                    expires_at.astimezone(timezone.utc).isoformat(),
                )
                authority.validate_session(
                    scoped_session,
                    tenant_id,
                    workspace_id,
                    now=datetime.now(timezone.utc).isoformat(),
                )
            except HTTPException:
                raise
            except Exception as enroll_error:
                raise HTTPException(
                    503,
                    "Verified identity could not be persisted",
                ) from enroll_error
        return tenant_id, scoped_principal, scoped_session

    def _get_multi_organisation_platform():
        cached = getattr(app.state, "director_multi_organisation_platform", None)
        if cached is not None:
            return cached
        identity_path = str(
            os.environ.get("KDO_DIRECTOR_MULTI_ORG_IDENTITY_DB_PATH") or ""
        ).strip()
        isolation_path = str(
            os.environ.get("KDO_DIRECTOR_MULTI_ORG_ISOLATION_DB_PATH") or ""
        ).strip()
        resource_path = str(
            os.environ.get("KDO_DIRECTOR_MULTI_ORG_RESOURCE_LEDGER_PATH") or ""
        ).strip()
        integrity_key = str(
            os.environ.get("KDO_ISOLATION_INTEGRITY_KEY") or ""
        ).strip()
        if not all((identity_path, isolation_path, resource_path, integrity_key)):
            raise HTTPException(
                503,
                "Multi-organisation identity, isolation, integrity-key and resource-ledger stores are not configured",
            )
        try:
            from services.supabase import supabase_service
            from .multi_organisation import MultiOrganisationPlatform
            from .multi_organisation_store import SupabaseMultiOrganisationStore
            from .tenant_boundary import (
                DirectorTenantBoundary,
                IdentityAccessVerifier,
            )
            from services.v82_tenant_workspace_isolation import TenantWorkspaceIsolation
            from services.v83_identity_access_hardening import IdentityAccessHardening
            from .resource_governor import ResourceGovernor, SqliteResourceLedger

            service_client = getattr(supabase_service, "service_client", None)
            if service_client is None:
                raise RuntimeError("multi_organisation_service_role_client_required")
            identity_authority = IdentityAccessHardening(identity_path)
            isolation = TenantWorkspaceIsolation(isolation_path)
            if isolation.integrity_mode != "hmac_sha256":
                raise RuntimeError("multi_organisation_isolation_integrity_key_invalid")
            boundary = DirectorTenantBoundary(
                isolation,
                identity_verifier=IdentityAccessVerifier(identity_authority),
            )
            resource_ledger = SqliteResourceLedger(resource_path)
            governor = ResourceGovernor(resource_ledger, require_durable=True)
            store = SupabaseMultiOrganisationStore(service_client)
            platform = MultiOrganisationPlatform(
                boundary=boundary,
                governor=governor,
                identity_authority=identity_authority,
                require_durable=True,
                resource_ledger=resource_ledger,
                grant_store=store,
            )
            app.state.director_multi_organisation_platform = platform
            return platform
        except HTTPException:
            raise
        except Exception as exc:
            log.warning(
                "Multi-organisation subsystem is not ready: %s",
                type(exc).__name__,
            )
            raise HTTPException(
                503,
                "Multi-organisation subsystem is not ready",
            ) from exc

    def _cross_tenant_grant_payload(grant):
        return {
            "grant_id": grant.grant_id,
            "source_tenant_id": grant.source_tenant_id,
            "source_workspace_id": grant.source_workspace_id,
            "target_tenant_id": grant.target_tenant_id,
            "target_workspace_id": grant.target_workspace_id,
            "resource_type": grant.resource_type,
            "resource_id": grant.resource_id,
            "granted_by": grant.granted_by,
            "reason": grant.reason,
            "expires_at": grant.expires_at.isoformat(),
            "revoked": bool(grant.revoked),
            "execution_authority_granted": False,
        }

    @app.post("/multi-organisation/workspace")
    async def register_multi_organisation_workspace(
        body: MultiOrganisationWorkspaceRegistrationBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor_id = _require_human_workspace_admin(request, workspace_id)
        tenant_id, principal_id, session_id = _multi_org_identity_scope(
            request, workspace_id
        )
        platform = _get_multi_organisation_platform()
        try:
            registered = platform.register_authenticated(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                policy_version=body.policy_version,
                actor_id=actor_id,
                principal_id=principal_id,
                session_id=session_id,
            )
        except Exception as exc:
            code = str(exc)
            status = 409 if "already_registered" in code or "another_tenant" in code else 403
            raise HTTPException(status, code[:180]) from exc
        return {
            "tenant_id": registered.tenant_id,
            "workspace_id": registered.workspace_id,
            "policy_version": registered.policy_version,
            "enabled": registered.enabled,
            "persistence": "confirmed",
            "authority": "none",
        }

    @app.post("/multi-organisation/resources/bind")
    async def bind_multi_organisation_mission_resource(
        body: CrossTenantResourceBindingBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Bind an existing workspace mission after verifying its canonical identity."""
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor_id = _require_human_workspace_admin(request, workspace_id)
        tenant_id, principal_id, session_id = _multi_org_identity_scope(
            request, workspace_id
        )
        platform = _get_multi_organisation_platform()
        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=body.resource_id,
                workspace_id=workspace_id,
            )
        except Exception as exc:
            raise HTTPException(404, "Mission resource not found in this workspace") from exc
        if (
            snapshot.scope_type != "workspace"
            or snapshot.workspace_id != workspace_id
            or snapshot.mission_id != body.resource_id
        ):
            raise HTTPException(403, "Mission resource workspace scope mismatch")
        try:
            platform.bind_resource(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                principal_id=principal_id,
                session_id=session_id,
                resource_type=body.resource_type,
                resource_id=body.resource_id,
            )
        except Exception as exc:
            raise HTTPException(403, str(exc)[:180]) from exc
        return {
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "resource_type": body.resource_type,
            "resource_id": body.resource_id,
            "binding": "confirmed",
            "execution_authority_granted": False,
        }

    @app.post("/multi-organisation/cross-tenant-grants")
    async def create_multi_organisation_cross_tenant_grant(
        body: CrossTenantGrantCreateBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor_id = _require_human_workspace_admin(request, workspace_id)
        tenant_id, principal_id, session_id = _multi_org_identity_scope(
            request, workspace_id
        )
        platform = _get_multi_organisation_platform()
        canonical_parameters = {
            "source_tenant_id": tenant_id,
            "source_workspace_id": workspace_id,
            "target_tenant_id": body.target_tenant_id,
            "target_workspace_id": body.target_workspace_id,
            "resource_type": body.resource_type,
            "resource_id": body.resource_id,
            "reason": body.reason,
            "ttl_seconds": body.ttl_seconds,
        }
        try:
            # Granting cross-organisation access is a privilege change. Consume
            # the existing canonical DecisionGate decision, bound to this exact
            # workspace/action/parameter set, before writing the durable grant.
            from core.decision_gate import decision_gate

            decision_digest = hashlib.sha256(
                json.dumps(
                    canonical_parameters,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            decision_gate.consume_for_action(
                decision_id=body.decision_id,
                action_name="grant_cross_tenant",
                workspace_id=workspace_id,
                parameters=canonical_parameters,
                consumption_key="cross-tenant-grant:" + decision_digest,
            )
            grant = platform.grant_cross_tenant(
                source_tenant_id=tenant_id,
                source_workspace_id=workspace_id,
                target_tenant_id=body.target_tenant_id,
                target_workspace_id=body.target_workspace_id,
                resource_type=body.resource_type,
                resource_id=body.resource_id,
                granted_by=actor_id,
                reason=body.reason,
                grantor_actor_id=actor_id,
                grantor_principal_id=principal_id,
                grantor_session_id=session_id,
                ttl_seconds=body.ttl_seconds,
            )
        except Exception as exc:
            code = str(exc)
            status = 403 if "identity" in code or "resource_scope" in code else 409
            if "unavailable" in code or "durable" in code:
                status = 503
            raise HTTPException(status, code[:180]) from exc
        return {
            **_cross_tenant_grant_payload(grant),
            "persistence": "confirmed",
        }

    @app.get("/multi-organisation/cross-tenant-grants")
    async def list_multi_organisation_cross_tenant_grants(
        request: Request,
        limit: int = 100,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        tenant_id, _, _ = _multi_org_identity_scope(request, workspace_id)
        if limit < 1 or limit > 200:
            raise HTTPException(422, "limit must be between 1 and 200")
        platform = _get_multi_organisation_platform()
        try:
            grants = platform.list_cross_tenant_grants(
                source_tenant_id=tenant_id,
                source_workspace_id=workspace_id,
                limit=limit,
            )
        except Exception as exc:
            raise HTTPException(503, "Cross-tenant grant registry is unavailable") from exc
        return {
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "grants": [_cross_tenant_grant_payload(item) for item in grants],
            "count": len(grants),
            "execution_authority_granted": False,
        }

    @app.post("/multi-organisation/cross-tenant-grants/{grant_id}/revoke")
    async def revoke_multi_organisation_cross_tenant_grant(
        grant_id: str,
        body: CrossTenantGrantRevokeBody,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials, write=True)
        workspace_id = await _require_workspace_mission(request)
        actor_id = _require_human_workspace_admin(request, workspace_id)
        _, principal_id, session_id = _multi_org_identity_scope(request, workspace_id)
        platform = _get_multi_organisation_platform()
        try:
            revoked = platform.revoke_cross_tenant(
                grant_id,
                actor_id=actor_id,
                principal_id=principal_id,
                session_id=session_id,
                reason=body.reason,
            )
        except Exception as exc:
            code = str(exc)
            status = 403 if "identity" in code else 409
            if "unavailable" in code or "failed" in code:
                status = 503
            raise HTTPException(status, code[:180]) from exc
        if revoked.source_workspace_id != workspace_id:
            raise HTTPException(403, "Grant can only be revoked by its source workspace")
        return {
            **_cross_tenant_grant_payload(revoked),
            "persistence": "confirmed",
        }

    @app.get("/multi-organisation/cross-tenant-grants/{grant_id}/missions/{mission_id}")
    async def read_cross_tenant_mission_metadata(
        grant_id: str,
        mission_id: str,
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        """Read minimal mission metadata only after durable grant + identity checks."""
        await _require_auth(request, credentials)
        source_workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, source_workspace_id)
        source_tenant_id, principal_id, session_id = _multi_org_identity_scope(
            request, source_workspace_id
        )
        platform = _get_multi_organisation_platform()
        try:
            grant = platform.authorize_cross_tenant(
                grant_id,
                actor_id=_trusted_actor(request),
                principal_id=principal_id,
                session_id=session_id,
            )
        except Exception as exc:
            raise HTTPException(403, str(exc)[:180]) from exc
        if (
            grant.source_tenant_id != source_tenant_id
            or grant.source_workspace_id != source_workspace_id
            or grant.resource_type != "mission"
            or grant.resource_id != mission_id
        ):
            raise HTTPException(403, "Cross-tenant grant does not cover this mission")
        runtime = _get_mission_runtime()
        try:
            snapshot = await runtime.load_snapshot(
                mission_id=mission_id,
                workspace_id=grant.target_workspace_id,
            )
        except Exception as exc:
            raise HTTPException(404, "Granted mission is not available") from exc
        if (
            snapshot.scope_type != "workspace"
            or snapshot.workspace_id != grant.target_workspace_id
        ):
            raise HTTPException(403, "Granted mission workspace mismatch")
        return {
            "mission_id": snapshot.mission_id,
            "workspace_id": snapshot.workspace_id,
            "mission_status": snapshot.status,
            "mission_phase": snapshot.phase,
            "mission_version": snapshot.version,
            "task_count": len(snapshot.task_ids),
            "read_scope": "explicit_cross_tenant_grant",
            "authority": "none",
            "execution_authority_granted": False,
            "read_only": True,
        }

    @app.get("/multi-organisation/audit")
    async def get_multi_organisation_audit(
        request: Request,
        limit: int = 100,
        credentials: Optional[HTTPAuthorizationCredentials] = None,
    ):
        await _require_auth(request, credentials)
        workspace_id = await _require_workspace_mission(request)
        _require_human_workspace_operator(request, workspace_id)
        tenant_id, _, _ = _multi_org_identity_scope(request, workspace_id)
        if limit < 1 or limit > 200:
            raise HTTPException(422, "limit must be between 1 and 200")
        platform = _get_multi_organisation_platform()
        try:
            events = platform.audit_for_workspace(
                workspace_id=workspace_id,
                limit=limit,
            )
        except Exception as exc:
            raise HTTPException(503, "Multi-organisation audit is unavailable") from exc
        return {
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "events": [dict(item) for item in events],
            "count": len(events),
            "read_only": True,
            "execution_authority_granted": False,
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
