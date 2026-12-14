"""Durable per-job workflow checkpoint model.

A checkpoint is the durable evidence that an automation job's workflow
completed a prefix of its ordered steps. It is deliberately small: step
identity, the last completed step, the next step, bounded step context needed
to continue, a compare-and-set version, and the external-action state.

The checkpoint is *not* an orchestration engine. It is a conservative resume
cursor for the existing ``workflows.base.Workflow`` runner. A missing,
corrupt, mismatched, stale, or ambiguous checkpoint is never interpreted as
"start at step 1"; the caller must hold the job for reconciliation.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from pydantic import BaseModel, Field

CHECKPOINT_SCHEMA_VERSION = 1


class CheckpointStatus(str, enum.Enum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    HELD = "held"


class StepExecutionState(str, enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


class ExternalActionState(str, enum.Enum):
    """Durable side-effect state for a step that can mutate the external world."""

    NONE = "none"
    STARTING = "starting"
    HANDED_OFF = "handed_off"
    CONFIRMED = "confirmed"
    UNCERTAIN = "uncertain"
    FAILED_NOT_EXECUTED = "failed_not_executed"


class WorkflowCheckpoint(BaseModel):
    """Minimal durable resume cursor linked to one automation job."""

    checkpoint_id: str = Field(default_factory=lambda: f"chk_{uuid.uuid4().hex}")

    # ── Identity / tenancy ──────────────────────────────────────────────
    automation_job_id: str = Field(...)
    automation_job_pk: Optional[str] = Field(default=None)
    workspace_id: str = Field(...)
    brand_id: str = Field(...)
    workflow_name: str = Field(...)
    workflow_fingerprint: str = Field(...)
    execution_id: str = Field(default="")
    idempotency_key: Optional[str] = Field(default=None)

    # ── Schema / concurrency ────────────────────────────────────────────
    checkpoint_version: int = Field(default=CHECKPOINT_SCHEMA_VERSION)
    version: int = Field(default=1)
    status: CheckpointStatus = Field(default=CheckpointStatus.IN_PROGRESS)
    attempt_count: int = Field(default=0)

    # ── Ordered step identity ───────────────────────────────────────────
    step_order: list[str] = Field(default_factory=list)
    completed_steps: list[str] = Field(default_factory=list)
    last_completed_step: Optional[str] = Field(default=None)
    last_completed_index: int = Field(default=-1)
    next_step: Optional[str] = Field(default=None)
    next_step_index: int = Field(default=0)
    current_step_state: StepExecutionState = Field(default=StepExecutionState.PENDING)

    # ── Bounded continuation state (no secrets, no raw media bytes) ─────
    step_outputs: dict[str, Any] = Field(default_factory=dict)
    external_action_state: dict[str, str] = Field(default_factory=dict)

    # ── Hold / diagnostics ──────────────────────────────────────────────
    # These are generic, sanitized diagnostics for internal reconciliation.
    # They are never raw exception payloads and are not exposed by the
    # operational summary API.
    hold_reason: Optional[str] = Field(default=None)
    hold_code: Optional[str] = Field(default=None)
    last_error: Optional[str] = Field(default=None)
    last_error_code: Optional[str] = Field(default=None)

    # ── Timestamps ──────────────────────────────────────────────────────
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    checkpointed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    # ═══════════════════════════════════════════════════════════════════
    # Integrity
    # ═══════════════════════════════════════════════════════════════════

    def integrity_issues(
        self,
        *,
        automation_job_id: str,
        workspace_id: str,
        brand_id: str,
        workflow_name: str,
        workflow_fingerprint: str,
        step_order: list[str],
    ) -> list[str]:
        """Return structural/identity problems. An empty list means usable.

        This intentionally checks only facts the runner can prove. It does
        not try to repair or reinterpret a checkpoint.
        """
        issues: list[str] = []

        if self.checkpoint_version != CHECKPOINT_SCHEMA_VERSION:
            issues.append(
                f"unsupported_checkpoint_version:{self.checkpoint_version}"
            )
        if self.automation_job_id != automation_job_id:
            issues.append("automation_job_id_mismatch")
        if self.workspace_id != workspace_id:
            issues.append("workspace_id_mismatch")
        if self.brand_id != brand_id:
            issues.append("brand_id_mismatch")
        if self.workflow_name != workflow_name:
            issues.append("workflow_name_mismatch")
        if self.workflow_fingerprint != workflow_fingerprint:
            issues.append("workflow_fingerprint_mismatch")
        if list(self.step_order) != list(step_order):
            issues.append("step_order_mismatch")
        if self.version < 1:
            issues.append("invalid_version")

        total = len(step_order)
        if self.last_completed_index < -1 or self.last_completed_index >= total:
            issues.append("last_completed_index_out_of_range")
        if self.next_step_index < 0 or self.next_step_index > total:
            issues.append("next_step_index_out_of_range")
        if self.next_step_index != self.last_completed_index + 1:
            issues.append("cursor_not_contiguous")

        expected_completed = list(step_order[: self.last_completed_index + 1])
        if list(self.completed_steps) != expected_completed:
            issues.append("completed_steps_not_prefix")

        expected_last = expected_completed[-1] if expected_completed else None
        if self.last_completed_step != expected_last:
            issues.append("last_completed_step_mismatch")

        expected_next = (
            step_order[self.next_step_index]
            if self.next_step_index < total
            else None
        )
        if self.next_step != expected_next:
            issues.append("next_step_mismatch")

        if not set(self.step_outputs).issubset(set(expected_completed)):
            issues.append("step_outputs_for_incomplete_step")
        if not set(self.external_action_state).issubset(set(step_order)):
            issues.append("external_action_state_for_unknown_step")

        if self.status == CheckpointStatus.COMPLETED:
            if self.next_step_index != total:
                issues.append("completed_checkpoint_not_at_end")
            if self.current_step_state not in {
                StepExecutionState.COMPLETED,
                StepExecutionState.SKIPPED,
            }:
                issues.append("completed_checkpoint_step_state_invalid")
        elif self.status == CheckpointStatus.IN_PROGRESS:
            if self.next_step_index >= total:
                issues.append("in_progress_checkpoint_at_end")
        elif self.status == CheckpointStatus.HELD:
            if not (self.hold_reason or self.hold_code):
                issues.append("held_checkpoint_without_reason")

        return issues

    def is_ambiguous_in_flight(self) -> bool:
        """True when a worker disappeared while a step was executing."""
        return (
            self.status == CheckpointStatus.IN_PROGRESS
            and self.current_step_state == StepExecutionState.RUNNING
        )

    def is_resumable(self) -> bool:
        """True only for an active checkpoint with a safe cursor."""
        return self.status == CheckpointStatus.IN_PROGRESS

    # ═══════════════════════════════════════════════════════════════════
    # Serialization / visibility
    # ═══════════════════════════════════════════════════════════════════

    def to_db_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def to_summary_dict(self) -> dict[str, Any]:
        """Return bounded operational visibility without content or raw errors."""
        external_states = {
            str(name): str(state)
            for name, state in self.external_action_state.items()
        }
        return {
            "checkpoint_id": self.checkpoint_id,
            "automation_job_id": self.automation_job_id,
            "workspace_id": self.workspace_id,
            "brand_id": self.brand_id,
            "workflow_name": self.workflow_name,
            "workflow_fingerprint": self.workflow_fingerprint,
            "execution_id": self.execution_id,
            "checkpoint_version": self.checkpoint_version,
            "version": self.version,
            "status": self.status.value,
            "attempt_count": self.attempt_count,
            "last_completed_step": self.last_completed_step,
            "last_completed_index": self.last_completed_index,
            "next_step": self.next_step,
            "next_step_index": self.next_step_index,
            "current_step_state": self.current_step_state.value,
            "completed_step_count": len(self.completed_steps),
            "step_count": len(self.step_order),
            "external_action_state": external_states,
            "hold_code": self.hold_code,
            "last_error_code": self.last_error_code,
            "has_error_diagnostics": bool(self.hold_code or self.last_error_code),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "checkpointed_at": self.checkpointed_at.isoformat(),
        }


__all__ = [
    "CHECKPOINT_SCHEMA_VERSION",
    "CheckpointStatus",
    "StepExecutionState",
    "ExternalActionState",
    "WorkflowCheckpoint",
]
