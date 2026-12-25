"""OpenHands Cloud provider adapter for the KDO AI Software Engineering vertical.

Verified contract sources (fetched 2026-12-25):

- ``https://docs.openhands.dev/openhands/usage/cloud/cloud-api`` - Bearer
  authentication, ``POST /api/v1/app-conversations`` request/response examples,
  start-task polling, conversation status polling, search pagination.
- OpenAPI schemas published with the Cloud API reference:
  ``POST /api/v1/app-conversations`` (``AppConversationStartRequest`` ->
  ``AppConversationStartTask``), ``GET /api/v1/app-conversations``
  (``ids`` -> ``AppConversation[]``), ``GET /api/v1/app-conversations/search``
  (``AppConversationPage``), ``GET /api/v1/app-conversations/start-tasks``
  (``ids`` -> ``AppConversationStartTask[]``).

Only those documented endpoints and fields are used. The adapter never
invents an idempotency endpoint or header: ``POST`` is a non-retryable
mutation, and KDO-side idempotency is enforced through a task-scoped
conversation-link store before any request is sent.

Boundaries enforced here:

- The credential is read only from ``OPENHANDS_CLOUD_API_KEY``. It is never
  logged, echoed, persisted, or returned by any method in this module.
- KDO uses the control plane only. It never calls the conversation's agent
  server, so it never handles ``X-Session-API-Key`` values. A conversation
  record reports only whether a session key was present.
- Repository scope comes from the trusted, persisted task contract (verified
  GitHub binding + immutable base revision + approved plan digest), never from
  caller- or model-supplied URLs.
- A provider conversation is untrusted proposal/evidence. Nothing here grants
  execution, verification, approval, or publish authority.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, runtime_checkable

import httpx

from services.kdo_engineering_prompt_assembler import (
    EngineeringPromptAssembler,
    EngineeringTaskAssignment,
    PromptAssemblyError,
)
from services.kdo_engineering_vertical_contracts import (
    EngineeringTaskContract,
    EngineeringTaskStatus,
)

DEFAULT_BASE_URL = "https://app.all-hands.dev"
API_PREFIX = "/api/v1"

ENABLED_ENV = "KDO_OPENHANDS_CLOUD_ENABLED"
API_KEY_ENV = "OPENHANDS_CLOUD_API_KEY"
BASE_URL_ENV = "KDO_OPENHANDS_CLOUD_BASE_URL"
CONNECT_TIMEOUT_ENV = "KDO_OPENHANDS_CLOUD_CONNECT_TIMEOUT_SECONDS"
READ_TIMEOUT_ENV = "KDO_OPENHANDS_CLOUD_READ_TIMEOUT_SECONDS"
AUTORUN_ENV = "KDO_OPENHANDS_CLOUD_INITIAL_MESSAGE_AUTORUN"
AUTH_SCHEME_ENV = "KDO_OPENHANDS_CLOUD_AUTH_SCHEME"

# Authentication header schemes. The Cloud API guide documents
# ``Authorization: Bearer``, while the OpenAPI document served by the provider
# host declares only the ``X-Access-Token`` API-key header. Both are offered so
# activation can be resolved against the live contract with the non-mutating
# readiness probe; exactly one header is ever sent.
AUTH_SCHEMES = {
    "bearer": "Authorization",
    "x-access-token": "X-Access-Token",
}
DEFAULT_AUTH_SCHEME = "bearer"

# Enum values published in the Cloud API reference for the start task.
START_TASK_STATUSES = frozenset({
    "WORKING",
    "WAITING_FOR_SANDBOX",
    "PREPARING_REPOSITORY",
    "RUNNING_SETUP_SCRIPT",
    "SETTING_UP_GIT_HOOKS",
    "SETTING_UP_SKILLS",
    "STARTING_CONVERSATION",
    "READY",
    "ERROR",
})
# ``ConversationExecutionStatus`` in the published OpenAPI schema.
EXECUTION_STATUSES = frozenset({
    "idle",
    "running",
    "paused",
    "waiting_for_confirmation",
    "finished",
    "error",
    "stuck",
    "deleting",
})
# ``SandboxStatus`` in the published OpenAPI schema.
SANDBOX_STATUSES = frozenset({"STARTING", "RUNNING", "PAUSED", "ERROR", "MISSING"})

_GITHUB_REPOSITORY_REF = re.compile(
    r"https://github\.com/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([A-Za-z0-9][A-Za-z0-9._-]{0,99})\.git"
)
_REVISION_PATTERN = re.compile(r"[0-9a-f]{40,64}")
_BEARER_PATTERN = re.compile(r"(?i)bearer\s+\S+")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

_MAX_PROMPT_CHARS = 60_000
_MAX_DETAIL_CHARS = 200
_MAX_TITLE_CHARS = 200
_DISPATCHABLE_STATUSES = frozenset({EngineeringTaskStatus.PLANNED, EngineeringTaskStatus.QUEUED})


class OpenHandsCloudError(RuntimeError):
    """Sanitized adapter failure identified by a stable reason code.

    ``str(exc)`` is always a reason code. Provider text, when retained at all,
    is bounded and redacted in ``provider_detail``. ``ambiguous`` marks a
    mutation whose outcome is unknown and must be reconciled, never replayed.
    """

    def __init__(
        self,
        reason: str,
        *,
        status_code: int | None = None,
        request_id: str | None = None,
        correlation_id: str | None = None,
        ambiguous: bool = False,
        provider_detail: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code
        self.request_id = request_id
        self.correlation_id = correlation_id
        self.ambiguous = ambiguous
        self.provider_detail = provider_detail
        self.pending_link: Any = None

    def __str__(self) -> str:  # never include provider text or credentials
        return self.reason


def _flag(environ: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = (environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _seconds(
    environ: Mapping[str, str],
    name: str,
    default: float,
    *,
    minimum: float,
    maximum: float,
) -> float:
    raw = (environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise OpenHandsCloudError("openhands_cloud_timeout_configuration_invalid") from None
    if not (minimum <= value <= maximum):
        raise OpenHandsCloudError("openhands_cloud_timeout_configuration_invalid")
    return value


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class OpenHandsCloudSettings:
    """Configuration resolved from the environment.

    ``api_key`` is excluded from ``repr`` and never appears in ``redacted()``.
    """

    api_key: str = field(repr=False, default="")
    base_url: str = DEFAULT_BASE_URL
    enabled: bool = False
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 30.0
    max_response_bytes: int = 2_000_000
    # A configuration default must never start an agent loop on its own. The
    # authorized dispatch call site sets this explicitly per dispatch.
    initial_message_autorun: bool = False
    auth_scheme: str = DEFAULT_AUTH_SCHEME

    def __post_init__(self) -> None:
        if not isinstance(self.base_url, str) or not self.base_url.strip():
            raise OpenHandsCloudError("openhands_cloud_base_url_invalid")
        parsed = httpx.URL(self.base_url.strip())
        if parsed.scheme not in {"https", "http"}:
            raise OpenHandsCloudError("openhands_cloud_base_url_invalid")
        if parsed.scheme == "http" and parsed.host not in {"localhost", "127.0.0.1", "testserver"}:
            raise OpenHandsCloudError("openhands_cloud_base_url_insecure")
        if parsed.userinfo or parsed.query or parsed.fragment:
            raise OpenHandsCloudError("openhands_cloud_base_url_invalid")
        for name in ("connect_timeout_seconds", "read_timeout_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise OpenHandsCloudError("openhands_cloud_timeout_configuration_invalid")
        if (
            isinstance(self.max_response_bytes, bool)
            or not isinstance(self.max_response_bytes, int)
            or not 1024 <= self.max_response_bytes <= 50_000_000
        ):
            raise OpenHandsCloudError("openhands_cloud_response_limit_invalid")
        if self.auth_scheme not in AUTH_SCHEMES:
            raise OpenHandsCloudError("openhands_cloud_auth_scheme_invalid")
        if not isinstance(self.initial_message_autorun, bool):
            raise OpenHandsCloudError("openhands_cloud_autorun_flag_invalid")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "OpenHandsCloudSettings":
        source = os.environ if environ is None else environ
        return cls(
            api_key=(source.get(API_KEY_ENV) or "").strip(),
            base_url=(source.get(BASE_URL_ENV) or "").strip() or DEFAULT_BASE_URL,
            enabled=_flag(source, ENABLED_ENV, default=False),
            connect_timeout_seconds=_seconds(
                source, CONNECT_TIMEOUT_ENV, 5.0, minimum=0.5, maximum=30.0
            ),
            read_timeout_seconds=_seconds(
                source, READ_TIMEOUT_ENV, 30.0, minimum=1.0, maximum=180.0
            ),
            initial_message_autorun=_flag(source, AUTORUN_ENV, default=False),
            auth_scheme=(source.get(AUTH_SCHEME_ENV) or "").strip().lower()
            or DEFAULT_AUTH_SCHEME,
        )

    def redacted(self) -> dict[str, Any]:
        """Non-secret projection safe for logs, readiness, and API responses."""
        return {
            "provider": "openhands_cloud",
            "enabled": self.enabled,
            "base_url": self.base_url,
            "api_key_configured": bool(self.api_key),
            "connect_timeout_seconds": self.connect_timeout_seconds,
            "read_timeout_seconds": self.read_timeout_seconds,
            "initial_message_autorun": self.initial_message_autorun,
            "auth_scheme": self.auth_scheme,
            "auth_header": AUTH_SCHEMES[self.auth_scheme],
        }


@dataclass(frozen=True)
class OpenHandsTaskScope:
    """Trusted dispatch scope derived from one persisted KDO task contract."""

    tenant_id: str
    workspace_id: str
    task_id: str
    task_revision: int
    repository_full_name: str
    repository_id: int
    selected_repository: str
    selected_branch: str
    base_revision: str
    objective: str
    acceptance_criteria: tuple[str, ...]
    plan_digest: str
    plan_steps: tuple[str, ...]
    plan_reviewed_by: str


def _verified_repository_binding(task: EngineeringTaskContract) -> dict[str, Any]:
    """Fail closed unless the task carries a verified GitHub binding + base commit."""
    match = _GITHUB_REPOSITORY_REF.fullmatch(task.repository_ref or "")
    raw_binding = (task.metadata or {}).get("repository_binding")
    if match is None or not isinstance(raw_binding, dict):
        raise OpenHandsCloudError("openhands_cloud_repository_binding_unverified")
    binding = dict(raw_binding)
    repository_id = binding.get("repository_id")
    requested_ref = binding.get("requested_ref")
    commit_sha = binding.get("commit_sha")
    bound_by = binding.get("bound_by")
    base_revision = task.base_revision
    if (
        binding.get("provider") != "github"
        or not isinstance(binding.get("repository_full_name"), str)
        or binding["repository_full_name"].lower() != f"{match.group(1)}/{match.group(2)}".lower()
        or isinstance(repository_id, bool)
        or not isinstance(repository_id, int)
        or repository_id <= 0
        or not isinstance(base_revision, str)
        or not _REVISION_PATTERN.fullmatch(base_revision)
        or commit_sha != base_revision
        or not isinstance(requested_ref, str)
        or not _valid_branch_ref(requested_ref)
        or not isinstance(bound_by, str)
        or not bound_by.strip()
    ):
        raise OpenHandsCloudError("openhands_cloud_repository_binding_unverified")
    return binding


def _valid_branch_ref(value: str) -> bool:
    ref = value.strip()
    return bool(
        ref
        and len(ref) <= 255
        and not ref.startswith("-")
        and ".." not in ref
        and not _CONTROL_CHARS.search(ref)
        and not any(char.isspace() for char in ref)
    )


def trusted_scope_from_task(
    task: EngineeringTaskContract,
    *,
    tenant_id: str,
    workspace_id: str,
    dispatchable: bool = False,
) -> OpenHandsTaskScope:
    """Build the task scope from persisted state, or fail closed.

    Requires: an exact tenant/workspace match, an approved plan whose digest and
    reviewer survive re-verification, and a verified GitHub repository binding
    with an immutable base revision. No caller-supplied repository or branch is
    accepted.

    ``dispatchable=True`` additionally requires a plan-approved lifecycle status
    and is used before a conversation is created. Status reads pass
    ``dispatchable=False`` because a dispatched task legitimately moves on to
    running/review states while its approved plan evidence is unchanged.
    """
    if not isinstance(task, EngineeringTaskContract):
        raise OpenHandsCloudError("openhands_cloud_task_contract_required")
    if not isinstance(tenant_id, str) or not tenant_id.strip() or tenant_id != task.tenant_id:
        raise OpenHandsCloudError("openhands_cloud_tenant_scope_rejected")
    if not isinstance(workspace_id, str) or not workspace_id.strip() or workspace_id != task.workspace_id:
        raise OpenHandsCloudError("openhands_cloud_workspace_scope_rejected")
    if dispatchable and task.status not in _DISPATCHABLE_STATUSES:
        raise OpenHandsCloudError("openhands_cloud_task_not_plan_approved")

    review = dict((task.evidence or {}).get("plan_review") or {})
    if review.get("state") != "approved":
        raise OpenHandsCloudError("openhands_cloud_plan_not_approved")
    raw_steps = review.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps or any(
        not isinstance(step, str) or not step.strip() for step in raw_steps
    ):
        raise OpenHandsCloudError("openhands_cloud_approved_plan_invalid")
    steps = tuple(step.strip() for step in raw_steps)
    digest = hashlib.sha256(
        json.dumps(list(steps), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if review.get("digest") != digest or review.get("approved_digest") != digest:
        raise OpenHandsCloudError("openhands_cloud_plan_digest_mismatch")
    reviewed_by = review.get("reviewed_by")
    if not isinstance(reviewed_by, str) or not reviewed_by.strip():
        raise OpenHandsCloudError("openhands_cloud_plan_reviewer_required")

    binding = _verified_repository_binding(task)
    repository_full_name = str(binding["repository_full_name"])
    return OpenHandsTaskScope(
        tenant_id=task.tenant_id,
        workspace_id=task.workspace_id,
        task_id=task.task_id,
        task_revision=task.revision,
        repository_full_name=repository_full_name,
        repository_id=int(binding["repository_id"]),
        selected_repository=repository_full_name,
        selected_branch=str(binding["requested_ref"]).strip(),
        base_revision=str(task.base_revision),
        objective=task.objective,
        acceptance_criteria=tuple(task.acceptance_criteria),
        plan_digest=digest,
        plan_steps=steps,
        plan_reviewed_by=reviewed_by.strip(),
    )


@dataclass(frozen=True)
class OpenHandsStartTask:
    """Bounded projection of ``AppConversationStartTask``.

    An unrecognized status is reported as ``unknown`` and is never treated as
    success.
    """

    id: str
    status: str
    status_recognized: bool
    app_conversation_id: str | None = None
    sandbox_id: str | None = None
    agent_server_url: str | None = None
    detail: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    request_id: str | None = None
    correlation_id: str | None = None

    @property
    def ready(self) -> bool:
        return self.status == "READY"

    @property
    def failed(self) -> bool:
        return self.status == "ERROR"


@dataclass(frozen=True)
class OpenHandsConversation:
    """Bounded projection of ``AppConversation``; the session key is never retained."""

    id: str
    sandbox_id: str | None = None
    selected_repository: str | None = None
    selected_branch: str | None = None
    title: str | None = None
    execution_status: str | None = None
    execution_status_recognized: bool = False
    sandbox_status: str | None = None
    sandbox_status_recognized: bool = False
    session_api_key_present: bool = False
    created_at: str | None = None
    updated_at: str | None = None
    request_id: str | None = None
    correlation_id: str | None = None


@dataclass(frozen=True)
class OpenHandsConversationPage:
    items: tuple[OpenHandsConversation, ...]
    next_page_id: str | None = None
    request_id: str | None = None
    correlation_id: str | None = None


@dataclass(frozen=True)
class OpenHandsReadiness:
    """Non-mutating readiness report. ``mutating`` is invariantly False."""

    status: str
    reason_code: str
    checked: bool
    base_url: str
    status_code: int | None = None
    correlation_id: str | None = None
    mutating: bool = False

    @property
    def ready(self) -> bool:
        return self.status == "ready"


@dataclass(frozen=True)
class _HttpResult:
    payload: Any
    request_id: str | None
    correlation_id: str


_STATUS_REASONS = {
    400: "openhands_cloud_request_invalid",
    401: "openhands_cloud_authentication_failed",
    403: "openhands_cloud_authentication_failed",
    404: "openhands_cloud_not_found",
    409: "openhands_cloud_conflict",
    422: "openhands_cloud_request_invalid",
    429: "openhands_cloud_rate_limited",
}


class OpenHandsCloudClient:
    """Narrow async client for the documented OpenHands Cloud control plane."""

    def __init__(
        self,
        settings: OpenHandsCloudSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(settings, OpenHandsCloudSettings):
            raise OpenHandsCloudError("openhands_cloud_settings_required")
        if not settings.api_key:
            raise OpenHandsCloudError("openhands_cloud_api_key_not_configured")
        self.settings = settings
        self._secret = settings.api_key
        timeout = httpx.Timeout(
            settings.read_timeout_seconds, connect=settings.connect_timeout_seconds
        )
        # Redirects stay disabled so the bearer credential is never forwarded
        # to a host other than the configured base URL.
        # Exactly one credential header is sent, chosen by the configured
        # scheme. Sending both would duplicate the key into a header the
        # provider does not expect.
        credential_header = (
            {"Authorization": f"Bearer {settings.api_key}"}
            if settings.auth_scheme == "bearer"
            else {"X-Access-Token": settings.api_key}
        )
        self._http = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
            headers={
                **credential_header,
                "Accept": "application/json",
                "User-Agent": "KDO-Engineering-Vertical/1.0",
            },
        )

    async def close(self) -> None:
        await self._http.aclose()

    def _redact(self, value: str) -> str:
        text = _BEARER_PATTERN.sub("Bearer [redacted]", str(value))
        if self._secret:
            text = text.replace(self._secret, "[redacted]")
        return _CONTROL_CHARS.sub(" ", text)[:_MAX_DETAIL_CHARS]

    @staticmethod
    def _provider_detail(response: httpx.Response) -> str | None:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        detail: Any = None
        if isinstance(payload, dict):
            for key in ("detail", "message", "error"):
                candidate = payload.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    detail = candidate
                    break
                if isinstance(candidate, list) and candidate:
                    detail = json.dumps(candidate[:3], default=str)
                    break
        if detail is None and response.text:
            detail = response.text
        if detail is None:
            return None
        return str(detail)[:1000]

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        mutation: bool = False,
    ) -> _HttpResult:
        correlation_id = uuid.uuid4().hex
        try:
            response = await self._http.request(method, path, params=params, json=json_body)
        except httpx.TimeoutException:
            raise OpenHandsCloudError(
                "openhands_cloud_timeout",
                ambiguous=mutation,
                correlation_id=correlation_id,
            ) from None
        except httpx.TransportError:
            raise OpenHandsCloudError(
                "openhands_cloud_transport_error",
                ambiguous=mutation,
                correlation_id=correlation_id,
            ) from None
        except httpx.HTTPError:
            raise OpenHandsCloudError(
                "openhands_cloud_transport_error",
                ambiguous=mutation,
                correlation_id=correlation_id,
            ) from None

        request_id = response.headers.get("x-request-id") or response.headers.get(
            "x-correlation-id"
        )
        if response.status_code >= 400:
            reason = _STATUS_REASONS.get(response.status_code)
            if reason is None:
                reason = (
                    "openhands_cloud_provider_unavailable"
                    if response.status_code >= 500
                    else "openhands_cloud_unexpected_status"
                )
            detail = self._provider_detail(response)
            raise OpenHandsCloudError(
                reason,
                status_code=response.status_code,
                request_id=request_id,
                correlation_id=correlation_id,
                ambiguous=mutation and response.status_code >= 500,
                provider_detail=self._redact(detail) if detail else None,
            )

        if len(response.content) > self.settings.max_response_bytes:
            raise OpenHandsCloudError(
                "openhands_cloud_response_too_large",
                status_code=response.status_code,
                request_id=request_id,
                correlation_id=correlation_id,
            )
        if response.status_code == 204 or not response.content:
            payload: Any = None
        else:
            try:
                payload = response.json()
            except ValueError:
                raise OpenHandsCloudError(
                    "openhands_cloud_response_not_json",
                    status_code=response.status_code,
                    request_id=request_id,
                    correlation_id=correlation_id,
                ) from None
        return _HttpResult(payload=payload, request_id=request_id, correlation_id=correlation_id)

    def _invalid_response(self, result: _HttpResult) -> OpenHandsCloudError:
        return OpenHandsCloudError(
            "openhands_cloud_response_invalid",
            request_id=result.request_id,
            correlation_id=result.correlation_id,
        )

    def _parse_start_task(self, payload: Any, result: _HttpResult) -> OpenHandsStartTask:
        if not isinstance(payload, dict):
            raise self._invalid_response(result)
        start_task_id = payload.get("id")
        if not isinstance(start_task_id, str) or not start_task_id.strip():
            raise self._invalid_response(result)
        raw_status = payload.get("status")
        recognized = isinstance(raw_status, str) and raw_status in START_TASK_STATUSES
        status = raw_status if recognized else "unknown"
        app_conversation_id = self._optional_text(payload.get("app_conversation_id"), result)
        agent_server_url = self._optional_text(payload.get("agent_server_url"), result)
        if agent_server_url is not None:
            try:
                scheme = httpx.URL(agent_server_url).scheme
            except (httpx.InvalidURL, TypeError):
                raise self._invalid_response(result) from None
            if scheme not in {"http", "https"}:
                raise self._invalid_response(result)
        if status == "READY" and not app_conversation_id:
            # A READY start task must expose its conversation; otherwise the
            # caller cannot poll execution status and must not assume success.
            raise self._invalid_response(result)
        detail = self._optional_text(payload.get("detail"), result)
        return OpenHandsStartTask(
            id=start_task_id.strip(),
            status=status,
            status_recognized=recognized,
            app_conversation_id=app_conversation_id,
            sandbox_id=self._optional_text(payload.get("sandbox_id"), result),
            agent_server_url=agent_server_url,
            detail=self._redact(detail) if detail else None,
            created_at=self._optional_text(payload.get("created_at"), result),
            updated_at=self._optional_text(payload.get("updated_at"), result),
            request_id=result.request_id,
            correlation_id=result.correlation_id,
        )

    def _optional_text(self, value: Any, result: _HttpResult) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise self._invalid_response(result)
        return value.strip() or None

    def _parse_conversation(self, payload: Any, result: _HttpResult) -> OpenHandsConversation:
        if not isinstance(payload, dict):
            raise self._invalid_response(result)
        conversation_id = payload.get("id")
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise self._invalid_response(result)
        execution_status = self._optional_text(payload.get("execution_status"), result)
        sandbox_status = self._optional_text(payload.get("sandbox_status"), result)
        session_key = payload.get("session_api_key")
        return OpenHandsConversation(
            id=conversation_id.strip(),
            sandbox_id=self._optional_text(payload.get("sandbox_id"), result),
            selected_repository=self._optional_text(payload.get("selected_repository"), result),
            selected_branch=self._optional_text(payload.get("selected_branch"), result),
            title=self._optional_text(payload.get("title"), result),
            execution_status=execution_status,
            execution_status_recognized=execution_status in EXECUTION_STATUSES,
            sandbox_status=sandbox_status,
            sandbox_status_recognized=sandbox_status in SANDBOX_STATUSES,
            # Presence only: the session key is a conversation-scoped credential
            # and is deliberately never retained or returned.
            session_api_key_present=bool(isinstance(session_key, str) and session_key.strip()),
            created_at=self._optional_text(payload.get("created_at"), result),
            updated_at=self._optional_text(payload.get("updated_at"), result),
            request_id=result.request_id,
            correlation_id=result.correlation_id,
        )

    @staticmethod
    def _validated_id(value: Any, *, reason: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise OpenHandsCloudError(reason)
        candidate = value.strip()
        try:
            uuid.UUID(candidate)
        except (ValueError, AttributeError, TypeError):
            raise OpenHandsCloudError(reason) from None
        return candidate

    async def start_conversation(self, request: Mapping[str, Any]) -> OpenHandsStartTask:
        """``POST /api/v1/app-conversations``. A non-retryable mutation."""
        if not isinstance(request, Mapping) or not request:
            raise OpenHandsCloudError("openhands_cloud_request_body_required")
        result = await self._request(
            "POST",
            f"{API_PREFIX}/app-conversations",
            json_body=dict(request),
            mutation=True,
        )
        return self._parse_start_task(result.payload, result)

    async def get_start_task(self, start_task_id: str) -> OpenHandsStartTask | None:
        """``GET /api/v1/app-conversations/start-tasks?ids=...``."""
        validated = self._validated_id(
            start_task_id, reason="openhands_cloud_start_task_id_invalid"
        )
        result = await self._request(
            "GET",
            f"{API_PREFIX}/app-conversations/start-tasks",
            params={"ids": validated},
        )
        if result.payload is None:
            return None
        if not isinstance(result.payload, list):
            raise self._invalid_response(result)
        candidates = [item for item in result.payload if isinstance(item, dict)]
        for item in candidates:
            start_task = self._parse_start_task(item, result)
            if start_task.id.lower() == validated.lower():
                return start_task
        if candidates:
            # A batch response that cannot be tied to the requested id must not
            # be reported as this task's provider state.
            raise self._invalid_response(result)
        return None

    async def get_conversation(self, conversation_id: str) -> OpenHandsConversation | None:
        """``GET /api/v1/app-conversations?ids=...``."""
        validated = self._validated_id(
            conversation_id, reason="openhands_cloud_conversation_id_invalid"
        )
        result = await self._request(
            "GET",
            f"{API_PREFIX}/app-conversations",
            params={"ids": validated},
        )
        if result.payload is None:
            return None
        if not isinstance(result.payload, list):
            raise self._invalid_response(result)
        candidates = [item for item in result.payload if isinstance(item, dict)]
        for item in candidates:
            conversation = self._parse_conversation(item, result)
            if conversation.id.lower() == validated.lower():
                return conversation
        if candidates:
            raise self._invalid_response(result)
        return None

    async def search_conversations(
        self,
        *,
        limit: int = 20,
        page_id: str | None = None,
        title_contains: str | None = None,
    ) -> OpenHandsConversationPage:
        """``GET /api/v1/app-conversations/search`` (read-only, paginated)."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise OpenHandsCloudError("openhands_cloud_search_limit_invalid")
        params: dict[str, Any] = {"limit": limit}
        if page_id is not None:
            if not isinstance(page_id, str) or not page_id.strip():
                raise OpenHandsCloudError("openhands_cloud_page_id_invalid")
            params["page_id"] = page_id.strip()
        if title_contains is not None:
            if not isinstance(title_contains, str) or not title_contains.strip():
                raise OpenHandsCloudError("openhands_cloud_title_filter_invalid")
            params["title__contains"] = title_contains.strip()[:200]
        result = await self._request(
            "GET", f"{API_PREFIX}/app-conversations/search", params=params
        )
        if not isinstance(result.payload, dict):
            raise self._invalid_response(result)
        raw_items = result.payload.get("items")
        if not isinstance(raw_items, list):
            raise self._invalid_response(result)
        items = tuple(
            self._parse_conversation(item, result)
            for item in raw_items
            if isinstance(item, dict)
        )
        return OpenHandsConversationPage(
            items=items,
            next_page_id=self._optional_text(result.payload.get("next_page_id"), result),
            request_id=result.request_id,
            correlation_id=result.correlation_id,
        )

    async def probe_readiness(self) -> OpenHandsReadiness:
        """Non-mutating readiness probe against a documented read endpoint."""
        try:
            await self._request(
                "GET", f"{API_PREFIX}/app-conversations/search", params={"limit": 1}
            )
        except OpenHandsCloudError as exc:
            return OpenHandsReadiness(
                status=(
                    "unauthorized"
                    if exc.reason == "openhands_cloud_authentication_failed"
                    else "unavailable"
                ),
                reason_code=exc.reason,
                checked=True,
                base_url=self.settings.base_url,
                status_code=exc.status_code,
                correlation_id=exc.correlation_id,
            )
        return OpenHandsReadiness(
            status="ready",
            reason_code="openhands_cloud_ready",
            checked=True,
            base_url=self.settings.base_url,
        )


