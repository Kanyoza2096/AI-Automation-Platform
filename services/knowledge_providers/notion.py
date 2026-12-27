"""Read-only Notion knowledge provider (disabled by default).

Notion is an *optional external* knowledge source. It never replaces KDO's
native Knowledge Engine: retrieval is composed native-first in
``services/knowledge_providers/contracts.py`` and this module can only append
supplemental, clearly labelled evidence.

Verified contract (fetched 2026-12-26 from developers.notion.com):

* ``POST /v1/search`` - "Search returns pages and data sources that the
  connection can access"; body carries ``query``/``page_size``/
  ``start_cursor``/``filter``; ``filter.property = "object"`` with a value of
  ``"page"`` or ``"data_source"``; ``filter.in_trash`` lists trash. Requests use
  the ``Notion-Version`` header, which is required.
* ``GET /v1/pages/{page_id}`` - page object with ``parent``, ``in_trash``,
  ``last_edited_time``, ``url``. ``archived`` was removed in ``2026-03-11``.
* ``GET /v1/blocks/{block_id}/children`` - page content as blocks.
* ``GET /v1/users/me`` - retrieve the token's own bot user; used as the
  non-mutating readiness probe.
* Error codes: 401 ``unauthorized`` (revoked/expired token or revoked policy),
  403 ``restricted_resource``, 404 ``object_not_found`` (absent *or* not shared
  with the connection), 429 ``rate_limited``, 5xx unavailable, 529 overloaded.
* Capabilities: "Read content" is the only capability this integration needs.

Security boundaries enforced here:

1. **Default off.** Nothing reads a credential or opens a socket unless
   ``KDO_NOTION_KNOWLEDGE_ENABLED`` is truthy. A workspace with no binding is
   refused before any credential is resolved.
2. **Per-workspace binding.** A retrieval is always scoped to exactly one
   ``WorkspaceNotionBinding``. Credentials are resolved per workspace through
   ``NotionCredentialResolver``; there is no global fallback token.
3. **Permission-safe scope, not just token scope.** A Notion token sees every
   page shared with the connection, which can span tenants. Every candidate is
   therefore verified to descend from one of the binding's allowed roots before
   it can become evidence; a bounded ancestor walk reports
   ``outside_workspace_scope`` instead of trusting the search result.
4. **Read-only by construction.** Every request is checked against an explicit
   allowlist of read operations; any other method or path raises
   ``notion_operation_not_permitted`` before a request is sent. This module
   contains no write, publish, comment or page-creation call.
5. **No secret exposure.** The token lives in ``NotionCredential`` (excluded
   from ``repr``), is never logged, persisted or returned, and provider error
   text is bounded and redacted before it is retained.
6. **No authority.** Evidence produced here is ``external_unverified_evidence``.
   ``grants_authority`` and ``publish_permitted`` are structurally ``False``.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

import httpx

from core.redaction import sanitize_error_message
from services.knowledge_providers.contracts import (
    DEFAULT_EXTERNAL_LIMIT,
    MAX_EXCERPT_CHARS,
    MAX_EXTERNAL_LIMIT,
    MAX_SOURCE_ID_CHARS,
    MAX_TITLE_CHARS,
    MAX_URL_CHARS,
    REASON_CREDENTIALS_MISSING,
    REASON_PROVIDER_DISABLED,
    REASON_QUERY_EMPTY,
    REASON_WORKSPACE_NOT_BOUND,
    SOURCE_KIND_DATA_SOURCE,
    SOURCE_KIND_PAGE,
    STATUS_DISABLED,
    STATUS_NOT_BOUND,
    STATUS_NOT_CONFIGURED,
    STATUS_OK,
    STATUS_PARTIAL,
    STATUS_UNAUTHORIZED,
    STATUS_UNAVAILABLE,
    ExternalKnowledgeResult,
    ExternalKnowledgeSnippet,
    ExternalRetrievalAuditEntry,
    KnowledgeAuditSink,
    SourceExclusion,
    query_fingerprint,
    sanitize_external_text,
    utc_now_iso,
)

PROVIDER_NAME = "notion"

ENABLED_ENV = "KDO_NOTION_KNOWLEDGE_ENABLED"
TOKEN_ENV = "KDO_NOTION_INTEGRATION_TOKEN"
ALLOWED_WORKSPACES_ENV = "KDO_NOTION_ALLOWED_WORKSPACES"
BINDINGS_ENV = "KDO_NOTION_WORKSPACE_BINDINGS"
API_VERSION_ENV = "KDO_NOTION_API_VERSION"
BASE_URL_ENV = "KDO_NOTION_BASE_URL"
CONNECT_TIMEOUT_ENV = "KDO_NOTION_CONNECT_TIMEOUT_SECONDS"
READ_TIMEOUT_ENV = "KDO_NOTION_READ_TIMEOUT_SECONDS"
MAX_SOURCE_AGE_ENV = "KDO_NOTION_MAX_SOURCE_AGE_SECONDS"
MAX_RESULTS_ENV = "KDO_NOTION_MAX_RESULTS"
INCLUDE_CONTENT_ENV = "KDO_NOTION_INCLUDE_CONTENT"
SEARCH_OBJECT_TYPES_ENV = "KDO_NOTION_SEARCH_OBJECT_TYPES"
MAX_VERIFICATION_REQUESTS_ENV = "KDO_NOTION_MAX_VERIFICATION_REQUESTS"

DEFAULT_BASE_URL = "https://api.notion.com"
# Current documented API version ("Versioning": the header is required).
DEFAULT_API_VERSION = "2026-12-01"
ALLOWED_HOSTS = frozenset({"api.notion.com"})
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "testserver"})
RESERVED_WORKSPACE_IDS = frozenset({"default", "unbound", "platform"})

# Read operations this provider is allowed to perform. Anything else fails
# closed before the request leaves the process.
_READ_OPERATIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("POST", re.compile(r"^/v1/search$")),
    ("GET", re.compile(r"^/v1/users/me$")),
    ("GET", re.compile(r"^/v1/pages/[0-9a-fA-F-]{32,36}$")),
    ("GET", re.compile(r"^/v1/blocks/[0-9a-fA-F-]{32,36}/children$")),
)

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TOKEN_PREFIX = re.compile(r"\b(?:ntn|secret)_[A-Za-z0-9]{8,}\b")
_NOTION_ID = re.compile(r"^[0-9a-f]{32}$")
# Per-retrieval request budget: the most Notion calls (search, ancestor walks,
# excerpt reads) one retrieval may spend before it stops and reports.
DEFAULT_MAX_VERIFICATION_REQUESTS = 24
_MAX_DETAIL_CHARS = 200
_MAX_TITLE_PROPERTY_CHARS = 400


class NotionKnowledgeError(RuntimeError):
    """Sanitized provider failure identified by a stable reason code.

    ``str(exc)`` is the reason code only. Provider text, when retained, is
    bounded and redacted in ``provider_detail``.
    """

    def __init__(
        self,
        reason: str,
        *,
        status_code: int | None = None,
        request_id: str | None = None,
        provider_detail: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code
        self.request_id = request_id
        self.provider_detail = provider_detail

    def __str__(self) -> str:
        return self.reason


def _flag(environ: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = (environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _bounded_float(
    environ: Mapping[str, str], name: str, default: float, *, minimum: float, maximum: float
) -> float:
    raw = (environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise NotionKnowledgeError("notion_configuration_invalid") from None
    if not (minimum <= value <= maximum):
        raise NotionKnowledgeError("notion_configuration_invalid")
    return value


def _bounded_int(
    environ: Mapping[str, str], name: str, default: int, *, minimum: int, maximum: int
) -> int:
    raw = (environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise NotionKnowledgeError("notion_configuration_invalid") from None
    if not (minimum <= value <= maximum):
        raise NotionKnowledgeError("notion_configuration_invalid")
    return value


def normalize_notion_id(value: Any) -> str:
    """Normalize a Notion id to its undashed lowercase 32-hex form."""
    raw = str(value or "").strip().lower().replace("-", "")
    if len(raw) != 32 or not _NOTION_ID.match(raw):
        return ""
    return raw


def _id_set(values: Sequence[Any]) -> frozenset[str]:
    normalized = {normalize_notion_id(value) for value in values or ()}
    return frozenset(item for item in normalized if item)


@dataclass(frozen=True)
class NotionCredential:
    """One workspace-scoped Notion credential.

    ``token`` is excluded from ``repr`` and is never included in any projection.
    """

    token: str = field(repr=False, default="")
    credential_ref: str = ""

    def __post_init__(self) -> None:
        if not str(self.token or "").strip():
            raise NotionKnowledgeError("notion_credential_empty")
        if len(str(self.credential_ref or "").strip()) > 200:
            raise NotionKnowledgeError("notion_credential_ref_too_long")

    @property
    def configured(self) -> bool:
        return bool(str(self.token or "").strip())


@runtime_checkable
class NotionCredentialResolver(Protocol):
    """Resolves the credential for exactly one KDO workspace."""

    def resolve(self, workspace_id: str) -> NotionCredential | None: ...


@dataclass(frozen=True)
class WorkspaceNotionBinding:
    """The pages a KDO workspace is allowed to read in Notion.

    A binding is the tenant boundary. It is not a credential: it records which
    Notion roots belong to this workspace so that a token shared across tenants
    cannot leak another tenant's pages into this workspace's retrieval.
    """

    workspace_id: str
    allowed_root_page_ids: frozenset[str] = frozenset()
    allowed_data_source_ids: frozenset[str] = frozenset()
    label: str = ""

    def __post_init__(self) -> None:
        workspace = str(self.workspace_id or "").strip()
        if not workspace:
            raise NotionKnowledgeError("notion_binding_workspace_required")
        if workspace.lower() in RESERVED_WORKSPACE_IDS:
            raise NotionKnowledgeError("notion_binding_workspace_reserved")
        if not self.allowed_root_page_ids and not self.allowed_data_source_ids:
            raise NotionKnowledgeError("notion_binding_scope_required")
        normalized_roots = _id_set(tuple(self.allowed_root_page_ids))
        normalized_sources = _id_set(tuple(self.allowed_data_source_ids))
        if len(normalized_roots) != len(self.allowed_root_page_ids) or len(
            normalized_sources
        ) != len(self.allowed_data_source_ids):
            raise NotionKnowledgeError("notion_binding_source_id_invalid")
        if not normalized_roots and not normalized_sources:
            raise NotionKnowledgeError("notion_binding_scope_required")
        # Store normalized ids so comparisons against API payloads are stable.
        object.__setattr__(self, "allowed_root_page_ids", normalized_roots)
        object.__setattr__(self, "allowed_data_source_ids", normalized_sources)
        if len(str(self.label or "")) > 120:
            raise NotionKnowledgeError("notion_binding_label_too_long")

    def scoped_ids(self) -> frozenset[str]:
        return frozenset(self.allowed_root_page_ids | self.allowed_data_source_ids)


@runtime_checkable
class NotionBindingStore(Protocol):
    def binding_for(self, workspace_id: str) -> WorkspaceNotionBinding | None: ...


@dataclass(frozen=True)
class NotionKnowledgeSettings:
    """Configuration resolved from the environment. Holds no credential."""

    enabled: bool = False
    api_version: str = DEFAULT_API_VERSION
    base_url: str = DEFAULT_BASE_URL
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 20.0
    max_response_bytes: int = 2_000_000
    max_source_age_seconds: float = 2_592_000.0
    max_results: int = DEFAULT_EXTERNAL_LIMIT
    max_excerpt_chars: int = MAX_EXCERPT_CHARS
    include_content: bool = True
    search_object_types: tuple[str, ...] = (SOURCE_KIND_PAGE,)
    max_verification_requests: int = DEFAULT_MAX_VERIFICATION_REQUESTS

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise NotionKnowledgeError("notion_configuration_invalid")
        if not _ISO_DATE.match(str(self.api_version or "")):
            raise NotionKnowledgeError("notion_api_version_invalid")
        parsed = httpx.URL(str(self.base_url or ""))
        if parsed.scheme != "https":
            raise NotionKnowledgeError("notion_base_url_insecure")
        host = (parsed.host or "").lower()
        # The bearer credential must never be sent to an arbitrary host.
        if host not in ALLOWED_HOSTS and host not in LOCAL_HOSTS:
            raise NotionKnowledgeError("notion_base_url_not_allowed")
        if parsed.userinfo or parsed.query or parsed.fragment:
            raise NotionKnowledgeError("notion_base_url_invalid")
        for name in ("connect_timeout_seconds", "read_timeout_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise NotionKnowledgeError("notion_configuration_invalid")
        if not 1 <= int(self.max_results) <= MAX_EXTERNAL_LIMIT:
            raise NotionKnowledgeError("notion_configuration_invalid")
        if not 100 <= int(self.max_excerpt_chars) <= MAX_EXCERPT_CHARS:
            raise NotionKnowledgeError("notion_configuration_invalid")
        if not 1024 <= int(self.max_response_bytes) <= 50_000_000:
            raise NotionKnowledgeError("notion_configuration_invalid")
        if float(self.max_source_age_seconds) < 0:
            raise NotionKnowledgeError("notion_configuration_invalid")
        if not 2 <= int(self.max_verification_requests) <= 200:
            raise NotionKnowledgeError("notion_configuration_invalid")
        if not isinstance(self.include_content, bool):
            raise NotionKnowledgeError("notion_configuration_invalid")
        invalid = [
            value for value in self.search_object_types
            if value not in {SOURCE_KIND_PAGE, SOURCE_KIND_DATA_SOURCE}
        ]
        if invalid or not self.search_object_types:
            raise NotionKnowledgeError("notion_configuration_invalid")

    @classmethod
    def from_environment(
        cls, environ: Mapping[str, str] | None = None
    ) -> "NotionKnowledgeSettings":
        source = os.environ if environ is None else environ
        object_types = tuple(
            value.strip().lower()
            for value in (source.get(SEARCH_OBJECT_TYPES_ENV) or SOURCE_KIND_PAGE).split(",")
            if value.strip()
        )
        return cls(
            enabled=_flag(source, ENABLED_ENV, default=False),
            api_version=(source.get(API_VERSION_ENV) or "").strip() or DEFAULT_API_VERSION,
            base_url=(source.get(BASE_URL_ENV) or "").strip() or DEFAULT_BASE_URL,
            connect_timeout_seconds=_bounded_float(
                source, CONNECT_TIMEOUT_ENV, 5.0, minimum=0.5, maximum=30.0
            ),
            read_timeout_seconds=_bounded_float(
                source, READ_TIMEOUT_ENV, 20.0, minimum=1.0, maximum=120.0
            ),
            max_source_age_seconds=_bounded_float(
                source, MAX_SOURCE_AGE_ENV, 2_592_000.0, minimum=0.0, maximum=315_360_000.0
            ),
            max_results=_bounded_int(
                source, MAX_RESULTS_ENV, DEFAULT_EXTERNAL_LIMIT,
                minimum=1, maximum=MAX_EXTERNAL_LIMIT,
            ),
            include_content=_flag(source, INCLUDE_CONTENT_ENV, default=True),
            search_object_types=object_types or (SOURCE_KIND_PAGE,),
            max_verification_requests=_bounded_int(
                source, MAX_VERIFICATION_REQUESTS_ENV,
                DEFAULT_MAX_VERIFICATION_REQUESTS, minimum=2, maximum=200,
            ),
        )

    def redacted(self) -> dict[str, Any]:
        """Non-secret projection safe for logs, readiness and API responses."""
        return {
            "provider": PROVIDER_NAME,
            "enabled": self.enabled,
            "api_version": self.api_version,
            "base_url": self.base_url,
            "connect_timeout_seconds": self.connect_timeout_seconds,
            "read_timeout_seconds": self.read_timeout_seconds,
            "max_source_age_seconds": self.max_source_age_seconds,
            "max_results": self.max_results,
            "include_content": self.include_content,
            "search_object_types": list(self.search_object_types),
            "max_verification_requests": self.max_verification_requests,
            "read_only": True,
            "publish_permitted": False,
        }


class EnvironmentNotionCredentialResolver:
    """Single-deployment credential bridge.

    The token is read from one environment variable and handed out only to
    workspaces named in ``KDO_NOTION_ALLOWED_WORKSPACES``. This is deliberately
    narrow: one process, one token, explicit workspace allowlist. Multi-tenant
    deployments must supply a durable per-workspace resolver instead.
    """

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        source = os.environ if environ is None else environ
        self._token = (source.get(TOKEN_ENV) or "").strip()
        self._allowed = frozenset(
            value.strip()
            for value in (source.get(ALLOWED_WORKSPACES_ENV) or "").split(",")
            if value.strip()
        )

    @property
    def credential_ref(self) -> str:
        return f"env:{TOKEN_ENV}"

    def resolve(self, workspace_id: str) -> NotionCredential | None:
        workspace = str(workspace_id or "").strip()
        if not workspace or not self._token:
            return None
        if workspace not in self._allowed:
            return None
        return NotionCredential(token=self._token, credential_ref=self.credential_ref)


class EnvironmentNotionBindingStore:
    """Bindings parsed from ``KDO_NOTION_WORKSPACE_BINDINGS`` (JSON object).

    Shape::

        {
          "<workspace_id>": {
            "label": "Support docs",
            "allowed_root_page_ids": ["00000000-0000-0000-0000-000000000000"],
            "allowed_data_source_ids": []
          }
        }

    A malformed payload yields no bindings at all (fail closed) rather than a
    partially trusted set.
    """

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        source = os.environ if environ is None else environ
        self._bindings: dict[str, WorkspaceNotionBinding] = {}
        self._error: str = ""
        raw = (source.get(BINDINGS_ENV) or "").strip()
        if not raw:
            return
        try:
            payload = json.loads(raw)
        except ValueError:
            self._error = "notion_bindings_not_json"
            return
        if not isinstance(payload, dict):
            self._error = "notion_bindings_not_object"
            return
        parsed: dict[str, WorkspaceNotionBinding] = {}
        for workspace, spec in payload.items():
            if not isinstance(spec, dict):
                self._error = "notion_binding_entry_invalid"
                return
            try:
                binding = WorkspaceNotionBinding(
                    workspace_id=str(workspace),
                    allowed_root_page_ids=_id_set(spec.get("allowed_root_page_ids") or ()),
                    allowed_data_source_ids=_id_set(spec.get("allowed_data_source_ids") or ()),
                    label=str(spec.get("label") or "")[:120],
                )
            except NotionKnowledgeError:
                self._error = "notion_binding_entry_invalid"
                return
            parsed[binding.workspace_id] = binding
        self._bindings = parsed

    @property
    def error(self) -> str:
        return self._error

    def binding_for(self, workspace_id: str) -> WorkspaceNotionBinding | None:
        return self._bindings.get(str(workspace_id or "").strip())


@dataclass(frozen=True)
class NotionReadiness:
    status: str
    reason_code: str
    checked: bool = False
    workspace_id: str = ""
    credential_ref: str = ""
    api_version: str = DEFAULT_API_VERSION
    status_code: int | None = None
    audit_failures: int = 0

    @property
    def ready(self) -> bool:
        return self.status == STATUS_OK


@dataclass(frozen=True)
class NotionSourceRef:
    """A previously retrieved source that needs re-checking."""

    source_id: str
    source_kind: str = SOURCE_KIND_PAGE
    last_edited_at: str | None = None


@dataclass(frozen=True)
class NotionSourceVerification:
    source_id: str
    workspace_id: str
    status: str
    checked_at: str
    last_edited_at: str | None = None
    age_seconds: float | None = None
    reason_code: str = ""


SOURCE_PRESENT = "present"
SOURCE_CHANGED = "changed"
SOURCE_TRASHED = "trashed"
SOURCE_INACCESSIBLE = "inaccessible"
SOURCE_REVOKED = "revoked"
SOURCE_RESTRICTED = "restricted"
SOURCE_OUT_OF_SCOPE = "out_of_scope"
SOURCE_STALE = "stale"
SOURCE_UNKNOWN = "unknown"


class _RequestBudget:
    """Bounds how many verification calls one retrieval may spend."""

    def __init__(self, remaining: int) -> None:
        self.remaining = max(0, int(remaining))

    def spend(self) -> None:
        if self.remaining <= 0:
            raise _BudgetExhausted()
        self.remaining -= 1


class _BudgetExhausted(RuntimeError):
    pass


_STATUS_REASONS = {
    400: "notion_request_invalid",
    401: "notion_authentication_failed",
    403: "notion_restricted",
    404: "notion_not_found",
    409: "notion_conflict",
    429: "notion_rate_limited",
}

_AUTH_REASONS = frozenset({"notion_authentication_failed"})

# Reasons that mean "this one page is not readable now" while the credential's
# scope is still proven. They exclude that candidate and never emit evidence
# from content that was not read. Everything else - 401, 403, 429, 5xx,
# timeouts, transport and integrity failures - fails the whole retrieval,
# because once the credential or the provider stops answering, the scope of
# every remaining candidate is unproven again.
_CONTENT_UNAVAILABLE_REASONS = {
    "notion_not_found": "source_inaccessible",
    "notion_request_invalid": "source_content_unavailable",
    "notion_conflict": "source_content_unavailable",
}


class NotionReadOnlyClient:
    """Narrow async client that can only issue the read operations above."""

    def __init__(
        self,
        settings: NotionKnowledgeSettings,
        credential: NotionCredential,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(settings, NotionKnowledgeSettings):
            raise NotionKnowledgeError("notion_settings_required")
        if not credential.configured:
            raise NotionKnowledgeError("notion_credential_empty")
        self.settings = settings
        self._secret = credential.token
        timeout = httpx.Timeout(
            settings.read_timeout_seconds, connect=settings.connect_timeout_seconds
        )
        self._http = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
            headers={
                "Authorization": f"Bearer {credential.token}",
                "Notion-Version": settings.api_version,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "KDO-Notion-Knowledge/1.0",
            },
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "NotionReadOnlyClient":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.aclose()

    def _redact(self, value: str) -> str:
        text = str(value or "")
        if self._secret:
            text = text.replace(self._secret, "[redacted]")
        text = _TOKEN_PREFIX.sub("[secret]", text)
        return sanitize_error_message(text, _MAX_DETAIL_CHARS)

    @staticmethod
    def _provider_detail(response: httpx.Response) -> str | None:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        detail: Any = None
        if isinstance(payload, dict):
            for key in ("message", "code"):
                candidate = payload.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    detail = candidate
                    break
        if detail is None and response.text:
            detail = response.text
        if detail is None:
            return None
        return str(detail)[:1000]

    @staticmethod
    def is_read_operation(method: str, path: str) -> bool:
        upper = str(method or "").upper()
        for allowed_method, pattern in _READ_OPERATIONS:
            if upper == allowed_method and pattern.match(str(path or "")):
                return True
        return False

    async def _request(
        self, method: str, path: str, *, params: Mapping[str, Any] | None = None,
        json_body: Any = None,
    ) -> Any:
        if not self.is_read_operation(method, path):
            # Fail closed before any bytes leave the process. Notion could be
            # written to; this provider must never be able to try.
            raise NotionKnowledgeError("notion_operation_not_permitted")
        try:
            response = await self._http.request(method, path, params=params, json=json_body)
        except httpx.TimeoutException:
            raise NotionKnowledgeError("notion_timeout") from None
        except httpx.HTTPError:
            raise NotionKnowledgeError("notion_transport_error") from None

        request_id = response.headers.get("x-request-id")
        # Only 200 is a success for the read endpoints used here. Anything else
        # - including a redirect, which must never be followed with a bearer
        # token attached - fails closed.
        if response.status_code != 200:
            reason = _STATUS_REASONS.get(response.status_code)
            if reason is None:
                reason = (
                    "notion_provider_unavailable"
                    if response.status_code >= 500
                    else "notion_unexpected_status"
                )
            detail = self._provider_detail(response)
            raise NotionKnowledgeError(
                reason,
                status_code=response.status_code,
                request_id=request_id,
                provider_detail=self._redact(detail) if detail else None,
            )
        if len(response.content) > self.settings.max_response_bytes:
            raise NotionKnowledgeError(
                "notion_response_too_large",
                status_code=response.status_code,
                request_id=request_id,
            )
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise NotionKnowledgeError(
                "notion_response_invalid",
                status_code=response.status_code,
                request_id=request_id,
            ) from None

    async def search(self, query: str, *, page_size: int, object_type: str) -> Any:
        body: dict[str, Any] = {
            "query": sanitize_external_text(query, 500),
            "page_size": max(1, min(int(page_size), 100)),
            "filter": {"property": "object", "value": object_type},
        }
        return await self._request("POST", "/v1/search", json_body=body)

    async def get_page(self, page_id: str) -> Any:
        return await self._request("GET", f"/v1/pages/{_safe_id(page_id)}")

    async def get_block_children(self, block_id: str, *, page_size: int = 100) -> Any:
        return await self._request(
            "GET",
            f"/v1/blocks/{_safe_id(block_id)}/children",
            params={"page_size": max(1, min(int(page_size), 100))},
        )

    async def get_bot_user(self) -> Any:
        return await self._request("GET", "/v1/users/me")


def _safe_id(value: Any) -> str:
    """Return a validated Notion id path segment, or fail closed."""
    raw = str(value or "").strip()
    normalized = normalize_notion_id(raw)
    if not normalized:
        raise NotionKnowledgeError("notion_source_id_invalid")
    return normalized


def _rich_text_plain(rich_text: Any) -> str:
    if not isinstance(rich_text, list):
        return ""
    parts = []
    for item in rich_text:
        if isinstance(item, dict):
            text = item.get("plain_text")
            if text is None and isinstance(item.get("text"), dict):
                text = item["text"].get("content")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


_TEXT_BLOCK_TYPES = frozenset(
    {
        "paragraph",
        "heading_1",
        "heading_2",
        "heading_3",
        "bulleted_list_item",
        "numbered_list_item",
        "to_do",
        "quote",
        "callout",
        "code",
        "toggle",
        "template",
        "child_page",
    }
)


def flatten_block_text(blocks: Any, *, max_blocks: int = 120) -> str:
    """Join the text of text-bearing blocks; bounded and whitespace-normalized."""
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []
    for block in blocks[: max(1, int(max_blocks))]:
        if not isinstance(block, dict):
            continue
        block_type = str(block.get("type") or "")
        if block_type == "child_page":
            title = block.get("child_page")
            if isinstance(title, dict) and isinstance(title.get("title"), str):
                parts.append(title["title"])
            continue
        if block_type not in _TEXT_BLOCK_TYPES:
            continue
        payload = block.get(block_type)
        if not isinstance(payload, dict):
            continue
        text = _rich_text_plain(payload.get("rich_text"))
        if text:
            parts.append(text)
    return sanitize_external_text(" ".join(parts), MAX_EXCERPT_CHARS)


def _page_title(payload: Mapping[str, Any]) -> str:
    properties = payload.get("properties")
    if not isinstance(properties, dict):
        return ""
    for value in properties.values():
        if not isinstance(value, dict) or value.get("type") != "title":
            continue
        text = _rich_text_plain(value.get("title"))
        if text:
            return text[:_MAX_TITLE_PROPERTY_CHARS]
    return ""


def _object_title(payload: Mapping[str, Any]) -> str:
    title = _rich_text_plain(payload.get("title"))
    if title:
        return title[:_MAX_TITLE_PROPERTY_CHARS]
    return _page_title(payload)


class NotionKnowledgeProvider:
    """Workspace-scoped, read-only Notion retrieval."""

    provider_name = PROVIDER_NAME
    read_only = True
    publish_permitted = False

    def __init__(
        self,
        *,
        settings: NotionKnowledgeSettings,
        bindings: NotionBindingStore,
        credential_resolver: NotionCredentialResolver,
        audit_sink: KnowledgeAuditSink | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(settings, NotionKnowledgeSettings):
            raise NotionKnowledgeError("notion_settings_required")
        self.settings = settings
        self._bindings = bindings
        self._credentials = credential_resolver
        self._audit = audit_sink
        self._transport = transport
        self._audit_attempts = 0
        self._audit_recorded = 0
        self._audit_failures = 0

    # ------------------------------------------------------------------ audit
    def _record(self, entry: ExternalRetrievalAuditEntry) -> None:
        """Best-effort audit emission; never a durability guarantee.

        A sink failure must not break retrieval, so it is counted in
        ``audit_status()["failed"]`` and swallowed here. That means the audit
        entry can be lost: callers that need a durable trail must supply a sink
        that cannot fail silently (or read ``audit_status()`` and alert on
        ``failed > 0``).
        """
        self._audit_attempts += 1
        sink = self._audit
        if sink is None:
            return
        try:
            sink.record(entry)
        except Exception:
            self._audit_failures += 1
            return
        self._audit_recorded += 1

    def audit_status(self) -> dict[str, Any]:
        """Audit sink health, so a silent sink failure is at least countable."""
        return {
            "sink": type(self._audit).__name__ if self._audit is not None else None,
            "attempts": self._audit_attempts,
            "recorded": self._audit_recorded,
            "failed": self._audit_failures,
            "durable": False,
            "best_effort": True,
        }

    # -------------------------------------------------------------- readiness
    def readiness(self) -> NotionReadiness:
        """Configuration-only readiness: no credential read, no network."""
        if not self.settings.enabled:
            return NotionReadiness(
                status=STATUS_DISABLED,
                reason_code=REASON_PROVIDER_DISABLED,
                api_version=self.settings.api_version,
            )
        return NotionReadiness(
            status="configured",
            reason_code="notion_configured_unprobed",
            api_version=self.settings.api_version,
        )

    async def probe_readiness(self, workspace_id: str) -> NotionReadiness:
        """Non-mutating probe: ``GET /v1/users/me`` for one bound workspace."""
        prepared = self._prepare(workspace_id)
        if isinstance(prepared, NotionReadiness):
            return prepared
        binding, credential = prepared
        try:
            async with NotionReadOnlyClient(
                self.settings, credential, transport=self._transport
            ) as client:
                await client.get_bot_user()
        except NotionKnowledgeError as exc:
            status = (
                STATUS_UNAUTHORIZED
                if exc.reason in _AUTH_REASONS
                else STATUS_UNAVAILABLE
            )
            self._record(
                ExternalRetrievalAuditEntry(
                    event="notion.readiness",
                    workspace_id=binding.workspace_id,
                    provider=PROVIDER_NAME,
                    outcome=status,
                    reason_code=exc.reason,
                    binding_label=binding.label,
                )
            )
            return NotionReadiness(
                status=status,
                reason_code=exc.reason,
                checked=True,
                workspace_id=binding.workspace_id,
                credential_ref=credential.credential_ref,
                api_version=self.settings.api_version,
                status_code=exc.status_code,
                audit_failures=self._audit_failures,
            )
        self._record(
            ExternalRetrievalAuditEntry(
                event="notion.readiness",
                workspace_id=binding.workspace_id,
                provider=PROVIDER_NAME,
                outcome=STATUS_OK,
                reason_code="notion_ready",
                binding_label=binding.label,
            )
        )
        return NotionReadiness(
            status=STATUS_OK,
            reason_code="notion_ready",
            checked=True,
            workspace_id=binding.workspace_id,
            credential_ref=credential.credential_ref,
            api_version=self.settings.api_version,
            audit_failures=self._audit_failures,
        )

    # -------------------------------------------------------------- retrieval
    def _prepare(
        self, workspace_id: str
    ) -> NotionReadiness | tuple[WorkspaceNotionBinding, NotionCredential]:
        """Resolve binding and credential in fail-closed order.

        The credential is not touched until the workspace is known to be bound,
        so an unbound workspace cannot cause a token read at all.
        """
        if not self.settings.enabled:
            return NotionReadiness(
                status=STATUS_DISABLED,
                reason_code=REASON_PROVIDER_DISABLED,
                api_version=self.settings.api_version,
            )
        workspace = str(workspace_id or "").strip()
        if not workspace or workspace.lower() in RESERVED_WORKSPACE_IDS:
            return NotionReadiness(
                status=STATUS_NOT_BOUND,
                reason_code=REASON_WORKSPACE_NOT_BOUND,
                api_version=self.settings.api_version,
            )
        try:
            binding = self._bindings.binding_for(workspace)
        except Exception:
            binding = None
        if binding is None or binding.workspace_id != workspace:
            return NotionReadiness(
                status=STATUS_NOT_BOUND,
                reason_code=REASON_WORKSPACE_NOT_BOUND,
                workspace_id=workspace,
                api_version=self.settings.api_version,
            )
        try:
            credential = self._credentials.resolve(workspace)
        except Exception:
            credential = None
        if credential is None or not credential.configured:
            return NotionReadiness(
                status=STATUS_NOT_CONFIGURED,
                reason_code=REASON_CREDENTIALS_MISSING,
                workspace_id=workspace,
                api_version=self.settings.api_version,
            )
        return binding, credential

    async def retrieve(
        self, *, workspace_id: str, query: str, limit: int = DEFAULT_EXTERNAL_LIMIT
    ) -> ExternalKnowledgeResult:
        """Read bounded, authorized Notion evidence for one workspace.

        Expected provider failures are returned as result statuses rather than
        raised, so a caller can always compose native-first context. An
        authorization, rate-limit, outage, timeout or response-integrity
        failure withholds every snippet: once the credential or the provider
        stops answering, no candidate's scope is still proven.
        """
        workspace = str(workspace_id or "").strip()
        prepared = self._prepare(workspace)
        if isinstance(prepared, NotionReadiness):
            # Refusal is auditable: an operator can see that a workspace tried
            # to reach Notion and why it was denied, without any content.
            self._record(
                ExternalRetrievalAuditEntry(
                    event="notion.retrieval",
                    workspace_id=workspace,
                    provider=PROVIDER_NAME,
                    outcome=prepared.status,
                    reason_code=prepared.reason_code,
                    query_fingerprint=query_fingerprint(str(query or "")),
                )
            )
            return ExternalKnowledgeResult(
                provider=PROVIDER_NAME,
                workspace_id=workspace,
                status=prepared.status,
                reason_code=prepared.reason_code,
                retrieved_at=utc_now_iso(),
                api_version=self.settings.api_version,
            )
        binding, credential = prepared

        if not str(query or "").strip():
            return ExternalKnowledgeResult(
                provider=PROVIDER_NAME,
                workspace_id=workspace,
                status=STATUS_UNAVAILABLE,
                reason_code=REASON_QUERY_EMPTY,
                retrieved_at=utc_now_iso(),
                api_version=self.settings.api_version,
                binding_label=binding.label,
            )

        bounded_limit = max(1, min(int(limit), self.settings.max_results, MAX_EXTERNAL_LIMIT))
        snippets: list[ExternalKnowledgeSnippet] = []
        exclusions: list[SourceExclusion] = []
        candidate_count = 0
        budget = _RequestBudget(self.settings.max_verification_requests)
        retrieved_at = utc_now_iso()

        try:
            async with NotionReadOnlyClient(
                self.settings, credential, transport=self._transport
            ) as client:
                for object_type in self.settings.search_object_types:
                    if len(snippets) >= bounded_limit:
                        break
                    try:
                        payload = await client.search(
                            query, page_size=min(bounded_limit * 4, 25),
                            object_type=object_type,
                        )
                    except NotionKnowledgeError as exc:
                        return self._failed_result(
                            binding, exc, retrieved_at=retrieved_at,
                            exclusions=exclusions, query=query,
                        )
                    candidates = payload.get("results") if isinstance(payload, dict) else None
                    if not isinstance(candidates, list):
                        return self._failed_result(
                            binding, NotionKnowledgeError("notion_response_invalid"),
                            retrieved_at=retrieved_at, exclusions=exclusions,
                            query=query,
                        )
                    for candidate in candidates:
                        if len(snippets) >= bounded_limit:
                            break
                        candidate_count += 1
                        snippet, exclusion = await self._build_snippet(
                            client, candidate, binding, budget,
                            object_type=object_type, retrieved_at=retrieved_at,
                        )
                        if snippet is not None:
                            snippets.append(snippet)
                        elif exclusion is not None:
                            exclusions.append(exclusion)
        except _BudgetExhausted:
            # Defence in depth: no budget spend site may escape retrieve().
            return self._budget_result(
                binding, retrieved_at=retrieved_at, snippets=snippets,
                exclusions=exclusions, query=query,
            )
        except NotionKnowledgeError as exc:
            return self._failed_result(
                binding, exc, retrieved_at=retrieved_at,
                exclusions=exclusions, query=query,
            )

        if snippets and exclusions:
            status = STATUS_PARTIAL
            reason = "notion_partial_scope_filtering"
        elif snippets:
            status = STATUS_OK
            reason = "notion_retrieval_ok"
        elif candidate_count == 0:
            # No matches is a normal outcome, not a degraded provider.
            status = STATUS_OK
            reason = "notion_no_matches"
        else:
            status = STATUS_UNAVAILABLE
            reason = "notion_no_authorized_sources"

        self._record(
            ExternalRetrievalAuditEntry(
                event="notion.retrieval",
                workspace_id=binding.workspace_id,
                provider=PROVIDER_NAME,
                outcome=status,
                reason_code=reason,
                snippet_count=len(snippets),
                excluded_count=len(exclusions),
                query_fingerprint=query_fingerprint(query),
                source_ids=tuple(snippet.source_id for snippet in snippets),
                binding_label=binding.label,
            )
        )
        return ExternalKnowledgeResult(
            provider=PROVIDER_NAME,
            workspace_id=binding.workspace_id,
            status=status,
            reason_code=reason,
            snippets=tuple(snippets),
            exclusions=tuple(exclusions),
            retrieved_at=retrieved_at,
            api_version=self.settings.api_version,
            binding_label=binding.label,
        )

    def _budget_result(
        self,
        binding: WorkspaceNotionBinding,
        *,
        retrieved_at: str,
        snippets: Sequence[ExternalKnowledgeSnippet],
        exclusions: Sequence[SourceExclusion],
        query: str,
    ) -> ExternalKnowledgeResult:
        """Partial evidence on budget exhaustion: only authorized snippets."""
        status = STATUS_PARTIAL if snippets else STATUS_UNAVAILABLE
        self._record(
            ExternalRetrievalAuditEntry(
                event="notion.retrieval",
                workspace_id=binding.workspace_id,
                provider=PROVIDER_NAME,
                outcome=status,
                reason_code="notion_request_budget_exhausted",
                snippet_count=len(snippets),
                excluded_count=len(exclusions),
                query_fingerprint=query_fingerprint(query),
                source_ids=tuple(snippet.source_id for snippet in snippets),
                binding_label=binding.label,
            )
        )
        return ExternalKnowledgeResult(
            provider=PROVIDER_NAME,
            workspace_id=binding.workspace_id,
            status=status,
            reason_code="notion_request_budget_exhausted",
            snippets=tuple(snippets),
            exclusions=tuple(exclusions),
            retrieved_at=retrieved_at,
            api_version=self.settings.api_version,
            binding_label=binding.label,
        )

    def _failed_result(
        self,
        binding: WorkspaceNotionBinding,
        exc: NotionKnowledgeError,
        *,
        retrieved_at: str,
        exclusions: Sequence[SourceExclusion],
        query: str,
    ) -> ExternalKnowledgeResult:
        status = (
            STATUS_UNAUTHORIZED
            if exc.reason in _AUTH_REASONS
            else STATUS_UNAVAILABLE
        )
        self._record(
            ExternalRetrievalAuditEntry(
                event="notion.retrieval",
                workspace_id=binding.workspace_id,
                provider=PROVIDER_NAME,
                outcome=status,
                reason_code=exc.reason,
                snippet_count=0,
                excluded_count=len(exclusions),
                query_fingerprint=query_fingerprint(query),
                binding_label=binding.label,
            )
        )
        # Partial snippets are deliberately withheld: an authorization failure
        # means the scope of the remaining candidates is unproven.
        return ExternalKnowledgeResult(
            provider=PROVIDER_NAME,
            workspace_id=binding.workspace_id,
            status=status,
            reason_code=exc.reason,
            snippets=(),
            exclusions=tuple(exclusions),
            retrieved_at=retrieved_at,
            api_version=self.settings.api_version,
            binding_label=binding.label,
        )

    async def _build_snippet(
        self,
        client: NotionReadOnlyClient,
        candidate: Any,
        binding: WorkspaceNotionBinding,
        budget: _RequestBudget,
        *,
        object_type: str,
        retrieved_at: str,
    ) -> tuple[ExternalKnowledgeSnippet | None, SourceExclusion | None]:
        if not isinstance(candidate, dict):
            return None, SourceExclusion(reason="candidate_invalid")
        source_id = normalize_notion_id(candidate.get("id"))
        if not source_id:
            return None, SourceExclusion(reason="candidate_id_invalid")
        if candidate.get("in_trash") is True:
            return None, SourceExclusion(reason="source_trashed", source_id=source_id)

        try:
            authorized, detail = await self._within_binding(client, candidate, binding, budget)
        except _BudgetExhausted:
            return None, SourceExclusion(
                reason="ancestry_verification_budget_exhausted", source_id=source_id
            )
        except NotionKnowledgeError as exc:
            # A 404/403 while walking parents means this ancestor is not
            # reachable under the token, so the candidate's ownership cannot be
            # proven: exclude it, never treat it as evidence. This is
            # deliberately not the same as a 403 on content of a page that was
            # already proven to be in scope (see _build_snippet), which fails
            # the whole retrieval.
            if exc.reason in {"notion_not_found", "notion_restricted"}:
                return None, SourceExclusion(
                    reason="outside_workspace_scope", source_id=source_id
                )
            raise
        if not authorized:
            return None, SourceExclusion(reason=detail, source_id=source_id)

        title = sanitize_external_text(_object_title(candidate), MAX_TITLE_CHARS)
        url = str(candidate.get("url") or "")[:MAX_URL_CHARS]
        excerpt = ""
        truncated = False
        if self.settings.include_content and object_type == SOURCE_KIND_PAGE:
            try:
                excerpt, truncated = await self._excerpt(client, source_id, budget)
            except _BudgetExhausted:
                return None, SourceExclusion(
                    reason="excerpt_budget_exhausted", source_id=source_id
                )
            except NotionKnowledgeError as exc:
                exclusion_reason = _CONTENT_UNAVAILABLE_REASONS.get(exc.reason)
                if exclusion_reason is None:
                    # 401 (revoked), 403 (capability removed), 429, 5xx,
                    # timeouts, transport and integrity failures: this page was
                    # proven to be in scope, so a refusal here means scope is no
                    # longer proven for anything. Fail the retrieval.
                    raise
                # Deleted, unshared or unreadable content: exclude the candidate
                # instead of emitting a title-only snippet, so no evidence is
                # ever produced from content that was not read.
                return None, SourceExclusion(
                    reason=exclusion_reason, source_id=source_id
                )

        return (
            ExternalKnowledgeSnippet(
                provider=PROVIDER_NAME,
                workspace_id=binding.workspace_id,
                source_kind=object_type,
                source_id=source_id,
                title=title,
                url=url,
                excerpt=excerpt,
                retrieved_at=retrieved_at,
                last_edited_at=_as_iso_or_none(candidate.get("last_edited_time")),
                api_version=self.settings.api_version,
                binding_label=binding.label,
                truncated=truncated,
            ),
            None,
        )

    async def _excerpt(
        self, client: NotionReadOnlyClient, page_id: str, budget: _RequestBudget
    ) -> tuple[str, bool]:
        """Read a bounded excerpt without swallowing any provider failure.

        Raises ``NotionKnowledgeError`` for authorization, rate-limit, outage,
        transport and integrity failures and ``_BudgetExhausted`` when the
        retrieval budget is spent. The caller decides whether that is a
        candidate exclusion or a failed retrieval; this method never converts a
        failure into empty content.
        """
        budget.spend()
        payload = await client.get_block_children(page_id, page_size=100)
        blocks = payload.get("results") if isinstance(payload, dict) else None
        text = flatten_block_text(blocks)
        truncated = bool(isinstance(payload, dict) and payload.get("has_more"))
        if len(text) >= self.settings.max_excerpt_chars or truncated:
            truncated = True
        return text[: self.settings.max_excerpt_chars], truncated

    async def _within_binding(
        self,
        client: NotionReadOnlyClient,
        candidate: Mapping[str, Any],
        binding: WorkspaceNotionBinding,
        budget: _RequestBudget,
    ) -> tuple[bool, str]:
        """True only when the candidate is inside this workspace's Notion roots.

        Notion search returns everything the *connection* can see, which may
        span tenants. Descending from an allowed root is the tenant boundary.
        """
        scoped = binding.scoped_ids()
        candidate_id = normalize_notion_id(candidate.get("id"))
        if not candidate_id:
            return False, "candidate_id_invalid"
        if candidate_id in scoped:
            return True, "authorized"
        node: Mapping[str, Any] = candidate
        for _ in range(8):
            parent = node.get("parent")
            if not isinstance(parent, dict):
                return False, "candidate_parent_missing"
            parent_type = str(parent.get("type") or "")
            if parent_type == "page_id":
                parent_id = normalize_notion_id(parent.get("page_id"))
                if not parent_id:
                    return False, "candidate_parent_invalid"
                if parent_id in scoped:
                    return True, "authorized"
                budget.spend()
                fetched = await client.get_page(parent_id)
                if not isinstance(fetched, dict):
                    return False, "candidate_parent_invalid"
                node = fetched
                continue
            if parent_type in {"data_source_id", "database_id"}:
                for key in ("data_source_id", "database_id"):
                    parent_id = normalize_notion_id(parent.get(key))
                    if parent_id and parent_id in scoped:
                        return True, "authorized"
                return False, "outside_workspace_scope"
            if parent_type == "workspace":
                return False, "outside_workspace_scope"
            return False, "candidate_parent_invalid"
        return False, "ancestry_depth_exceeded"

    # ------------------------------------------------------------- revalidate
    async def verify_sources(
        self, *, workspace_id: str, sources: Sequence[NotionSourceRef]
    ) -> tuple[NotionSourceVerification, ...]:
        """Re-check previously cited sources for change, trash or revocation.

        ``retrieve`` emits *descendant* page ids after proving their ancestry, so
        scope cannot be decided by id membership alone: every source is fetched
        at most once (metadata only, never content) and its ancestry is
        re-proven under a bound root with the same bounded request budget.
        Binding roots stay direct scope and cost no extra request.

        Notion reports a deleted page and a page that was never shared with the
        connection identically (404 ``object_not_found``), so both map to
        ``inaccessible`` rather than being guessed apart. A credential failure
        stops verification: the failing source and every remaining one are
        reported ``revoked`` without further requests.
        """
        workspace = str(workspace_id or "").strip()
        prepared = self._prepare(workspace)
        checked_at = utc_now_iso()
        if isinstance(prepared, NotionReadiness):
            return tuple(
                NotionSourceVerification(
                    source_id=str(getattr(source, "source_id", "") or ""),
                    workspace_id=workspace,
                    status=SOURCE_UNKNOWN,
                    checked_at=checked_at,
                    reason_code=prepared.reason_code,
                )
                for source in sources
            )
        binding, credential = prepared
        results: list[NotionSourceVerification] = []
        revoked = False
        # A caller-supplied list is not trusted to be small: checking more than
        # the per-retrieval budget would issue unbounded sequential requests.
        budget = _RequestBudget(self.settings.max_verification_requests)
        async with NotionReadOnlyClient(
            self.settings, credential, transport=self._transport
        ) as client:
            for source in sources:
                source_id = normalize_notion_id(getattr(source, "source_id", ""))
                if not source_id:
                    results.append(
                        NotionSourceVerification(
                            source_id=str(getattr(source, "source_id", "") or "")[:MAX_SOURCE_ID_CHARS],
                            workspace_id=binding.workspace_id,
                            status=SOURCE_UNKNOWN,
                            checked_at=checked_at,
                            reason_code="notion_source_id_invalid",
                        )
                    )
                    continue
                if revoked:
                    results.append(
                        NotionSourceVerification(
                            source_id=source_id,
                            workspace_id=binding.workspace_id,
                            status=SOURCE_REVOKED,
                            checked_at=checked_at,
                            reason_code="notion_authentication_failed",
                        )
                    )
                    continue
                try:
                    budget.spend()
                except _BudgetExhausted:
                    results.append(
                        NotionSourceVerification(
                            source_id=source_id,
                            workspace_id=binding.workspace_id,
                            status=SOURCE_UNKNOWN,
                            checked_at=checked_at,
                            reason_code="verification_budget_exhausted",
                        )
                    )
                    continue
                try:
                    payload = await client.get_page(source_id)
                except NotionKnowledgeError as exc:
                    if exc.reason in _AUTH_REASONS:
                        revoked = True
                        results.append(
                            NotionSourceVerification(
                                source_id=source_id,
                                workspace_id=binding.workspace_id,
                                status=SOURCE_REVOKED,
                                checked_at=checked_at,
                                reason_code=exc.reason,
                            )
                        )
                    elif exc.reason == "notion_not_found":
                        results.append(
                            NotionSourceVerification(
                                source_id=source_id,
                                workspace_id=binding.workspace_id,
                                status=SOURCE_INACCESSIBLE,
                                checked_at=checked_at,
                                reason_code=exc.reason,
                            )
                        )
                    elif exc.reason == "notion_restricted":
                        results.append(
                            NotionSourceVerification(
                                source_id=source_id,
                                workspace_id=binding.workspace_id,
                                status=SOURCE_RESTRICTED,
                                checked_at=checked_at,
                                reason_code=exc.reason,
                            )
                        )
                    else:
                        results.append(
                            NotionSourceVerification(
                                source_id=source_id,
                                workspace_id=binding.workspace_id,
                                status=SOURCE_UNKNOWN,
                                checked_at=checked_at,
                                reason_code=exc.reason,
                            )
                        )
                    continue
                if not isinstance(payload, dict):
                    results.append(
                        NotionSourceVerification(
                            source_id=source_id,
                            workspace_id=binding.workspace_id,
                            status=SOURCE_UNKNOWN,
                            checked_at=checked_at,
                            reason_code="notion_response_invalid",
                        )
                    )
                    continue
                # Scope must be re-proven before any status is reported: a
                # descendant was authorized by ancestry at retrieval time, and
                # its ancestors may have been moved, shared or revoked since.
                try:
                    authorized, scope_detail = await self._within_binding(
                        client, payload, binding, budget
                    )
                except _BudgetExhausted:
                    results.append(
                        NotionSourceVerification(
                            source_id=source_id,
                            workspace_id=binding.workspace_id,
                            status=SOURCE_UNKNOWN,
                            checked_at=checked_at,
                            reason_code="verification_budget_exhausted",
                        )
                    )
                    continue
                except NotionKnowledgeError as exc:
                    if exc.reason in _AUTH_REASONS:
                        revoked = True
                        status, reason = SOURCE_REVOKED, exc.reason
                    elif exc.reason == "notion_not_found":
                        status, reason = SOURCE_INACCESSIBLE, exc.reason
                    elif exc.reason == "notion_restricted":
                        status, reason = SOURCE_RESTRICTED, exc.reason
                    else:
                        status, reason = SOURCE_UNKNOWN, exc.reason
                    results.append(
                        NotionSourceVerification(
                            source_id=source_id,
                            workspace_id=binding.workspace_id,
                            status=status,
                            checked_at=checked_at,
                            reason_code=reason,
                        )
                    )
                    continue
                if not authorized:
                    # Unproven is treated as out of scope for evidence purposes:
                    # the source is reported, never reused.
                    results.append(
                        NotionSourceVerification(
                            source_id=source_id,
                            workspace_id=binding.workspace_id,
                            status=SOURCE_OUT_OF_SCOPE,
                            checked_at=checked_at,
                            reason_code=scope_detail,
                        )
                    )
                    continue
                if payload.get("in_trash") is True:
                    results.append(
                        NotionSourceVerification(
                            source_id=source_id,
                            workspace_id=binding.workspace_id,
                            status=SOURCE_TRASHED,
                            checked_at=checked_at,
                            last_edited_at=_as_iso_or_none(payload.get("last_edited_time")),
                            reason_code="source_trashed",
                        )
                    )
                    continue
                last_edited = _as_iso_or_none(payload.get("last_edited_time"))
                age = _age_seconds(last_edited)
                previous = _as_iso_or_none(getattr(source, "last_edited_at", None))
                if previous and last_edited and previous != last_edited:
                    status, reason = SOURCE_CHANGED, "source_changed"
                elif (
                    age is not None
                    and self.settings.max_source_age_seconds > 0
                    and age > self.settings.max_source_age_seconds
                ):
                    status, reason = SOURCE_STALE, "source_stale"
                else:
                    status, reason = SOURCE_PRESENT, "source_present"
                results.append(
                    NotionSourceVerification(
                        source_id=source_id,
                        workspace_id=binding.workspace_id,
                        status=status,
                        checked_at=checked_at,
                        last_edited_at=last_edited,
                        age_seconds=age,
                        reason_code=reason,
                    )
                )
        self._record(
            ExternalRetrievalAuditEntry(
                event="notion.source_verification",
                workspace_id=binding.workspace_id,
                provider=PROVIDER_NAME,
                outcome="ok" if results else "empty",
                reason_code="",
                snippet_count=0,
                excluded_count=sum(
                    1 for item in results if item.status != SOURCE_PRESENT
                ),
                source_ids=tuple(item.source_id for item in results),
                binding_label=binding.label,
            )
        )
        return tuple(results)


def _as_iso_or_none(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:40]


def _age_seconds(last_edited_at: str | None) -> float | None:
    if not last_edited_at:
        return None
    try:
        parsed = datetime.fromisoformat(last_edited_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds())


class NullNotionBindingStore:
    """Explicit "no workspace is bound" store."""

    def binding_for(self, workspace_id: str) -> WorkspaceNotionBinding | None:
        return None


class NullNotionCredentialResolver:
    """Explicit "no credential exists" resolver."""

    def resolve(self, workspace_id: str) -> NotionCredential | None:
        return None


def build_notion_knowledge_provider_from_environment(
    *,
    environ: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    credential_resolver: NotionCredentialResolver | None = None,
    binding_store: NotionBindingStore | None = None,
    audit_sink: KnowledgeAuditSink | None = None,
) -> NotionKnowledgeProvider | None:
    """Host composition seam: ``None`` unless explicitly enabled.

    Returning ``None`` when the flag is off keeps the integration out of every
    existing call path: no credential read, no binding parse, no HTTP client.
    """
    source = os.environ if environ is None else environ
    if not _flag(source, ENABLED_ENV, default=False):
        return None
    return NotionKnowledgeProvider(
        settings=NotionKnowledgeSettings.from_environment(source),
        bindings=binding_store or EnvironmentNotionBindingStore(source),
        credential_resolver=credential_resolver or EnvironmentNotionCredentialResolver(source),
        audit_sink=audit_sink,
        transport=transport,
    )


__all__ = [
    "API_VERSION_ENV",
    "ALLOWED_WORKSPACES_ENV",
    "BASE_URL_ENV",
    "BINDINGS_ENV",
    "DEFAULT_API_VERSION",
    "ENABLED_ENV",
    "EnvironmentNotionBindingStore",
    "EnvironmentNotionCredentialResolver",
    "INCLUDE_CONTENT_ENV",
    "MAX_RESULTS_ENV",
    "MAX_SOURCE_AGE_ENV",
    "NotionBindingStore",
    "NotionCredential",
    "NotionCredentialResolver",
    "NotionKnowledgeError",
    "NotionKnowledgeProvider",
    "NotionKnowledgeSettings",
    "NotionReadiness",
    "NotionReadOnlyClient",
    "NotionSourceRef",
    "NotionSourceVerification",
    "NullNotionBindingStore",
    "NullNotionCredentialResolver",
    "PROVIDER_NAME",
    "SEARCH_OBJECT_TYPES_ENV",
    "TOKEN_ENV",
    "WorkspaceNotionBinding",
    "build_notion_knowledge_provider_from_environment",
    "flatten_block_text",
    "normalize_notion_id",
]
