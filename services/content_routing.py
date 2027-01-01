"""Universal, workspace-scoped content routing eligibility.

Every active brand in the authoritative brand registry is eligible for the
shared Scheduler -> Director -> Swarm content pipeline. Eligibility is derived
from the brand's owning workspace and active status. There is no manually
maintained brand-ID allowlist.

Eligibility is **not** publishing authority. It only decides whether a content
entry point may submit a Director mission request. Director admission, the
Action Kernel, approval policy, idempotency, and the governed publish handoff
remain independent gates.

The global feature control is a kill switch, not a per-brand rollout list.
Content routing is enabled by default. Setting
``KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED=false`` is an explicit
operator safe hold: every scheduled, queued, manual, retry and API content
entry point holds without publishing. It never restores the legacy direct
publish workflow.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Callable, Mapping

log = logging.getLogger("kanyoza.director.content_routing")

ROUTING_CONTRACT = "kdo.director.universal-content-routing.v1"

# Routine publishing is kept independent from Director/Swarm mission planning.
# The BrandScheduler workflow is the default route; Director is an explicit
# opt-in for advanced mission-driven publishing.
PUBLISHING_ROUTE_ENV = "KDO_CONTENT_PUBLISHING_ROUTE"
PUBLISHING_ENABLED_ENV = "KDO_CONTENT_PUBLISHING_ENABLED"
PUBLISHING_ROUTES = frozenset({"brand_scheduler", "director"})


def content_publishing_route() -> str:
    """Return the selected routine publishing route.

    Defaults to the established BrandScheduler -> PostPublishWorkflow ->
    Action Kernel path. "director" opts into mission-driven routing. Invalid
    values fail closed rather than selecting either execution path.
    """
    raw = os.getenv(PUBLISHING_ROUTE_ENV)
    value = str(raw or "brand_scheduler").strip().lower()
    aliases = {
        "scheduler": "brand_scheduler",
        "legacy_scheduler": "brand_scheduler",
        "director_swarm": "director",
    }
    value = aliases.get(value, value)
    return value if value in PUBLISHING_ROUTES else "invalid"


def content_publishing_enabled() -> bool:
    """Global emergency stop for both routine and Director publishing routes."""
    raw = os.getenv(PUBLISHING_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return True
    value = str(raw).strip().lower()
    if value in _FALSY:
        return False
    if value in _TRUTHY:
        return True
    log.error(
        "content.publishing.invalid_enabled_flag value=%r; failing closed",
        raw,
    )
    return False
ROUTING_FLAG = "KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED"
LEGACY_BRAND_ALLOWLIST_ENV = "KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS"
ROUTE_DECISION_EVENT = "director.content_route.decided"

INVALID_WORKSPACE_IDS = frozenset({"", "default", "unbound", "platform"})
_TRUTHY = frozenset({"1", "true", "yes", "on", "enabled"})
_FALSY = frozenset({"0", "false", "no", "off", "disabled"})


def concrete_workspace_id(value: Any) -> str:
    """Return a concrete tenant workspace id, or ``""`` for non-tenant scopes."""
    text = str(value or "").strip()
    return "" if text.lower() in INVALID_WORKSPACE_IDS else text


def brand_field(brand: Any, key: str) -> Any:
    if brand is None:
        return None
    if isinstance(brand, Mapping):
        return brand.get(key)
    return getattr(brand, key, None)


def normalize_brand_status(brand: Any) -> str:
    raw = brand_field(brand, "status")
    value = getattr(raw, "value", raw)
    return str(value or "").strip().lower()


def director_content_routing_flag_status() -> str:
    """Classify the global content-routing flag for operators and health checks.

    Returns ``enabled`` (unset or an explicit truthy value), ``disabled`` (an
    explicit falsy value) or ``invalid`` (an unrecognised value). An ``invalid``
    value is a fail-closed hold, never an implicit enable.
    """
    raw = os.getenv(ROUTING_FLAG)
    if raw is None or not str(raw).strip():
        return "enabled"
    value = str(raw).strip().lower()
    if value in _FALSY:
        return "disabled"
    if value in _TRUTHY:
        return "enabled"
    return "invalid"


def director_content_routing_enabled() -> bool:
    """Return whether the shared Director content pipeline is the active route.

    Enabled by default so every active brand is picked up automatically without
    an allowlist edit. The flag is a global kill switch only.

    A malformed value (for example a typo of ``false``) fails closed: the
    content route holds rather than silently continuing. The invalid value is
    surfaced through :func:`director_content_routing_flag_status` and an error
    log so an operator can correct it.
    """
    status = director_content_routing_flag_status()
    if status == "invalid":
        log.error(
            "content.routing.invalid_flag_value value=%r; failing closed "
            "(content routing held until corrected)",
            os.getenv(ROUTING_FLAG),
        )
        return False
    return status == "enabled"


def legacy_brand_allowlist_configured() -> bool:
    """Detect the retired per-brand rollout list without honouring it."""
    return bool(str(os.getenv(LEGACY_BRAND_ALLOWLIST_ENV) or "").strip())


@dataclass(frozen=True)
class ContentRouteDecision:
    """Observable, secret-free routing decision for one content entry point."""

    decision: str
    reason_code: str
    detail: str
    workspace_id: str = ""
    brand_id: str = ""
    brand_status: str = ""
    entry_point: str = ""
    phase: str = ""
    authority: str = "none"
    publishing_authority: bool = False

    @property
    def eligible(self) -> bool:
        return self.decision == "eligible"

    def as_event_payload(self) -> dict[str, Any]:
        return {
            "schema_version": ROUTING_CONTRACT,
            "entry_point": self.entry_point[:120],
            "phase": self.phase[:40],
            "decision": self.decision,
            "reason_code": self.reason_code[:120],
            "detail": self.detail[:300],
            "workspace_id": self.workspace_id[:128],
            "brand_id": self.brand_id[:128],
            "brand_status": self.brand_status[:40],
            "authority": self.authority,
            "publishing_authority": False,
        }


def evaluate_brand_content_eligibility(
    brand: Any,
    *,
    workspace_id: Any = None,
    entry_point: str = "",
    phase: str = "",
) -> ContentRouteDecision:
    """Derive eligibility from the authoritative workspace-scoped brand record.

    A brand is eligible only when:
    * the global content-routing control is enabled;
    * the brand exists with a non-empty id;
    * the brand belongs to a concrete tenant workspace;
    * the caller's workspace (when supplied) matches the brand's workspace;
    * the brand's status is ``active``.
    """
    brand_id = str(brand_field(brand, "id") or "").strip()
    brand_workspace = concrete_workspace_id(brand_field(brand, "workspace_id"))
    status = normalize_brand_status(brand)
    requested_workspace = (
        concrete_workspace_id(workspace_id) if workspace_id is not None else ""
    )

    def held(reason_code: str, detail: str) -> ContentRouteDecision:
        return ContentRouteDecision(
            decision="held",
            reason_code=reason_code,
            detail=detail,
            workspace_id=requested_workspace or brand_workspace,
            brand_id=brand_id,
            brand_status=status,
            entry_point=entry_point,
            phase=phase,
        )

    if not director_content_routing_enabled():
        return held(
            "content_routing_disabled_globally",
            "The global Director content-routing control is explicitly disabled.",
        )
    if brand is None:
        return held("brand_not_found", "No brand record was resolved.")
    if not brand_id:
        return held("brand_identity_missing", "The brand record has no stable id.")
    if not brand_workspace:
        return held(
            "brand_workspace_missing",
            "The brand is not bound to a concrete tenant workspace.",
        )
    if requested_workspace and requested_workspace != brand_workspace:
        return held(
            "brand_workspace_mismatch",
            "The brand does not belong to the requested workspace.",
        )
    if status != "active":
        return held(
            "brand_not_active",
            "Only active brands are scheduled for the shared content pipeline.",
        )

    return ContentRouteDecision(
        decision="eligible",
        reason_code="active_brand_in_workspace",
        detail="Active brand resolved in its owning workspace.",
        workspace_id=brand_workspace,
        brand_id=brand_id,
        brand_status=status,
        entry_point=entry_point,
        phase=phase,
    )


def hold_decision(
    *,
    reason_code: str,
    detail: str,
    entry_point: str,
    phase: str,
    workspace_id: Any = "",
    brand_id: Any = "",
    brand_status: Any = "",
) -> ContentRouteDecision:
    """Build a non-eligible decision for an entry point that cannot route."""
    return ContentRouteDecision(
        decision="held",
        reason_code=reason_code,
        detail=detail,
        workspace_id=concrete_workspace_id(workspace_id),
        brand_id=str(brand_id or "").strip(),
        brand_status=str(brand_status or "").strip().lower(),
        entry_point=entry_point,
        phase=phase,
    )


def record_content_route_decision(
    decision: ContentRouteDecision,
    *,
    event_sink: Callable[[str, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Log a structured decision and optionally publish it.

    Only bounded, non-secret routing metadata is emitted. Raw prompts, captions,
    credentials, and provider payloads are never included.
    """
    payload = decision.as_event_payload()
    rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if decision.eligible:
        log.info("content.route.eligible %s", rendered)
    else:
        log.warning("content.route.held %s", rendered)

    if event_sink is not None:
        try:
            event_sink(ROUTE_DECISION_EVENT, payload)
        except Exception as exc:  # telemetry must never block a decision
            log.warning(
                "content.route.telemetry_failed entry_point=%s error_type=%s",
                decision.entry_point[:120],
                type(exc).__name__,
            )
    return payload


__all__ = [
    "ContentRouteDecision",
    "INVALID_WORKSPACE_IDS",
    "LEGACY_BRAND_ALLOWLIST_ENV",
    "ROUTE_DECISION_EVENT",
    "ROUTING_CONTRACT",
    "ROUTING_FLAG",
    "brand_field",
    "concrete_workspace_id",
    "director_content_routing_enabled",
    "director_content_routing_flag_status",
    "evaluate_brand_content_eligibility",
    "hold_decision",
    "legacy_brand_allowlist_configured",
    "normalize_brand_status",
    "record_content_route_decision",
]