@dataclass(frozen=True)
class OpenHandsConversationLink:
    """Durable association between one KDO task revision and one conversation.

    This is the only record KDO keeps about a provider conversation. It carries
    identifiers and provenance, never credentials, and it is not authority.
    """

    tenant_id: str
    workspace_id: str
    task_id: str
    task_revision: int
    plan_digest: str
    repository_full_name: str
    base_revision: str
    start_task_id: str
    app_conversation_id: str | None
    sandbox_id: str | None
    agent_server_url: str | None
    start_task_status: str
    correlation_id: str | None
    created_at: str
    provider: str = "openhands_cloud"
    authoritative: bool = False
    verification_status: str = "not_verified"
    execution_authority_granted: bool = False
    publish_authorized: bool = False

    def as_evidence(self) -> dict[str, Any]:
        """Non-secret projection for logs, projections, and API responses."""
        return {
            "provider": self.provider,
            "task_id": self.task_id,
            "task_revision": self.task_revision,
            "plan_digest": self.plan_digest,
            "repository_full_name": self.repository_full_name,
            "base_revision": self.base_revision,
            "start_task_id": self.start_task_id,
            "app_conversation_id": self.app_conversation_id,
            "sandbox_id": self.sandbox_id,
            "agent_server_url": self.agent_server_url,
            "start_task_status": self.start_task_status,
            "correlation_id": self.correlation_id,
            "created_at": self.created_at,
            "authoritative": self.authoritative,
            "verification_status": self.verification_status,
            "execution_authority_granted": self.execution_authority_granted,
            "publish_authorized": self.publish_authorized,
        }


