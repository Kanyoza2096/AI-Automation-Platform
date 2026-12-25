"""Authorized dispatch of an approved engineering task to OpenHands Cloud.

This is the only call site that may create an OpenHands conversation. It sits on
the existing KDO engineering authority boundary rather than beside it:

1. the caller is an authenticated workspace operator (enforced by the route),
2. the task is read from the durable engineering task store for the exact
   authenticated tenant/workspace (no caller-supplied repository, branch, URL,
   plan or identity is accepted),
3. the task carries an approved plan whose step digest, approved digest and
   reviewer survive re-verification, plus a verified GitHub binding whose commit
   equals the immutable base revision,
4. the task is in the plan-approved ``planned`` lifecycle state. ``queued`` is
   deliberately refused because that task revision has already been handed to
   the internal build lane and a second external execution would duplicate it.

Everything OpenHands returns is untrusted execution evidence. Nothing in this
module changes task lifecycle, evidence, verification, approval, publish, merge
or deploy state; a conversation is never completion.

Async client lifetime: the provider owns an ``httpx.AsyncClient`` bound to the
event loop that created it. Each operation runs in its own short-lived loop in
the calling worker thread and closes the client in a ``finally`` block, so no
client is shared across loops, a failed request never leaks a connection, and
nothing is created at process start when the integration is disabled.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import threading
from typing import Any, Callable, Mapping

from services.kdo_engineering_openhands_cloud import (
    ENABLED_ENV,
    NullConversationLinkStore,
    OpenHandsCloudError,
    OpenHandsCloudSettings,
    OpenHandsCloudTaskProvider,
    OpenHandsConversationLink,
    _flag,
)
from services.kdo_engineering_openhands_links import (
    PostgresOpenHandsConversationLinkStore,
)
from services.kdo_engineering_task_repository import (
    EngineeringTaskConflict,
    EngineeringTaskNotFound,
    EngineeringTaskScopeError,
)
from services.kdo_engineering_vertical_contracts import (
    EngineeringTaskContract,
    EngineeringTaskStatus,
)

logger = logging.getLogger(__name__)

DEFAULT_ROLE = "implementer"
_MAX_SCOPE_CHARS = 256
_DISPATCHABLE_STATUSES = frozenset({EngineeringTaskStatus.PLANNED})

# Stable reason codes for authorization/state rejections raised here (the
# provider module supplies its own ``openhands_cloud_*`` / link-store codes).
OPERATOR_IDENTITY_REQUIRED = "openhands_dispatch_operator_identity_required"
SCOPE_REQUIRED = "openhands_dispatch_scope_required"
TASK_STATE_NOT_DISPATCHABLE = "openhands_dispatch_task_state_not_dispatchable"
TASK_PERSISTENCE_UNAVAILABLE = "openhands_dispatch_task_persistence_unavailable"
SERVICE_CONFIGURATION_INVALID = "openhands_dispatch_configuration_invalid"
SERVICE_CLOSED = "openhands_dispatch_service_closed"
READINESS_PROBE_FAILED = "openhands_cloud_readiness_probe_failed"

_UNAUTHORIZED_REASONS = frozenset({
    OPERATOR_IDENTITY_REQUIRED,
    SCOPE_REQUIRED,
    "openhands_cloud_tenant_scope_rejected",
    "openhands_cloud_workspace_scope_rejected",
})
_NOT_FOUND_REASONS = frozenset({
    "openhands_conversation_link_not_found",
    "engineering_task_not_found",
})
_CONFLICT_REASONS = frozenset({
    TASK_STATE_NOT_DISPATCHABLE,
    "openhands_cloud_task_contract_required",
    "openhands_cloud_task_not_plan_approved",
    "openhands_cloud_plan_not_approved",
    "openhands_cloud_approved_plan_invalid",
    "openhands_cloud_plan_digest_mismatch",
    "openhands_cloud_plan_reviewer_required",
    "openhands_cloud_repository_binding_unverified",
    "openhands_conversation_link_stale",
})
_RECONCILIATION_REASONS = frozenset({
    "openhands_conversation_link_audit_failed",
    "openhands_conversation_link_persistence_failed",
})


class OpenHandsDispatchError(RuntimeError):
    """Dispatch refusal or failure identified by a stable, sanitized reason.

    ``category`` maps to the operator route: ``unauthorized`` -> 403,
    ``not_found`` -> 404, ``conflict`` -> 409, ``unavailable`` -> 503.
    ``reconciliation_required`` marks a mutation whose KDO-side record is
    incomplete; such a case must be reconciled, never re-dispatched blindly.
    """

    def __init__(
        self,
        reason: str,
        *,
        category: str,
        ambiguous: bool = False,
        reconciliation_required: bool = False,
        pending_link: OpenHandsConversationLink | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.category = category
        self.ambiguous = ambiguous
        self.reconciliation_required = reconciliation_required
        self.pending_link = pending_link

    def __str__(self) -> str:  # never include provider text or credentials
        return self.reason


def _category(reason: str) -> str:
    if reason in _UNAUTHORIZED_REASONS:
        return "unauthorized"
    if reason in _NOT_FOUND_REASONS:
        return "not_found"
    if reason in _CONFLICT_REASONS:
        return "conflict"
    return "unavailable"


def _translate(exc: OpenHandsCloudError) -> OpenHandsDispatchError:
    reason = exc.reason
    return OpenHandsDispatchError(
        reason,
        category=_category(reason),
        ambiguous=bool(exc.ambiguous),
        reconciliation_required=bool(exc.ambiguous) or reason in _RECONCILIATION_REASONS,
        pending_link=exc.pending_link,
    )


def _link_projection(link: OpenHandsConversationLink) -> dict[str, Any]:
    return {
        **link.as_evidence(),
        "tenant_id": link.tenant_id,
        "workspace_id": link.workspace_id,
        # Invariants restated for every consumer of this projection.
        "dispatch_authorized": False,
        "task_lifecycle_modified": False,
        "provider_output_is_authority": False,
    }


class OpenHandsDispatchService:
    """Synchronous, thread-safe facade over the async provider.

    The engineering console provider and its routes are synchronous, so this
    facade owns loop and client lifetime instead of exposing coroutines.
    """

    def __init__(
        self,
        *,
        provider: OpenHandsCloudTaskProvider | None,
        tasks_repo: Any = None,
        settings: OpenHandsCloudSettings | None = None,
        configuration_error: str | None = None,
        audit_sink: Callable[..., Any] | None = None,
    ) -> None:
        self._provider = provider
        self._tasks = tasks_repo
        self._settings = settings
        self._configuration_error = configuration_error
        self._audit_sink = audit_sink
        self._guard = threading.Lock()
        self._closed = False

    # -- lifecycle ---------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self._settings is not None and self._settings.enabled)

    def close(self) -> None:
        """Release the provider's client. Idempotent and safe in any thread."""
        provider = self._provider
        with self._guard:
            if self._closed or provider is None:
                self._closed = True
                return
            self._closed = True
        try:
            asyncio.run(provider.aclose())
        except Exception:
            # Shutdown must never raise; no client is retained after this point.
            pass

    def _run(self, factory: Callable[[], Any]) -> Any:
        """Run one provider coroutine in a private loop and always close the client."""
        if self._closed:
            raise OpenHandsDispatchError(SERVICE_CLOSED, category="unavailable")
        provider = self._provider
        if provider is None:
            raise OpenHandsDispatchError(
                self._configuration_error or SERVICE_CONFIGURATION_INVALID,
                category="unavailable",
            )

        async def _once() -> Any:
            try:
                return await factory()
            finally:
                await provider.aclose()

        with self._guard:
            if self._closed:
                raise OpenHandsDispatchError(SERVICE_CLOSED, category="unavailable")
            return asyncio.run(_once())

    # -- validation --------------------------------------------------------
    def _require_dispatch_readiness(self) -> None:
        if self._closed:
            raise OpenHandsDispatchError(SERVICE_CLOSED, category="unavailable")
        if self._settings is None or not self._settings.enabled:
            raise OpenHandsDispatchError(
                "openhands_cloud_provider_disabled", category="unavailable"
            )
        if self._configuration_error:
            raise OpenHandsDispatchError(self._configuration_error, category="unavailable")
        if self._provider is None or self._tasks is None:
            raise OpenHandsDispatchError(
                "openhands_conversation_link_persistence_unavailable",
                category="unavailable",
            )

    @staticmethod
    def _require_operator(actor_id: Any) -> str:
        if (
            not isinstance(actor_id, str)
            or not actor_id.strip()
            or actor_id.strip() == "authenticated_user"
            or len(actor_id) > _MAX_SCOPE_CHARS
        ):
            raise OpenHandsDispatchError(OPERATOR_IDENTITY_REQUIRED, category="unauthorized")
        return actor_id.strip()

    @staticmethod
    def _require_scope(*, tenant_id: Any, workspace_id: Any, task_id: Any) -> str:
        for value in (tenant_id, workspace_id, task_id):
            if (
                not isinstance(value, str)
                or not value.strip()
                or len(value) > _MAX_SCOPE_CHARS
            ):
                raise OpenHandsDispatchError(SCOPE_REQUIRED, category="unauthorized")
        return task_id.strip()

    def _load_task(self, *, task_id: str, tenant_id: str, workspace_id: str) -> EngineeringTaskContract:
        try:
            return self._tasks.get(task_id, tenant_id=tenant_id, workspace_id=workspace_id)
        except EngineeringTaskNotFound:
            raise OpenHandsDispatchError("engineering_task_not_found", category="not_found") from None
        except (EngineeringTaskScopeError, EngineeringTaskConflict):
            raise OpenHandsDispatchError(SCOPE_REQUIRED, category="unauthorized") from None

    def _audit_dispatch(
        self,
        *,
        task: EngineeringTaskContract,
        actor_id: str,
        link: OpenHandsConversationLink,
        autorun: bool,
    ) -> None:
        """Append one audited dispatch outcome to the engineering audit chain.

        This is the attempt record; the link store separately audits the durable
        write. A provider replay therefore still leaves an audit trail, which is
        what repairs an attempt whose store-level audit event was lost.
        """
        if self._audit_sink is None:
            return
        try:
            self._audit_sink(
                task_id=task.task_id,
                tenant_id=task.tenant_id,
                workspace_id=task.workspace_id,
                event_type="openhands_task_dispatched",
                actor_id=actor_id,
                payload={
                    "task_revision": task.revision,
                    "plan_digest": link.plan_digest,
                    "repository_full_name": link.repository_full_name,
                    "base_revision": link.base_revision,
                    "start_task_id": link.start_task_id,
                    "app_conversation_id": link.app_conversation_id,
                    "start_task_status": link.start_task_status,
                    "correlation_id": link.correlation_id,
                    "agent_loop_started": bool(autorun),
                    "authoritative": False,
                    "verification_status": "not_verified",
                    "execution_authority_granted": False,
                    "publish_authorized": False,
                },
            )
        except Exception:
            # The conversation and its link are already durable. Losing this
            # attempt record must not report the dispatch as failed; the store
            # write audit remains the authoritative check.
            logger.warning(
                "OpenHands dispatch audit event was not recorded for task %s",
                task.task_id,
            )

    def _audit_rejection(
        self,
        *,
        task: EngineeringTaskContract,
        actor_id: str,
        reason: str,
        ambiguous: bool,
    ) -> None:
        """Record a refused dispatch attempt on the existing audit chain."""
        if self._audit_sink is None:
            return
        try:
            self._audit_sink(
                task_id=task.task_id,
                tenant_id=task.tenant_id,
                workspace_id=task.workspace_id,
                event_type="openhands_dispatch_rejected",
                actor_id=actor_id,
                payload={
                    "reason": reason,
                    "ambiguous": ambiguous,
                    "task_revision": task.revision,
                    "task_status": task.status.value,
                    "execution_authority_granted": False,
                    "publish_authorized": False,
                },
            )
        except Exception:
            # The rejection is the primary fact; a projection failure must not
            # turn it into a successful-looking dispatch.
            pass

    # -- operations --------------------------------------------------------
    def readiness(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Non-mutating provider readiness. Never creates a conversation."""
        settings = self._settings
        if settings is None:
            return {
                "provider": "openhands_cloud",
                "status": "not_configured",
                "reason_code": self._configuration_error or SERVICE_CONFIGURATION_INVALID,
                "enabled": False,
                "credential_configured": False,
                "checked": False,
                "mutating": False,
                "dispatch_available": False,
            }
        base: dict[str, Any] = {
            **settings.redacted(),
            "provider": "openhands_cloud",
            "workspace_id": workspace_id,
            "mutating": False,
        }
        if self._closed:
            return {
                **base,
                "status": "unavailable",
                "reason_code": SERVICE_CLOSED,
                "checked": False,
                "dispatch_available": False,
            }
        if self._configuration_error:
            return {
                **base,
                "status": "blocked",
                "reason_code": self._configuration_error,
                "checked": False,
                "dispatch_available": False,
            }
        if self._provider is None:
            return {
                **base,
                "status": "blocked",
                "reason_code": "openhands_conversation_link_persistence_unavailable",
                "checked": False,
                "dispatch_available": False,
            }
        try:
            report = self._run(lambda: self._provider.readiness())
        except OpenHandsDispatchError as exc:
            return {
                **base,
                "status": "unavailable",
                "reason_code": exc.reason,
                "checked": False,
                "dispatch_available": False,
            }
        except Exception:
            return {
                **base,
                "status": "unavailable",
                "reason_code": READINESS_PROBE_FAILED,
                "checked": False,
                "dispatch_available": False,
            }
        return {
            **base,
            "status": report.status,
            "reason_code": report.reason_code,
            "ready": report.ready,
            "checked": report.checked,
            "status_code": report.status_code,
            "correlation_id": report.correlation_id,
            "dispatch_available": bool(report.ready),
            "authority_note": (
                "Provider readiness is not KDO execution, verification or publish authority."
            ),
        }

    def dispatch(
        self,
        *,
        task_id: str,
        tenant_id: str,
        workspace_id: str,
        actor_id: str,
        autorun: bool = True,
    ) -> dict[str, Any]:
        """Create (or return) the single provider conversation for one task.

        ``autorun`` is decided here, at the authorization boundary, and only
        controls whether the provider's agent loop starts immediately inside the
        already-authorized conversation. It grants nothing.
        """
        actor = self._require_operator(actor_id)
        scoped_task_id = self._require_scope(
            tenant_id=tenant_id, workspace_id=workspace_id, task_id=task_id
        )
        self._require_dispatch_readiness()
        if not isinstance(autorun, bool):
            raise OpenHandsDispatchError(
                "openhands_cloud_autorun_flag_invalid", category="unavailable"
            )
        task = self._load_task(
            task_id=scoped_task_id, tenant_id=tenant_id, workspace_id=workspace_id
        )
        if task.status not in _DISPATCHABLE_STATUSES:
            error = OpenHandsDispatchError(
                TASK_STATE_NOT_DISPATCHABLE, category="conflict"
            )
            self._audit_rejection(
                task=task, actor_id=actor, reason=error.reason, ambiguous=False
            )
            raise error
        try:
            link = self._run(
                lambda: self._provider.create_task_conversation(
                    task,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    autorun=autorun,
                )
            )
        except OpenHandsCloudError as exc:
            error = _translate(exc)
            self._audit_rejection(
                task=task, actor_id=actor, reason=error.reason, ambiguous=error.ambiguous
            )
            raise error from None
        self._audit_dispatch(task=task, actor_id=actor, link=link, autorun=autorun)
        return {
            "provider": "openhands_cloud",
            "status": "conversation_recorded",
            "task_id": task.task_id,
            "task_revision": task.revision,
            "task_status": task.status.value,
            "plan_digest": link.plan_digest,
            "repository_full_name": link.repository_full_name,
            "base_revision": link.base_revision,
            "agent_loop_started": bool(autorun),
            "link": _link_projection(link),
            "dispatch_authorized": False,
            "execution_authority_granted": False,
            "publish_authorized": False,
            "authoritative": False,
            "verification_status": "not_verified",
            "task_lifecycle_modified": False,
            "message": (
                "OpenHands conversation recorded as untrusted execution evidence. "
                "KDO tests, independent review, governed merge and deploy authority "
                "are unchanged."
            ),
        }

    def status(self, *, task_id: str, tenant_id: str, workspace_id: str) -> dict[str, Any]:
        """Read-only provider state for the task's recorded conversation."""
        scoped_task_id = self._require_scope(
            tenant_id=tenant_id, workspace_id=workspace_id, task_id=task_id
        )
        self._require_dispatch_readiness()
        task = self._load_task(
            task_id=scoped_task_id, tenant_id=tenant_id, workspace_id=workspace_id
        )
        try:
            result = self._run(
                lambda: self._provider.get_task_conversation(
                    task, tenant_id=tenant_id, workspace_id=workspace_id
                )
            )
        except OpenHandsCloudError as exc:
            raise _translate(exc) from None
        start_task = (
            dataclasses.asdict(result.start_task) if result.start_task is not None else None
        )
        conversation = (
            dataclasses.asdict(result.conversation) if result.conversation is not None else None
        )
        return {
            "provider": "openhands_cloud",
            "task_id": task.task_id,
            "task_revision": task.revision,
            "task_status": task.status.value,
            "link": _link_projection(result.link),
            "start_task": start_task,
            "conversation": conversation,
            "provider_state": {
                "start_task_status": start_task["status"] if start_task else None,
                "start_task_ready": bool(result.start_task and result.start_task.ready),
                # A provider ERROR task is reported as a provider failure only.
                "start_task_failed": bool(result.start_task and result.start_task.failed),
                "execution_status": conversation["execution_status"] if conversation else None,
                "execution_status_recognized": (
                    conversation["execution_status_recognized"] if conversation else False
                ),
                "sandbox_status": conversation["sandbox_status"] if conversation else None,
                "sandbox_status_recognized": (
                    conversation["sandbox_status_recognized"] if conversation else False
                ),
                "agent_server_contacted": False,
            },
            "authoritative": False,
            "verification_status": "not_verified",
            "execution_authority_granted": False,
            "publish_authorized": False,
            "task_lifecycle_modified": False,
            "provider_completion_is_not_kdo_completion": True,
            "message": (
                "Provider state is untrusted evidence. Task completion still requires "
                "KDO machine-observed test evidence and an independent review."
            ),
        }


def build_openhands_dispatch_service_from_environment(
    *,
    tasks_repo: Any = None,
    connection_factory: Callable[[], Any] | None = None,
    audit_sink: Callable[..., Any] | None = None,
    environ: Mapping[str, str] | None = None,
    transport: Any | None = None,
    role: str = DEFAULT_ROLE,
) -> OpenHandsDispatchService | None:
    """Host composition seam. ``None`` keeps the integration completely inert.

    Disabled (the default) returns ``None``: no settings parse, no store, no
    client, no network, no startup dependency. Enabled but incomplete returns a
    service that reports the exact configuration reason and fails closed; it
    never falls back to an unaudited or in-memory store.
    """
    source = os.environ if environ is None else environ
    if not _flag(source, ENABLED_ENV, default=False):
        return None
    try:
        settings = OpenHandsCloudSettings.from_environment(source)
    except OpenHandsCloudError as exc:
        return OpenHandsDispatchService(
            provider=None, configuration_error=exc.reason
        )

    configuration_error: str | None = None
    link_store = None
    if tasks_repo is None or not callable(getattr(tasks_repo, "get", None)):
        configuration_error = TASK_PERSISTENCE_UNAVAILABLE
    elif not callable(connection_factory) or not callable(audit_sink):
        configuration_error = "openhands_conversation_link_persistence_unavailable"
    else:
        try:
            link_store = PostgresOpenHandsConversationLinkStore(
                connection_factory, audit_sink=audit_sink
            )
        except OpenHandsCloudError as exc:
            configuration_error = exc.reason

    provider = OpenHandsCloudTaskProvider(
        settings=settings,
        transport=transport,
        link_store=link_store or NullConversationLinkStore(),
        role=role,
    )
    return OpenHandsDispatchService(
        provider=provider,
        tasks_repo=tasks_repo,
        settings=settings,
        configuration_error=configuration_error,
        audit_sink=audit_sink,
    )
