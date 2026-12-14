"""Conservative workflow checkpoint coordinator.

Responsibilities:
  * validate and restore a durable checkpoint for one automation job;
  * write step start/completion/failure evidence with compare-and-set;
  * refuse to replay completed or ambiguous steps;
  * require durable proof before an external-action step is repeated.

It does not own orchestration. The existing ``Workflow.execute_async`` loop
still executes steps; this module only decides where the loop may start and
whether it may continue.
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import json
import logging
import re
import uuid
from datetime import date, datetime
from typing import Any, Optional

from core.redaction import sanitize_error_message
from models.workflow_checkpoint import (
    CheckpointStatus,
    ExternalActionState,
    StepExecutionState,
    WorkflowCheckpoint,
)
from services.workflow_checkpoint_store import (
    CheckpointConflict,
    CheckpointStoreError,
    WorkflowCheckpointStore,
)

logger = logging.getLogger("kanyoza.workflows.checkpointing")

# ── Bounds ────────────────────────────────────────────────────────────────
MAX_STRING_CHARS = 20_000
MAX_LIST_ITEMS = 50
MAX_DICT_KEYS = 100
MAX_PAYLOAD_BYTES = 128 * 1024

_SECRET_KEY_RE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|authorization|credential|"
    r"private[_-]?key|cookie|bearer|access[_-]?key)",
    re.IGNORECASE,
)
_NON_PERSISTED_BYTE_KEYS = frozenset(
    {
        "image_bytes",
        "bytes",
        "raw_bytes",
        "file_bytes",
        "audio_bytes",
        "video_bytes",
        "binary",
    }
)

# Failures that provably occurred before a provider hand-off.
PRE_PROVIDER_EXTERNAL_FAILURE_CODES = frozenset(
    {
        "publish_validation_not_approved",
        "publish_evidence_gate_state_invalid",
        "publish_semantic_review_not_approved",
        "publish_no_caption",
        "publish_media_render_failed",
        "publish_media_pending",
        "publish_lock_lost",
        "decision_authorization_invalid",
        "new_nature_scripture_reference_mismatch",
        "article_publish_scope_missing",
        "article_platform_invalid",
        "article_missing",
        "article_preview_missing",
    }
)

_NON_RESTORABLE_REASONS = frozenset(
    {
        "truncated_string",
        "truncated_list",
        "truncated_dict",
        "unsupported_object",
        "media_bytes_not_persisted",
    }
)

_SAFE_CODE_RE = re.compile(r"[^A-Za-z0-9_.:-]")


def _safe_code(value: Any, default: str) -> str:
    """Return a bounded stable diagnostic code safe for storage and APIs."""
    text = _SAFE_CODE_RE.sub("_", str(value or ""))[:80].strip("_")
    return text or default


class WorkflowCheckpointHold(RuntimeError):
    """Raised when the safe action is to hold, never to replay."""

    def __init__(
        self,
        reason: str,
        *,
        code: str = "workflow_checkpoint_hold",
        detail: Optional[dict[str, Any]] = None,
        checkpoint: Optional[WorkflowCheckpoint] = None,
    ) -> None:
        safe_code = _safe_code(code, "workflow_checkpoint_hold")
        super().__init__(reason)
        # Reasons may originate near provider responses; never retain raw text.
        self.reason = sanitize_error_message(reason, max_len=500) or safe_code
        self.code = safe_code
        self.detail = dict(detail or {})
        self.checkpoint = checkpoint


class CheckpointRestoreError(RuntimeError):
    pass


# ═══════════════════════════════════════════════════════════════════════════
# Safe bounded serialization
# ═══════════════════════════════════════════════════════════════════════════


def _safe_serialize(value: Any, *, depth: int = 0) -> tuple[Any, list[str]]:
    """Return a bounded, secret-minimized representation and lossy reasons.

    Raw bytes and secret-looking keys are never persisted. Content strings are
    bounded. Any loss that could change workflow behavior is reported so the
    coordinator can hold instead of resuming with partial state.
    """
    if depth > 8:
        return None, ["truncated_dict"]
    if value is None or isinstance(value, (bool, int, float)):
        return value, []
    if isinstance(value, enum.Enum):
        return _safe_serialize(value.value, depth=depth + 1)
    if isinstance(value, (datetime, date)):
        return value.isoformat(), []
    if isinstance(value, uuid.UUID):
        return str(value), []
    if isinstance(value, str):
        if len(value) > MAX_STRING_CHARS:
            return value[:MAX_STRING_CHARS], ["truncated_string"]
        return value, []
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None, ["media_bytes_not_persisted"]

    # MediaArtifact is a dataclass with a safe serializer.
    if _is_media_artifact(value):
        payload = value.to_dict()
        payload["__type__"] = "media_artifact"
        reasons: list[str] = []
        status = str(payload.get("status") or "")
        if status == "media_ready" and payload.get("has_bytes") and not payload.get("media_url"):
            reasons.append("media_bytes_not_persisted")
        return payload, reasons

    # ValidationResult and similar domain objects expose to_dict().
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict) and not isinstance(value, dict):
        try:
            payload = to_dict()
        except Exception:
            return None, ["unsupported_object"]
        safe, reasons = _safe_serialize(payload, depth=depth + 1)
        if isinstance(safe, dict):
            safe["__type__"] = type(value).__name__
        return safe, reasons

    if isinstance(value, dict):
        safe: dict[str, Any] = {}
        reasons = []
        for index, (key, item) in enumerate(value.items()):
            key_text = str(key)
            if _SECRET_KEY_RE.search(key_text):
                continue
            if key_text in _NON_PERSISTED_BYTE_KEYS:
                if item:
                    reasons.append("media_bytes_not_persisted")
                continue
            if index >= MAX_DICT_KEYS:
                reasons.append("truncated_dict")
                break
            safe_item, item_reasons = _safe_serialize(item, depth=depth + 1)
            safe[key_text] = safe_item
            reasons.extend(item_reasons)
        return safe, reasons

    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        reasons = []
        if len(items) > MAX_LIST_ITEMS:
            items = items[:MAX_LIST_ITEMS]
            reasons.append("truncated_list")
        safe_items = []
        for item in items:
            safe_item, item_reasons = _safe_serialize(item, depth=depth + 1)
            safe_items.append(safe_item)
            reasons.extend(item_reasons)
        return safe_items, reasons

    return None, ["unsupported_object"]


def _is_media_artifact(value: Any) -> bool:
    return (
        value.__class__.__name__ == "MediaArtifact"
        and hasattr(value, "to_dict")
        and hasattr(value, "status")
    )


def _restore_value(value: Any) -> Any:
    if isinstance(value, list):
        return [_restore_value(item) for item in value]
    if not isinstance(value, dict):
        return value

    marker = value.get("__type__")
    if marker == "media_artifact":
        return _restore_media_artifact(value)
    if marker == "ValidationResult":
        return _restore_validation_result(value)

    return {
        key: _restore_value(item)
        for key, item in value.items()
        if key != "__type__"
    }


def _restore_media_artifact(payload: dict[str, Any]) -> Any:
    from models.media_artifact import MediaArtifact, MediaStatus

    status = MediaStatus(str(payload.get("status") or "no_media"))
    common = {
        "artifact_id": payload.get("artifact_id"),
        "content_type": payload.get("content_type") or "image/png",
        "width": int(payload.get("width") or 1080),
        "height": int(payload.get("height") or 1080),
        "source": payload.get("source") or "pillow",
        "topic": payload.get("topic"),
        "brand_id": payload.get("brand_id"),
        "task_id": payload.get("task_id"),
        "renderer_version": payload.get("renderer_version"),
        "render_time_ms": payload.get("render_time_ms"),
        "metadata": payload.get("metadata") or {},
    }
    if status == MediaStatus.NO_MEDIA:
        return MediaArtifact.no_media(**{k: v for k, v in common.items() if k in {"topic", "brand_id"}})
    if status == MediaStatus.RENDER_FAILED:
        return MediaArtifact.failed(
            error=str(payload.get("error") or "render failed"),
            error_code=str(payload.get("error_code") or "RENDER_FAILED"),
            **{k: v for k, v in common.items() if k in {"topic", "brand_id", "source", "render_time_ms"}},
        )
    if status == MediaStatus.RENDERING:
        return MediaArtifact.rendering(
            **{k: v for k, v in common.items() if k in {"topic", "brand_id", "source"}},
        )
    # MEDIA_READY
    media_url = payload.get("media_url")
    if not media_url:
        raise CheckpointRestoreError(
            "MediaArtifact was byte-backed and its bytes are intentionally not persisted"
        )
    return MediaArtifact(
        bytes=b"",
        media_url=str(media_url),
        status=MediaStatus.MEDIA_READY,
        **common,
    )


def _restore_validation_result(payload: dict[str, Any]) -> Any:
    from services.content_validator import (
        ValidationResult,
        ValidationStatus,
        ValidationViolation,
        ViolationSeverity,
    )

    violations = []
    for item in payload.get("violations") or []:
        if not isinstance(item, dict):
            continue
        try:
            severity = ViolationSeverity(str(item.get("severity") or "info"))
        except ValueError:
            severity = ViolationSeverity.INFO
        violations.append(
            ValidationViolation(
                field=str(item.get("field") or ""),
                severity=severity,
                message=str(item.get("message") or ""),
                rule=str(item.get("rule") or ""),
            )
        )
    try:
        status = ValidationStatus(str(payload.get("status") or "needs_review"))
    except ValueError:
        status = ValidationStatus.NEEDS_REVIEW
    return ValidationResult(
        status=status,
        violations=violations,
        warnings_count=int(payload.get("warnings_count") or 0),
        errors_count=int(payload.get("errors_count") or 0),
        quality_score=float(payload.get("quality_score") or 0.0),
    )


def _capture_step_state(
    step: Any,
    context: dict[str, Any],
    output: Any,
) -> dict[str, Any]:
    keys = tuple(getattr(step, "checkpoint_context_keys", ()) or ())
    captured: dict[str, Any] = {}
    reasons: list[str] = []

    safe_output, output_reasons = _safe_serialize(output)
    reasons.extend(output_reasons)

    for key in keys:
        if key not in context:
            continue
        if _SECRET_KEY_RE.search(str(key)):
            continue
        if key in _NON_PERSISTED_BYTE_KEYS:
            if context.get(key):
                reasons.append("media_bytes_not_persisted")
            continue
        safe_value, value_reasons = _safe_serialize(context.get(key))
        captured[key] = safe_value
        reasons.extend(value_reasons)

    # Dropping raw image bytes is safe only when a URL-backed media artifact
    # remains available for a later publish step.
    if "media_bytes_not_persisted" in reasons:
        artifact = context.get("media_artifact")
        url_backed = bool(
            artifact is not None
            and getattr(artifact, "has_url", False)
            and getattr(artifact, "media_url", None)
        )
        if url_backed:
            reasons = [r for r in reasons if r != "media_bytes_not_persisted"]

    restorable = not any(reason in _NON_RESTORABLE_REASONS for reason in reasons)
    payload = {
        "output": safe_output,
        "context": captured,
        "_checkpoint_restorable": restorable,
    }
    if reasons:
        payload["_checkpoint_lossy_reasons"] = sorted(set(reasons))[:20]

    # Bound the total payload. A payload that cannot fit is not safely
    # resumable; keep a hash/reference instead of silently truncating it.
    try:
        encoded = json.dumps(payload, default=str, separators=(",", ":"))
    except Exception:
        encoded = ""
    if len(encoded.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        payload = {
            "output": None,
            "context": {},
            "_checkpoint_restorable": False,
            "_checkpoint_lossy_reasons": ["payload_too_large"],
            "_checkpoint_payload_sha256": hashlib.sha256(
                encoded.encode("utf-8")
            ).hexdigest(),
        }
    return payload


# ═══════════════════════════════════════════════════════════════════════════
# Durable side-effect evidence
# ═══════════════════════════════════════════════════════════════════════════


class DurableSideEffectProbe:
    """Read-only proof check against existing ledger/outbox tables.

    Returns one of: ``none``, ``succeeded``, ``uncertain``, ``handed_off``,
    ``unknown``. ``unknown`` is fail-closed at the caller.
    """

    def __init__(self, db=None, *, allow_in_memory: bool = False) -> None:
        self._db = db
        self._allow_in_memory = allow_in_memory

    async def state_for(
        self,
        *,
        step: Any,
        context: dict[str, Any],
        checkpoint: WorkflowCheckpoint,
    ) -> str:
        if self._db is None:
            return "none" if self._allow_in_memory else "unknown"

        job_id = str(checkpoint.automation_job_id or "")
        raw_key = None
        key_getter = getattr(step, "checkpoint_idempotency_key", None)
        if callable(key_getter):
            try:
                raw_key = key_getter(context)
            except Exception:
                raw_key = None
        raw_key = raw_key or context.get("publish_idempotency_key")

        statuses: list[str] = []
        try:
            statuses.extend(
                await self._select(
                    "publish_outbox",
                    {"automation_job_id": job_id},
                    columns="status,platform_post_id",
                )
            )
            if raw_key:
                statuses.extend(
                    await self._select(
                        "publish_outbox",
                        {"idempotency_key": str(raw_key)},
                        columns="status,platform_post_id",
                    )
                )
            statuses.extend(
                await self._select_contains(
                    "action_outbox",
                    "parameters",
                    {"automation_job_id": job_id},
                    columns="status,provider_object_id",
                )
            )
            if raw_key:
                statuses.extend(
                    await self._select(
                        "external_execution_ledger",
                        {"idempotency_key": str(raw_key)},
                        columns="status,provider_object_id",
                    )
                )
        except Exception as exc:
            logger.warning("Side-effect evidence lookup failed: %s", exc)
            return "unknown"

        normalized = {str(status or "").strip().lower() for status in statuses}
        if not normalized:
            return "none"
        if normalized & {"succeeded", "published", "ok", "success"}:
            return "succeeded"
        if normalized & {"uncertain", "ambiguous", "reconciliation_required"}:
            return "uncertain"
        # Any other durable row means a hand-off may have occurred. Failed and
        # cancelled records are included deliberately: without provider-level
        # proof, a failed hand-off is still ambiguous.
        return "handed_off"

    async def _select(
        self,
        table: str,
        filters: dict[str, Any],
        *,
        columns: str,
    ) -> list[Any]:
        def _query():
            query = self._db.table(table).select(columns)
            for key, value in filters.items():
                query = query.eq(key, value)
            return query.limit(5).execute()

        result = await _to_thread(_query)
        return [
            row.get("status")
            for row in (getattr(result, "data", None) or [])
            if isinstance(row, dict)
        ]

    async def _select_contains(
        self,
        table: str,
        column: str,
        value: dict[str, Any],
        *,
        columns: str,
    ) -> list[Any]:
        def _query():
            return (
                self._db.table(table)
                .select(columns)
                .contains(column, value)
                .limit(5)
                .execute()
            )

        result = await _to_thread(_query)
        return [
            row.get("status")
            for row in (getattr(result, "data", None) or [])
            if isinstance(row, dict)
        ]


async def _to_thread(fn):
    return await asyncio.to_thread(fn)


# ═══════════════════════════════════════════════════════════════════════════
# Coordinator
# ═══════════════════════════════════════════════════════════════════════════


class WorkflowCheckpointCoordinator:
    def __init__(
        self,
        *,
        store: WorkflowCheckpointStore,
        workflow_name: str,
        steps: list[Any],
        automation_job_id: str,
        workspace_id: str,
        brand_id: str,
        automation_job_pk: Optional[str] = None,
        execution_id: str = "",
        idempotency_key: Optional[str] = None,
        prior_attempt_count: int = 0,
        resume: bool = False,
        side_effect_probe: Optional[Any] = None,
    ) -> None:
        self._store = store
        self._workflow_name = str(workflow_name or "")
        self._steps = list(steps or [])
        self._step_order = [str(getattr(step, "name", "")) for step in self._steps]
        self._fingerprint = hashlib.sha256(
            "|".join(self._step_order).encode("utf-8")
        ).hexdigest()
        self._automation_job_id = str(automation_job_id or "")
        self._automation_job_pk = str(automation_job_pk) if automation_job_pk else None
        self._workspace_id = str(workspace_id or "")
        self._brand_id = str(brand_id or "")
        self._execution_id = str(execution_id or self._automation_job_id)
        self._idempotency_key = idempotency_key
        self._prior_attempt_count = max(0, int(prior_attempt_count or 0))
        self._resume = bool(resume)
        self._probe = side_effect_probe or DurableSideEffectProbe(
            getattr(store, "_db", None),
            allow_in_memory=bool(getattr(store, "_allow_in_memory", False)),
        )
        self._checkpoint: Optional[WorkflowCheckpoint] = None
        self._config_issue = self._configuration_issue()

    @property
    def checkpoint(self) -> Optional[WorkflowCheckpoint]:
        return self._checkpoint

    def restored_step_results(self) -> list[tuple[str, str, Any]]:
        """Return reconstructed results for already-completed steps.

        These are evidence, not executions. The workflow runner prepends them
        to the result envelope so downstream consumers can still see the topic
        and publish receipt after a resume, without invoking the steps again.
        """
        checkpoint = self._checkpoint
        if checkpoint is None:
            return []
        restored: list[tuple[str, str, Any]] = []
        for name in checkpoint.completed_steps:
            payload = checkpoint.step_outputs.get(name)
            if not isinstance(payload, dict):
                restored.append((name, "success", None))
                continue
            status = "skipped" if payload.get("continued_on_failure") else "success"
            try:
                output = _restore_value(payload.get("output"))
            except Exception:
                output = None
            restored.append((name, status, output))
        return restored

    def _configuration_issue(self) -> Optional[str]:
        if not self._workflow_name:
            return "workflow_name_missing"
        if not self._automation_job_id:
            return "automation_job_id_missing"
        if not self._workspace_id:
            return "workspace_id_missing"
        if not self._brand_id:
            return "brand_id_missing"
        if not self._step_order or any(not name for name in self._step_order):
            return "workflow_steps_missing"
        return None

    # ── Lifecycle ─────────────────────────────────────────────────────

    async def prepare(self, context: dict[str, Any]) -> int:
        if self._config_issue:
            raise WorkflowCheckpointHold(
                self._config_issue,
                code="checkpoint_identity_invalid",
            )

        try:
            existing = await self._store.load(
                workspace_id=self._workspace_id,
                automation_job_id=self._automation_job_id,
                brand_id=self._brand_id,
                workflow_name=self._workflow_name,
            )
        except CheckpointStoreError as exc:
            logger.warning(
                "Workflow checkpoint store unavailable during prepare: %s",
                sanitize_error_message(exc, max_len=500),
            )
            raise WorkflowCheckpointHold(
                "Checkpoint store unavailable (checkpoint_store_unavailable)",
                code="checkpoint_store_unavailable",
            ) from exc

        if existing is None:
            if self._prior_attempt_count > 0 or self._resume:
                raise WorkflowCheckpointHold(
                    "Prior execution exists but no durable checkpoint was found; "
                    "refusing to restart the workflow from step 1",
                    code="checkpoint_missing_for_prior_execution",
                )
            if not self._step_order:
                raise WorkflowCheckpointHold(
                    "workflow_has_no_steps",
                    code="checkpoint_identity_invalid",
                )
            candidate = WorkflowCheckpoint(
                automation_job_id=self._automation_job_id,
                automation_job_pk=self._automation_job_pk,
                workspace_id=self._workspace_id,
                brand_id=self._brand_id,
                workflow_name=self._workflow_name,
                workflow_fingerprint=self._fingerprint,
                execution_id=self._execution_id,
                idempotency_key=self._idempotency_key,
                attempt_count=self._prior_attempt_count,
                step_order=list(self._step_order),
                next_step=self._step_order[0],
                next_step_index=0,
                current_step_state=StepExecutionState.PENDING,
            )
            try:
                self._checkpoint = await self._store.create(candidate)
                return 0
            except CheckpointConflict:
                existing = await self._store.load(
                    workspace_id=self._workspace_id,
                    automation_job_id=self._automation_job_id,
                    brand_id=self._brand_id,
                    workflow_name=self._workflow_name,
                )
                if existing is None:
                    raise WorkflowCheckpointHold(
                        "checkpoint_create_conflict",
                        code="checkpoint_concurrent_advance",
                    )
            except CheckpointStoreError as exc:
                logger.warning(
                    "Workflow checkpoint create failed: %s",
                    sanitize_error_message(exc, max_len=500),
                )
                raise WorkflowCheckpointHold(
                    "Checkpoint create failed (checkpoint_store_unavailable)",
                    code="checkpoint_store_unavailable",
                ) from exc

        issues = existing.integrity_issues(
            automation_job_id=self._automation_job_id,
            workspace_id=self._workspace_id,
            brand_id=self._brand_id,
            workflow_name=self._workflow_name,
            workflow_fingerprint=self._fingerprint,
            step_order=self._step_order,
        )
        if issues:
            await self._hold(
                "Checkpoint is missing, corrupt, stale, or does not match this workflow",
                code="checkpoint_integrity_failed",
                detail={"issues": issues[:20]},
                checkpoint=existing,
            )

        if existing.status == CheckpointStatus.COMPLETED:
            await self._hold(
                "Checkpoint records a completed workflow; refusing to replay it",
                code="checkpoint_already_completed",
                checkpoint=existing,
            )
        if existing.status == CheckpointStatus.HELD:
            safe_code = _safe_code(existing.hold_code or "checkpoint_held", "checkpoint_held")
            raise WorkflowCheckpointHold(
                f"Checkpoint is held for reconciliation ({safe_code})",
                code=safe_code,
                checkpoint=existing,
            )
        if existing.is_ambiguous_in_flight():
            await self._hold(
                "A previous worker disappeared while a step was executing; "
                "the step outcome is ambiguous",
                code="checkpoint_ambiguous_in_flight",
                checkpoint=existing,
            )

        for name in existing.completed_steps:
            payload = existing.step_outputs.get(name)
            if isinstance(payload, dict) and payload.get("_checkpoint_restorable") is False:
                await self._hold(
                    f"Completed step '{_safe_code(name, 'step')}' cannot be restored without replaying it",
                    code="checkpoint_not_restorable",
                    detail={"step": name},
                    checkpoint=existing,
                )

        next_index = int(existing.next_step_index)
        if next_index >= len(self._steps):
            await self._hold(
                "Checkpoint cursor is at the end but the workflow is not marked completed",
                code="checkpoint_cursor_inconsistent",
                checkpoint=existing,
            )

        step = self._steps[next_index]
        if existing.current_step_state == StepExecutionState.FAILED:
            if not bool(getattr(step, "checkpoint_resumable", True)):
                await self._hold(
                    f"Step '{_safe_code(step.name, 'step')}' is marked non-resumable",
                    code="step_not_resumable",
                    detail={"step": step.name},
                    checkpoint=existing,
                )
            if bool(getattr(step, "external_action", False)):
                external = str(
                    existing.external_action_state.get(
                        step.name, ExternalActionState.NONE.value
                    )
                )
                if external != ExternalActionState.FAILED_NOT_EXECUTED.value:
                    await self._hold(
                        "External-action step failed without proof that no side effect occurred",
                        code="external_action_ambiguous",
                        detail={"step": step.name, "state": external},
                        checkpoint=existing,
                    )
        elif existing.current_step_state == StepExecutionState.RUNNING:
            await self._hold(
                "Checkpoint marks a step as running; refusing to replay it",
                code="checkpoint_ambiguous_in_flight",
                checkpoint=existing,
            )
        elif existing.current_step_state == StepExecutionState.COMPLETED:
            await self._hold(
                "Checkpoint step state is inconsistent with its cursor",
                code="checkpoint_cursor_inconsistent",
                checkpoint=existing,
            )

        self._checkpoint = existing
        await self._restore_context(existing, context)
        return next_index

    async def before_step(
        self, index: int, step: Any, context: dict[str, Any]
    ) -> None:
        checkpoint = self._require_checkpoint()
        if index != checkpoint.next_step_index:
            await self._hold(
                "Checkpoint cursor does not match the step about to run",
                code="checkpoint_cursor_inconsistent",
                checkpoint=checkpoint,
            )
        if index >= len(self._step_order) or step.name != self._step_order[index]:
            await self._hold(
                "Step identity does not match the checkpoint order",
                code="checkpoint_step_identity_mismatch",
                checkpoint=checkpoint,
            )

        external = bool(getattr(step, "external_action", False))
        external_states = dict(checkpoint.external_action_state)
        if external:
            current = str(
                external_states.get(step.name, ExternalActionState.NONE.value)
            )
            if current not in {
                ExternalActionState.NONE.value,
                ExternalActionState.FAILED_NOT_EXECUTED.value,
            }:
                await self._hold(
                    "External-action step was already started or handed off",
                    code="external_action_ambiguous",
                    detail={"step": step.name, "state": current},
                    checkpoint=checkpoint,
                )
            evidence = await self._probe.state_for(
                step=step, context=context, checkpoint=checkpoint
            )
            if evidence == "succeeded":
                await self._hold(
                    "Durable ledger shows this external action already succeeded; "
                    "reconcile instead of publishing again",
                    code="external_action_already_succeeded",
                    detail={"step": step.name},
                    checkpoint=checkpoint,
                )
            if evidence in {"handed_off", "uncertain"}:
                await self._hold(
                    "Durable ledger/outbox shows this external action may already "
                    "have been handed off; reconcile instead of replaying",
                    code="external_action_already_handed_off",
                    detail={"step": step.name, "evidence": evidence},
                    checkpoint=checkpoint,
                )
            if evidence == "unknown":
                await self._hold(
                    "Cannot prove the external action was not already handed off",
                    code="external_action_evidence_unavailable",
                    detail={"step": step.name},
                    checkpoint=checkpoint,
                )
            external_states[step.name] = ExternalActionState.STARTING.value

        fields: dict[str, Any] = {
            "current_step_state": StepExecutionState.RUNNING.value,
            "next_step_index": index,
            "next_step": step.name,
            "attempt_count": checkpoint.attempt_count + 1,
            "last_error": None,
            "last_error_code": None,
        }
        if external:
            fields["external_action_state"] = external_states

        self._checkpoint = await self._cas(
            checkpoint,
            fields,
            code="checkpoint_concurrent_advance",
        )

    async def after_step_success(
        self,
        index: int,
        step: Any,
        context: dict[str, Any],
        step_result: Any,
    ) -> None:
        checkpoint = self._require_checkpoint()
        payload = _capture_step_state(step, context, getattr(step_result, "output", None))
        next_index = index + 1
        is_last = next_index >= len(self._step_order)
        completed = list(checkpoint.completed_steps) + [step.name]
        outputs = dict(checkpoint.step_outputs)
        outputs[step.name] = payload

        fields: dict[str, Any] = {
            "completed_steps": completed,
            "last_completed_step": step.name,
            "last_completed_index": index,
            "next_step_index": next_index,
            "next_step": self._step_order[next_index] if not is_last else None,
            "current_step_state": (
                StepExecutionState.COMPLETED.value
                if is_last
                else StepExecutionState.PENDING.value
            ),
            "status": (
                CheckpointStatus.COMPLETED.value
                if is_last
                else CheckpointStatus.IN_PROGRESS.value
            ),
            "step_outputs": outputs,
            "last_error": None,
            "last_error_code": None,
        }
        if bool(getattr(step, "external_action", False)):
            external = dict(checkpoint.external_action_state)
            external[step.name] = ExternalActionState.CONFIRMED.value
            fields["external_action_state"] = external

        self._checkpoint = await self._cas(
            checkpoint,
            fields,
            code="checkpoint_write_failed_after_step",
            store_code="checkpoint_write_failed_after_step",
        )

    async def after_step_failure(
        self,
        index: int,
        step: Any,
        context: dict[str, Any],
        step_result: Any,
    ) -> None:
        checkpoint = self._require_checkpoint()
        error_code = _safe_code(
            getattr(step_result, "error_code", "") or "step_failed",
            "step_failed",
        )
        step_label = _safe_code(step.name, "step")
        # Never persist raw exception text: it may contain credentials,
        # signed URLs, captions, or provider response payloads.
        error = f"step '{step_label}' failed (code={error_code})"

        external = bool(getattr(step, "external_action", False))
        external_state = ExternalActionState.NONE.value
        hold = False
        if external:
            external_state = _classify_external_failure(step_result).value
            if external_state != ExternalActionState.FAILED_NOT_EXECUTED.value:
                hold = True

        fields: dict[str, Any] = {
            "last_error": error,
            "last_error_code": error_code,
        }
        if external:
            states = dict(checkpoint.external_action_state)
            states[step.name] = external_state
            fields["external_action_state"] = states

        if bool(getattr(step, "continue_on_failure", False)) and not hold:
            next_index = index + 1
            is_last = next_index >= len(self._step_order)
            outputs = dict(checkpoint.step_outputs)
            outputs[step.name] = {
                "error": error,
                "error_code": error_code,
                "continued_on_failure": True,
                "_checkpoint_restorable": True,
            }
            fields.update(
                {
                    "completed_steps": list(checkpoint.completed_steps) + [step.name],
                    "last_completed_step": step.name,
                    "last_completed_index": index,
                    "next_step_index": next_index,
                    "next_step": self._step_order[next_index] if not is_last else None,
                    "current_step_state": StepExecutionState.SKIPPED.value,
                    "status": (
                        CheckpointStatus.COMPLETED.value
                        if is_last
                        else CheckpointStatus.IN_PROGRESS.value
                    ),
                    "step_outputs": outputs,
                }
            )
        else:
            fields.update(
                {
                    "current_step_state": StepExecutionState.FAILED.value,
                    "next_step_index": index,
                    "next_step": step.name,
                    "status": (
                        CheckpointStatus.HELD.value
                        if hold
                        else CheckpointStatus.IN_PROGRESS.value
                    ),
                }
            )
            if hold:
                fields["hold_reason"] = (
                    f"External-action step '{step_label}' failed without proof "
                    "that no side effect occurred"
                )
                fields["hold_code"] = "external_action_ambiguous"

        self._checkpoint = await self._cas(
            checkpoint,
            fields,
            code="checkpoint_failure_write_conflict",
            store_code="checkpoint_failure_write_conflict",
        )
        if hold:
            raise WorkflowCheckpointHold(
                fields["hold_reason"],
                code="external_action_ambiguous",
                detail={"step": step.name, "state": external_state},
                checkpoint=self._checkpoint,
            )

    async def finalize(self, result: Any) -> None:
        """Final consistency check. Never converts a hold into success."""
        checkpoint = self._checkpoint
        if checkpoint is None:
            return
        if checkpoint.status in {CheckpointStatus.COMPLETED, CheckpointStatus.HELD}:
            return
        # A normal run leaves the last successful step as COMPLETED. If the
        # workflow returned without reaching the end and without a recorded
        # failure, the checkpoint remains at its last durable cursor; a later
        # resume will decide whether that is safe. Do not guess here.

    # ── Helpers ───────────────────────────────────────────────────────

    def _require_checkpoint(self) -> WorkflowCheckpoint:
        if self._checkpoint is None:
            raise WorkflowCheckpointHold(
                "Checkpoint was not prepared",
                code="checkpoint_not_prepared",
            )
        return self._checkpoint

    async def _restore_context(
        self, checkpoint: WorkflowCheckpoint, context: dict[str, Any]
    ) -> None:
        for name in checkpoint.completed_steps:
            payload = checkpoint.step_outputs.get(name)
            if not isinstance(payload, dict):
                continue
            captured = payload.get("context")
            if not isinstance(captured, dict):
                continue
            for key, value in captured.items():
                try:
                    context[key] = _restore_value(value)
                except Exception as exc:
                    logger.warning(
                        "Workflow checkpoint context restore failed: step=%s key=%s error=%s",
                        _safe_code(name, "step"),
                        _safe_code(key, "key"),
                        sanitize_error_message(exc, max_len=500),
                    )
                    await self._hold(
                        f"Checkpoint context for step '{_safe_code(name, 'step')}' cannot be restored (checkpoint_restore_failed)",
                        code="checkpoint_restore_failed",
                        detail={"step": _safe_code(name, "step"), "key": _safe_code(key, "key")},
                        checkpoint=checkpoint,
                    )
        if checkpoint.completed_steps:
            last = checkpoint.completed_steps[-1]
            payload = checkpoint.step_outputs.get(last)
            if isinstance(payload, dict) and "output" in payload:
                try:
                    context["last_output"] = _restore_value(payload["output"])
                except Exception:
                    context["last_output"] = None

    async def _cas(
        self,
        checkpoint: WorkflowCheckpoint,
        fields: dict[str, Any],
        *,
        code: str,
        store_code: str = "checkpoint_store_unavailable",
    ) -> WorkflowCheckpoint:
        try:
            return await self._store.cas_update(
                checkpoint,
                expected_version=checkpoint.version,
                fields=fields,
            )
        except CheckpointConflict as exc:
            safe_code = _safe_code(code, "checkpoint_conflict")
            logger.warning("Workflow checkpoint CAS conflict: code=%s", safe_code)
            raise WorkflowCheckpointHold(
                f"Checkpoint compare-and-set conflict ({safe_code})",
                code=safe_code,
                checkpoint=checkpoint,
            ) from exc
        except CheckpointStoreError as exc:
            safe_code = _safe_code(store_code, "checkpoint_store_unavailable")
            logger.warning(
                "Workflow checkpoint store unavailable: %s",
                sanitize_error_message(exc, max_len=500),
            )
            raise WorkflowCheckpointHold(
                f"Checkpoint store unavailable ({safe_code})",
                code=safe_code,
                checkpoint=checkpoint,
            ) from exc

    async def _hold(
        self,
        reason: str,
        *,
        code: str = "workflow_checkpoint_hold",
        detail: Optional[dict[str, Any]] = None,
        checkpoint: Optional[WorkflowCheckpoint] = None,
    ) -> None:
        safe_code = _safe_code(code, "workflow_checkpoint_hold")
        generic_reason = f"Workflow checkpoint held ({safe_code})"
        target = checkpoint or self._checkpoint
        if target is not None and target.status not in {
            CheckpointStatus.COMPLETED,
            CheckpointStatus.HELD,
        }:
            fields = {
                "status": CheckpointStatus.HELD.value,
                "hold_reason": generic_reason,
                "hold_code": safe_code,
                "last_error": generic_reason,
                "last_error_code": safe_code,
            }
            try:
                target = await self._store.cas_update(
                    target,
                    expected_version=target.version,
                    fields=fields,
                )
                self._checkpoint = target
            except Exception as exc:
                logger.warning(
                    "Workflow checkpoint hold could not be persisted: %s",
                    sanitize_error_message(exc, max_len=500),
                )
        logger.warning("Workflow checkpoint held: code=%s", safe_code)
        raise WorkflowCheckpointHold(
            generic_reason,
            code=safe_code,
            detail=detail,
            checkpoint=target,
        )


def _classify_external_failure(step_result: Any) -> ExternalActionState:
    detail = getattr(step_result, "error_detail", None) or {}
    if isinstance(detail, dict):
        marker = str(detail.get("external_side_effect") or "").strip().lower()
        if marker in {"not_started", "none", "pre_provider"}:
            return ExternalActionState.FAILED_NOT_EXECUTED
    code = str(getattr(step_result, "error_code", "") or "").strip()
    if code in PRE_PROVIDER_EXTERNAL_FAILURE_CODES:
        return ExternalActionState.FAILED_NOT_EXECUTED
    return ExternalActionState.UNCERTAIN


__all__ = [
    "WorkflowCheckpointHold",
    "CheckpointRestoreError",
    "WorkflowCheckpointCoordinator",
    "DurableSideEffectProbe",
    "PRE_PROVIDER_EXTERNAL_FAILURE_CODES",
]