@runtime_checkable
class OpenHandsConversationLinkStore(Protocol):
    """Typed persistence seam for conversation links.

    Implementations must be durable and workspace-scoped, and ``put`` must be
    idempotent for one ``(tenant_id, workspace_id, task_id)``. No in-memory
    implementation ships in this module: an unpersisted association would let a
    second dispatch create a duplicate conversation, so absence fails closed.
    """

    def get(
        self, *, tenant_id: str, workspace_id: str, task_id: str
    ) -> OpenHandsConversationLink | None: ...

    def put(self, link: OpenHandsConversationLink) -> OpenHandsConversationLink: ...


class NullConversationLinkStore:
    """Fail-closed store used until a durable task association exists."""

    def get(
        self, *, tenant_id: str, workspace_id: str, task_id: str
    ) -> OpenHandsConversationLink | None:
        raise OpenHandsCloudError("openhands_conversation_link_persistence_unavailable")

    def put(self, link: OpenHandsConversationLink) -> OpenHandsConversationLink:
        raise OpenHandsCloudError("openhands_conversation_link_persistence_unavailable")


@dataclass(frozen=True)
class OpenHandsDispatchPlan:
    """Pure, validated dispatch plan. Never authorization to dispatch."""

    task_id: str
    tenant_id: str
    workspace_id: str
    task_revision: int
    plan_digest: str
    repository_full_name: str
    base_revision: str
    role: str
    prompt_sha256: str
    prompt_manifest: Mapping[str, Any]
    request: Mapping[str, Any]
    dispatch_authorized: bool = False
    publish_authorized: bool = False


@dataclass(frozen=True)
class OpenHandsConversationStatus:
    """Read-only status projection; provider state is evidence, not verification."""

    link: OpenHandsConversationLink
    start_task: OpenHandsStartTask | None
    conversation: OpenHandsConversation | None
    authoritative: bool = False
    verification_status: str = "not_verified"
    execution_authority_granted: bool = False
    publish_authorized: bool = False


class OpenHandsCloudTaskProvider:
    """Provider adapter behind the KDO engineering vertical task boundary.

    Nothing here dispatches automatically: a caller must enable the flag, hold
    an approved plan, and supply a durable link store. Provider output is
    returned as untrusted evidence with authority flags pinned to False.
    """

    provider = "openhands_cloud"

    def __init__(
        self,
        *,
        settings: OpenHandsCloudSettings,
        client: OpenHandsCloudClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        link_store: OpenHandsConversationLinkStore | None = None,
        prompt_assembler: EngineeringPromptAssembler | None = None,
        role: str = "implementer",
    ) -> None:
        if not isinstance(settings, OpenHandsCloudSettings):
            raise OpenHandsCloudError("openhands_cloud_settings_required")
        if not isinstance(role, str) or not role.strip():
            raise OpenHandsCloudError("openhands_cloud_role_required")
        self.settings = settings
        self._client = client
        self._transport = transport
        self._owns_client = False
        self._link_store = link_store or NullConversationLinkStore()
        self._prompt_assembler = prompt_assembler or EngineeringPromptAssembler()
        self.role = role.strip()

    def _require_enabled(self) -> None:
        if not self.settings.enabled:
            raise OpenHandsCloudError("openhands_cloud_provider_disabled")

    def _client_or_raise(self) -> OpenHandsCloudClient:
        self._require_enabled()
        if self._client is None:
            self._client = OpenHandsCloudClient(self.settings, transport=self._transport)
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.close()
        self._client = None
        self._owns_client = False

    def _resolve_store(
        self, link_store: OpenHandsConversationLinkStore | None
    ) -> OpenHandsConversationLinkStore:
        store = link_store or self._link_store
        if not callable(getattr(store, "get", None)) or not callable(getattr(store, "put", None)):
            raise OpenHandsCloudError("openhands_conversation_link_store_invalid")
        return store

    def _assemble_prompt(self, scope: OpenHandsTaskScope) -> tuple[str, dict[str, Any]]:
        assignment = EngineeringTaskAssignment(
            task_id=scope.task_id,
            role=self.role,
            objective=scope.objective,
            acceptance_criteria=scope.acceptance_criteria,
            deliverables=(
                f"Changes limited to {scope.repository_full_name} at base commit {scope.base_revision}.",
            ),
            policy_refs=("KDO engineering shared policy v1",),
            context={
                "repository_full_name": scope.repository_full_name,
                "base_revision": scope.base_revision,
                "approved_plan_digest": scope.plan_digest,
                "approved_plan_steps": list(scope.plan_steps),
            },
        )
        try:
            prompt, manifest = self._prompt_assembler.assemble(assignment)
        except PromptAssemblyError as exc:
            raise OpenHandsCloudError(
                f"openhands_cloud_prompt_assembly_failed:{exc}"
            ) from None
        if len(prompt) > _MAX_PROMPT_CHARS:
            raise OpenHandsCloudError("openhands_cloud_prompt_too_large")
        return prompt, manifest

    def plan_dispatch(
        self,
        task: EngineeringTaskContract,
        *,
        tenant_id: str,
        workspace_id: str,
        autorun: bool | None = None,
    ) -> OpenHandsDispatchPlan:
        """Validate scope and build the documented request body. No network call.

        ``autorun`` sets the documented ``initial_message.run`` value. It is
        decided by the KDO dispatch call site at the authorization boundary, not
        by a configuration default: when omitted the configured setting applies,
        which defaults to ``False``. It only controls whether the agent loop
        starts inside an already authorized conversation; it grants nothing.
        """
        scope = trusted_scope_from_task(
            task, tenant_id=tenant_id, workspace_id=workspace_id, dispatchable=True
        )
        self._require_enabled()
        if autorun is not None and not isinstance(autorun, bool):
            raise OpenHandsCloudError("openhands_cloud_autorun_flag_invalid")
        start_agent = (
            self.settings.initial_message_autorun if autorun is None else autorun
        )
        prompt, manifest = self._assemble_prompt(scope)
        correlation_id = uuid.uuid4().hex
        request = {
            "initial_message": {
                "role": "user",
                "content": [{"type": "text", "text": prompt}],
                "run": bool(start_agent),
            },
            "selected_repository": scope.selected_repository,
            "selected_branch": scope.selected_branch,
            "title": f"KDO engineering task {scope.task_id}"[:_MAX_TITLE_CHARS],
            "observability_tags": ["kdo", "kdo-engineering-vertical"],
            "observability_metadata": {"kdo_correlation_id": correlation_id},
        }
        return OpenHandsDispatchPlan(
            task_id=scope.task_id,
            tenant_id=scope.tenant_id,
            workspace_id=scope.workspace_id,
            task_revision=scope.task_revision,
            plan_digest=scope.plan_digest,
            repository_full_name=scope.repository_full_name,
            base_revision=scope.base_revision,
            role=self.role,
            prompt_sha256=str(manifest.get("assembled_prompt_sha256") or ""),
            prompt_manifest=manifest,
            request=request,
        )

    async def create_task_conversation(
        self,
        task: EngineeringTaskContract,
        *,
        tenant_id: str,
        workspace_id: str,
        link_store: OpenHandsConversationLinkStore | None = None,
        autorun: bool | None = None,
    ) -> OpenHandsConversationLink:
        """Create (or return) the single provider conversation for a task revision.

        Idempotency is enforced by KDO, not the provider: an existing link for
        the same approved plan digest and base revision is returned without a
        second ``POST``; a link for a different plan fails closed for operator
        reconciliation.
        """
        plan = self.plan_dispatch(
            task, tenant_id=tenant_id, workspace_id=workspace_id, autorun=autorun
        )
        store = self._resolve_store(link_store)
        try:
            existing = store.get(
                tenant_id=plan.tenant_id,
                workspace_id=plan.workspace_id,
                task_id=plan.task_id,
            )
        except OpenHandsCloudError:
            raise
        except Exception:
            # Cannot prove no prior conversation exists: refuse to mutate.
            raise OpenHandsCloudError(
                "openhands_conversation_link_persistence_unavailable"
            ) from None
        if existing is not None:
            if (
                existing.plan_digest == plan.plan_digest
                and existing.base_revision == plan.base_revision
            ):
                return existing
            raise OpenHandsCloudError("openhands_conversation_link_stale")

        client = self._client_or_raise()
        start_task = await client.start_conversation(plan.request)
        link = OpenHandsConversationLink(
            tenant_id=plan.tenant_id,
            workspace_id=plan.workspace_id,
            task_id=plan.task_id,
            task_revision=plan.task_revision,
            plan_digest=plan.plan_digest,
            repository_full_name=plan.repository_full_name,
            base_revision=plan.base_revision,
            start_task_id=start_task.id,
            app_conversation_id=start_task.app_conversation_id,
            sandbox_id=start_task.sandbox_id,
            agent_server_url=start_task.agent_server_url,
            start_task_status=start_task.status,
            correlation_id=start_task.correlation_id,
            created_at=_utc_now_iso(),
        )
        try:
            return store.put(link)
        except OpenHandsCloudError:
            raise
        except Exception:
            error = OpenHandsCloudError(
                "openhands_conversation_link_persistence_failed",
                ambiguous=True,
                correlation_id=start_task.correlation_id,
            )
            # The conversation exists but is unrecorded; expose it so an
            # operator can reconcile instead of dispatching a duplicate.
            error.pending_link = link
            raise error from None

    async def get_task_conversation(
        self,
        task: EngineeringTaskContract,
        *,
        tenant_id: str,
        workspace_id: str,
        link_store: OpenHandsConversationLinkStore | None = None,
    ) -> OpenHandsConversationStatus:
        """Read provider status for the task's recorded conversation."""
        scope = trusted_scope_from_task(task, tenant_id=tenant_id, workspace_id=workspace_id)
        self._require_enabled()
        store = self._resolve_store(link_store)
        try:
            link = store.get(
                tenant_id=scope.tenant_id,
                workspace_id=scope.workspace_id,
                task_id=scope.task_id,
            )
        except OpenHandsCloudError:
            raise
        except Exception:
            raise OpenHandsCloudError(
                "openhands_conversation_link_persistence_unavailable"
            ) from None
        if link is None:
            raise OpenHandsCloudError("openhands_conversation_link_not_found")
        client = self._client_or_raise()
        start_task = await client.get_start_task(link.start_task_id)
        conversation = None
        if link.app_conversation_id:
            conversation = await client.get_conversation(link.app_conversation_id)
        return OpenHandsConversationStatus(
            link=link, start_task=start_task, conversation=conversation
        )

    async def readiness(self) -> OpenHandsReadiness:
        """Non-mutating readiness; never creates a conversation."""
        if not self.settings.enabled:
            return OpenHandsReadiness(
                status="disabled",
                reason_code="openhands_cloud_provider_disabled",
                checked=False,
                base_url=self.settings.base_url,
            )
        if not self.settings.api_key:
            return OpenHandsReadiness(
                status="not_configured",
                reason_code="openhands_cloud_api_key_not_configured",
                checked=False,
                base_url=self.settings.base_url,
            )
        return await self._client_or_raise().probe_readiness()


def build_openhands_cloud_provider_from_environment(
    *,
    environ: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    link_store: OpenHandsConversationLinkStore | None = None,
    role: str = "implementer",
) -> OpenHandsCloudTaskProvider | None:
    """Host composition seam: ``None`` unless ``KDO_OPENHANDS_CLOUD_ENABLED`` is on.

    Returning ``None`` keeps the integration out of every existing call path and
    creates no HTTP client at boot. An enabled-but-unkeyed provider is still
    returned so readiness can report ``not_configured`` and dispatch fails
    closed; a missing key never crashes application startup.
    """
    source = os.environ if environ is None else environ
    if not _flag(source, ENABLED_ENV, default=False):
        return None
    return OpenHandsCloudTaskProvider(
        settings=OpenHandsCloudSettings.from_environment(source),
        transport=transport,
        link_store=link_store,
        role=role,
    )
