"""Canonical operational-attention read model.

Aggregates already-authoritative records into one workspace-scoped operator
surface. It composes:

* governed command transactions and approvals (``decisions`` / ``action_outbox``)
* Director tasks and alerts
* Meta Engine incidents
* outbox reconciliation work
* Guardian / security issues
* situation evidence gaps
* Director recommendations

It never creates, duplicates or mutates a source record, never calls a
provider, and never grants approval, admission, dispatch or execution
authority. Missing sources are reported honestly.
"""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Iterable, Mapping

from core.authorization import at_least
from services.director_recommendation_contract import (
    DirectorRecommendationV1,
    from_legacy_recommendation,
)
from services.operational_attention_contracts import (
    DECISION_QUEUE_SCHEMA,
    OPERATIONAL_ATTENTION_CONTRACT_VERSION,
    OPERATIONAL_ATTENTION_SCHEMA,
    READ_ONLY_AUTHORITY_NOTE,
    ActionPermissions,
    AttentionItem,
    AttentionKind,
    AttentionSeverity,
    AttentionSourceRef,
    DecisionQueueEntry,
    EvidenceRef,
    FRESHNESS_TTL_SECONDS,
    LifecycleApplicability,
    SourceHealth,
    SourceStatus,
    TenantScope,
    clamp_limit,
    compute_freshness,
    fingerprint,
    iso,
    paginate_decision_queue,
    paginate_items,
    parse_timestamp,
    stable_item_id,
    summarize_items,
    utc_now,
)
from services.operational_attention_sources import (
    SOURCE_ACTION_OUTBOX,
    SOURCE_DIRECTOR_ALERTS,
    SOURCE_DIRECTOR_RECOMMENDATIONS,
    SOURCE_DIRECTOR_TASKS,
    SOURCE_GOVERNED_DECISIONS,
    SOURCE_META_INCIDENTS,
    SOURCE_SECURITY_ALERTS,
    SOURCE_SECURITY_FINDINGS,
    SOURCE_SECURITY_INCIDENTS,
    SOURCE_SITUATION_EVIDENCE,
    ResolvedSources,
)


TERMINAL_OUTBOX_STATUSES = {"succeeded", "cancelled"}
TERMINAL_DIRECTOR_TASK_STATUSES = {"completed", "verified", "cancelled", "skipped"}
RESOLVED_SECURITY_STATUSES = {"resolved", "closed", "remediated", "accepted", "verified"}
TERMINAL_RECOMMENDATION_LIFECYCLES = {"DISMISSED", "SUPERSEDED"}

SEVERITY_FROM_RISK = {
    "critical": AttentionSeverity.CRITICAL.value,
    "high": AttentionSeverity.HIGH.value,
    "medium": AttentionSeverity.MEDIUM.value,
    "low": AttentionSeverity.LOW.value,
    "info": AttentionSeverity.INFO.value,
    "warning": AttentionSeverity.HIGH.value,
    "unknown": AttentionSeverity.MEDIUM.value,
}

GOVERNED_AUTHORITIES = [
    "KCPG_GATEWAY",
    "GOVERNANCE",
    "ACTION_KERNEL",
    "DURABLE_OUTBOX",
    "RECONCILIATION",
]

GOVERNED_ENDPOINT_TEMPLATES = [
    "/control-plane/action-intents/{intent_id}/approve",
    "/director/tasks/{task_id}/approve",
    "/api/v1/decisions/{decision_id}",
]

_SAFE_METADATA_KEYS = (
    "mission_id",
    "plan_id",
    "capability",
    "action_type",
    "decision_id",
    "intent_id",
    "execution_id",
    "correlation_id",
    "risk_level",
    "attempts",
    "reason",
    "error",
    "approved_by",
    "approved_at",
    "scope_type",
    "aggregate",
)


def _plain(value: Any) -> Any:
    return value.value if isinstance(value, Enum) else value


def _severity(value: Any, default: str = AttentionSeverity.MEDIUM.value) -> str:
    normalized = str(_plain(value) or "").strip().lower()
    return SEVERITY_FROM_RISK.get(normalized, default)


def _text(value: Any, limit: int = 300) -> str:
    text = str(_plain(value) or "").strip()
    return text[:limit]


def _safe_metadata(row: Mapping[str, Any], *, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Keep only bounded, non-secret operational fields."""
    merged: dict[str, Any] = {}
    for key in _SAFE_METADATA_KEYS:
        if key in row and row[key] is not None:
            value = row[key]
            if isinstance(value, (str, int, float, bool)):
                merged[key] = value if not isinstance(value, str) else value[:200]
    if payload:
        for key in _SAFE_METADATA_KEYS:
            if key in payload and payload[key] is not None and key not in merged:
                value = payload[key]
                if isinstance(value, (str, int, float, bool)):
                    merged[key] = value if not isinstance(value, str) else value[:200]
    return merged


def _payload(row: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = row.get("payload")
    return raw if isinstance(raw, Mapping) else {}


class OperationalAttentionReadModel:
    VERSION = OPERATIONAL_ATTENTION_CONTRACT_VERSION

    def __init__(self, workspace_id: str, *, caller_role: str = "viewer", now: datetime | None = None):
        scoped = str(workspace_id or "").strip()
        if not scoped:
            raise ValueError("workspace_id is required")
        self.workspace_id = scoped
        self.caller_role = str(caller_role or "viewer").strip().lower()
        self.now = now or utc_now()

    # ── shared item constructor ───────────────────────────────────────

    def _item(
        self,
        *,
        kind: str,
        source_system: str,
        authority: str,
        reference_table: str,
        reference_id: str,
        severity: str,
        status: str,
        lifecycle: str,
        title: str,
        summary: str,
        observed_at: Any,
        required_role: str,
        governed_endpoint: str | None,
        advisory_only: bool,
        tenant_scope: str = TenantScope.WORKSPACE.value,
        evidence_payload: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> AttentionItem:
        ttl = FRESHNESS_TTL_SECONDS.get(kind, 300)
        freshness = compute_freshness(observed_at, ttl, now=self.now)
        evidence = EvidenceRef(
            source=source_system,
            reference_id=str(reference_id),
            fingerprint=fingerprint(evidence_payload if evidence_payload is not None else {
                "kind": kind, "ref": reference_id, "status": status,
            }),
            observed_at=iso(parse_timestamp(observed_at)),
        )
        permissions = ActionPermissions(
            required_role=required_role,
            governed_endpoint=governed_endpoint,
            caller_role_satisfies_display=at_least(self.caller_role, required_role),
            advisory_only=advisory_only,
        )
        return AttentionItem(
            item_id=stable_item_id(kind, source_system, str(reference_id)),
            workspace_id=self.workspace_id,
            tenant_scope=tenant_scope,
            kind=kind,
            severity=severity,
            status=status,
            lifecycle_applicability=lifecycle,
            title=_text(title, 200),
            summary=_text(summary, 500),
            source=AttentionSourceRef(
                system=source_system,
                authority=authority,
                reference_table=reference_table,
                reference_id=str(reference_id),
                observed_at=iso(parse_timestamp(observed_at)),
            ),
            evidence=(evidence,),
            freshness=freshness,
            action_permissions=permissions,
            advisory_only=advisory_only,
            metadata=dict(metadata or {}),
        )

    # ── source projections ────────────────────────────────────────────

    def _command_items(self, sources: ResolvedSources) -> list[AttentionItem]:
        items: list[AttentionItem] = []
        outbox_by_decision: dict[str, Mapping[str, Any]] = {}
        for row in sources.action_outbox:
            decision_id = str(row.get("decision_id") or "").strip()
            if decision_id:
                outbox_by_decision.setdefault(decision_id, row)

        for row in sources.decisions:
            decision_id = str(row.get("decision_id") or row.get("id") or "").strip()
            if not decision_id:
                continue
            approved = bool(row.get("approved"))
            risk = str(row.get("risk_level") or "unknown")
            action_name = str(row.get("action_name") or "governed action")
            observed = row.get("created_at")
            outbox = outbox_by_decision.get(decision_id)
            if not approved:
                if row.get("outcome") or row.get("outcome_at"):
                    continue
                intent_id = str((outbox or {}).get("intent_id") or "").strip()
                # A decision without a linked action intent has no governed
                # approval endpoint. The decision read endpoint is evidence,
                # not an approval authority.
                endpoint = (
                    f"/control-plane/action-intents/{intent_id}/approve"
                    if intent_id
                    else None
                )
                items.append(
                    self._item(
                        kind=AttentionKind.COMMAND_APPROVAL.value,
                        source_system=SOURCE_GOVERNED_DECISIONS,
                        authority="governed_decision_gate",
                        reference_table="decisions",
                        reference_id=decision_id,
                        severity=_severity(risk),
                        status="pending_approval",
                        lifecycle=LifecycleApplicability.ACTIONABLE.value,
                        title=f"Approval required: {action_name}",
                        summary=_text(row.get("reason") or "Governed command awaits approval."),
                        observed_at=observed,
                        required_role="operator",
                        governed_endpoint=endpoint,
                        advisory_only=False,
                        evidence_payload={
                            "decision_id": decision_id, "approved": False, "risk": risk,
                            "action_name": action_name,
                        },
                        metadata={
                            **_safe_metadata(row),
                            "readEndpoint": f"/api/v1/decisions/{decision_id}",
                        },
                    )
                )
                continue
            if outbox is not None:
                # The outbox row is the canonical execution record; do not
                # duplicate it as a second decision-derived item.
                continue
            if row.get("outcome"):
                continue
            items.append(
                self._item(
                    kind=AttentionKind.COMMAND_EXECUTION.value,
                    source_system=SOURCE_GOVERNED_DECISIONS,
                    authority="governed_decision_gate",
                    reference_table="decisions",
                    reference_id=decision_id,
                    severity=_severity(risk),
                    status="approved_awaiting_dispatch",
                    lifecycle=LifecycleApplicability.MONITORING.value,
                    title=f"Approved command awaiting dispatch: {action_name}",
                    summary="Decision is approved but no outbox execution record exists yet.",
                    observed_at=observed,
                    required_role="operator",
                    governed_endpoint=f"/api/v1/decisions/{decision_id}",
                    advisory_only=False,
                    evidence_payload={
                        "decision_id": decision_id, "approved": True, "outbox": False,
                    },
                    metadata=_safe_metadata(row),
                )
            )

        for row in sources.action_outbox:
            status = str(row.get("status") or "").strip().lower()
            if status in TERMINAL_OUTBOX_STATUSES or not status:
                continue
            intent_id = str(row.get("intent_id") or row.get("id") or "").strip()
            if not intent_id:
                continue
            risk = str(row.get("risk_level") or "unknown")
            action_type = str(row.get("action_type") or "action")
            if status == "reconciliation_required":
                kind = AttentionKind.OUTBOX_RECONCILIATION.value
                severity = AttentionSeverity.CRITICAL.value
                lifecycle = LifecycleApplicability.ACTIONABLE.value
                title = f"Reconciliation required: {action_type}"
                endpoint = None
                required_role = "admin"
            elif status == "failed":
                kind = AttentionKind.COMMAND_EXECUTION.value
                severity = AttentionSeverity.HIGH.value
                lifecycle = LifecycleApplicability.ACTIONABLE.value
                title = f"Command failed: {action_type}"
                endpoint = None
                required_role = "operator"
            else:
                kind = AttentionKind.COMMAND_EXECUTION.value
                severity = _severity(risk)
                lifecycle = LifecycleApplicability.MONITORING.value
                title = f"Command {status}: {action_type}"
                endpoint = None
                required_role = "operator"
            items.append(
                self._item(
                    kind=kind,
                    source_system=SOURCE_ACTION_OUTBOX,
                    authority="governed_action_outbox",
                    reference_table="action_outbox",
                    reference_id=intent_id,
                    severity=severity,
                    status=status,
                    lifecycle=lifecycle,
                    title=title,
                    summary=_text(row.get("error") or f"Outbox status is {status}."),
                    observed_at=row.get("updated_at") or row.get("created_at"),
                    required_role=required_role,
                    governed_endpoint=endpoint,
                    advisory_only=False,
                    evidence_payload={
                        "intent_id": intent_id, "status": status, "attempts": row.get("attempts"),
                        "decision_id": row.get("decision_id"),
                    },
                    metadata=_safe_metadata(row),
                )
            )
        return items

    def _director_task_items(self, sources: ResolvedSources) -> list[AttentionItem]:
        items: list[AttentionItem] = []
        for row in sources.director_tasks:
            status = str(row.get("status") or "").strip().lower()
            if status in TERMINAL_DIRECTOR_TASK_STATUSES or not status:
                continue
            task_id = str(row.get("id") or "").strip()
            if not task_id:
                continue
            payload = _payload(row)
            if status == "approval_required":
                severity = AttentionSeverity.HIGH.value
                lifecycle = LifecycleApplicability.ACTIONABLE.value
                endpoint = f"/director/tasks/{task_id}/approve"
                required_role = "operator"
                title = "Director task awaiting approval"
            elif status == "failed":
                severity = AttentionSeverity.HIGH.value
                lifecycle = LifecycleApplicability.ACTIONABLE.value
                endpoint = f"/director/tasks/{task_id}"
                required_role = "operator"
                title = "Director task failed"
            elif status == "blocked":
                severity = AttentionSeverity.HIGH.value
                lifecycle = LifecycleApplicability.ACTIONABLE.value
                endpoint = f"/director/tasks/{task_id}"
                required_role = "operator"
                title = "Director task blocked"
            elif status == "flagged":
                severity = AttentionSeverity.MEDIUM.value
                lifecycle = LifecycleApplicability.MONITORING.value
                endpoint = f"/director/tasks/{task_id}"
                required_role = "viewer"
                title = "Director task flagged"
            else:
                severity = AttentionSeverity.LOW.value
                lifecycle = LifecycleApplicability.MONITORING.value
                endpoint = f"/director/tasks/{task_id}"
                required_role = "viewer"
                title = f"Director task {status}"
            capability = payload.get("capability") or payload.get("action") or payload.get("title")
            summary = (
                payload.get("reason")
                or payload.get("error")
                or (f"Capability: {capability}" if capability else f"Task status is {status}.")
            )
            items.append(
                self._item(
                    kind=AttentionKind.DIRECTOR_TASK.value,
                    source_system=SOURCE_DIRECTOR_TASKS,
                    authority="director_task_store",
                    reference_table="director_tasks",
                    reference_id=task_id,
                    severity=severity,
                    status=status,
                    lifecycle=lifecycle,
                    title=f"{title}: {capability}" if capability else title,
                    summary=_text(summary),
                    observed_at=row.get("updated_at") or row.get("created_at"),
                    required_role=required_role,
                    governed_endpoint=endpoint,
                    advisory_only=False,
                    evidence_payload={
                        "task_id": task_id, "status": status,
                        "mission_id": payload.get("mission_id"),
                    },
                    metadata=_safe_metadata(row, payload=payload),
                )
            )
        return items

    def _director_alert_items(self, sources: ResolvedSources) -> list[AttentionItem]:
        items: list[AttentionItem] = []
        for index, row in enumerate(sources.director_alerts):
            severity = _severity(row.get("level") or row.get("severity"))
            title = row.get("title") or row.get("message") or row.get("summary") or "Director alert"
            reference = str(
                row.get("id") or row.get("event_id") or f"alert-{fingerprint(row)[:16]}"
            )
            items.append(
                self._item(
                    kind=AttentionKind.DIRECTOR_ALERT.value,
                    source_system=SOURCE_DIRECTOR_ALERTS,
                    authority="director_runtime_alert_history",
                    reference_table="director_alert_history",
                    reference_id=reference,
                    severity=severity,
                    status=str(row.get("status") or "open"),
                    lifecycle=(
                        LifecycleApplicability.ACTIONABLE.value
                        if severity in {AttentionSeverity.HIGH.value, AttentionSeverity.CRITICAL.value}
                        else LifecycleApplicability.MONITORING.value
                    ),
                    title=_text(title, 200),
                    summary=_text(row.get("detail") or row.get("reason") or ""),
                    observed_at=row.get("timestamp") or row.get("created_at") or row.get("at"),
                    required_role="viewer",
                    governed_endpoint=None,
                    advisory_only=True,
                    tenant_scope=TenantScope.PLATFORM.value,
                    evidence_payload=row,
                    metadata={"index": index, "aggregate": False},
                )
            )
        return items

    def _meta_incident_items(self, sources: ResolvedSources) -> list[AttentionItem]:
        items: list[AttentionItem] = []
        for row in sources.meta_incidents:
            status = str(_plain(row.get("status")) or "open").strip().lower()
            if status in {"resolved", "closed"}:
                continue
            reference = str(row.get("id") or f"meta-{fingerprint(row)[:16]}")
            aggregate = bool(row.get("aggregate"))
            items.append(
                self._item(
                    kind=AttentionKind.META_INCIDENT.value,
                    source_system=SOURCE_META_INCIDENTS,
                    authority="meta_engine_incident_store",
                    reference_table="meta_engine_incidents",
                    reference_id=reference,
                    severity=_severity(row.get("severity")),
                    status=status,
                    lifecycle=(
                        LifecycleApplicability.MONITORING.value
                        if aggregate
                        else LifecycleApplicability.ACTIONABLE.value
                    ),
                    title=_text(row.get("title") or "Meta Engine incident"),
                    summary=_text(
                        row.get("root_cause")
                        or ("Persisted platform snapshot aggregate." if aggregate else "")
                    ),
                    observed_at=row.get("updated_at") or row.get("created_at") or row.get("timestamp"),
                    required_role="viewer",
                    governed_endpoint=None,
                    advisory_only=True,
                    tenant_scope=TenantScope.PLATFORM.value,
                    evidence_payload=row,
                    metadata={"aggregate": aggregate},
                )
            )
        return items

    def _security_items(self, sources: ResolvedSources) -> list[AttentionItem]:
        items: list[AttentionItem] = []
        projections = (
            (SOURCE_SECURITY_INCIDENTS, "security_incidents", sources.security_incidents, "Security incident"),
            (SOURCE_SECURITY_ALERTS, "security_alerts", sources.security_alerts, "Security alert"),
            (SOURCE_SECURITY_FINDINGS, "security_findings", sources.security_findings, "Security finding"),
        )
        for source_name, table, rows, label in projections:
            for row in rows:
                status = str(_plain(row.get("status")) or "open").strip().lower()
                if status in RESOLVED_SECURITY_STATUSES:
                    continue
                reference = str(row.get("id") or f"{table}-{fingerprint(row)[:16]}")
                severity = _severity(row.get("severity"))
                items.append(
                    self._item(
                        kind=AttentionKind.GUARDIAN_SECURITY_ISSUE.value,
                        source_system=source_name,
                        authority="security_operations_store",
                        reference_table=table,
                        reference_id=reference,
                        severity=severity,
                        status=status,
                        lifecycle=(
                            LifecycleApplicability.ACTIONABLE.value
                            if severity in {AttentionSeverity.HIGH.value, AttentionSeverity.CRITICAL.value}
                            else LifecycleApplicability.MONITORING.value
                        ),
                        title=f"{label}: {_text(row.get('title') or reference, 160)}",
                        summary=_text(row.get("description") or row.get("source") or ""),
                        observed_at=row.get("updated_at") or row.get("created_at"),
                        required_role="admin",
                        governed_endpoint=None,
                        advisory_only=False,
                        evidence_payload=row,
                        metadata=_safe_metadata(row),
                    )
                )
        return items

    def _situation_gap_items(self, sources: ResolvedSources) -> list[AttentionItem]:
        items: list[AttentionItem] = []
        for section, value in (sources.situation_sections or {}).items():
            state = str(value.get("state") or "").upper()
            data_class = str(value.get("dataClass") or "").upper()
            if state != "UNKNOWN" and data_class != "UNAVAILABLE":
                continue
            items.append(
                self._item(
                    kind=AttentionKind.SITUATION_EVIDENCE_GAP.value,
                    source_system=SOURCE_SITUATION_EVIDENCE,
                    authority="platform_control_plane_read_model",
                    reference_table="platform_control_plane_read_model",
                    reference_id=str(section),
                    severity=AttentionSeverity.MEDIUM.value,
                    status="evidence_unavailable",
                    lifecycle=LifecycleApplicability.ACTIONABLE.value,
                    title=f"Evidence gap: {section}",
                    summary=_text(
                        value.get("reason")
                        or value.get("authoritySource")
                        or "Source reported no usable evidence."
                    ),
                    observed_at=value.get("freshness") if isinstance(value.get("freshness"), str) else None,
                    required_role="viewer",
                    governed_endpoint=None,
                    advisory_only=True,
                    evidence_payload={"section": section, "state": state, "dataClass": data_class},
                    metadata={"section": section},
                )
            )
        return items

    def recommendations(self, sources: ResolvedSources) -> list[DirectorRecommendationV1]:
        recommendations: list[DirectorRecommendationV1] = []
        for row in sources.recommendations:
            try:
                recommendations.append(
                    from_legacy_recommendation(
                        row,
                        workspace_id=self.workspace_id,
                        ttl_seconds=FRESHNESS_TTL_SECONDS[AttentionKind.DIRECTOR_RECOMMENDATION.value],
                        now=self.now,
                    )
                )
            except Exception:
                # A single malformed row must not fabricate or crash the surface.
                continue
        return recommendations

    def _recommendation_items(
        self, recommendations: Iterable[DirectorRecommendationV1]
    ) -> list[AttentionItem]:
        items: list[AttentionItem] = []
        for recommendation in recommendations:
            lifecycle = recommendation.lifecycle
            expired = recommendation.is_expired_at(self.now)
            if lifecycle in TERMINAL_RECOMMENDATION_LIFECYCLES:
                continue
            severity = _severity(recommendation.impact.level)
            applicability = (
                LifecycleApplicability.RESOLVED.value
                if expired
                else LifecycleApplicability.ACTIONABLE.value
            )
            items.append(
                self._item(
                    kind=AttentionKind.DIRECTOR_RECOMMENDATION.value,
                    source_system=SOURCE_DIRECTOR_RECOMMENDATIONS,
                    authority="advisory_recommendation_ledger",
                    reference_table="business_intelligence_recommendations",
                    reference_id=recommendation.recommendation_id,
                    severity=severity,
                    status="expired" if expired else "active",
                    lifecycle=applicability,
                    title=recommendation.title,
                    summary=recommendation.rationale,
                    observed_at=recommendation.freshness.generated_at,
                    required_role="viewer",
                    governed_endpoint=None,
                    advisory_only=True,
                    evidence_payload=recommendation.as_dict(),
                    metadata={
                        "recommendationId": recommendation.recommendation_id,
                        "confidence": recommendation.confidence.as_dict(),
                        "impact": recommendation.impact.as_dict(),
                        "expiresAt": recommendation.freshness.expires_at,
                        "suggestedNextStep": recommendation.suggested_next_step.as_dict(),
                    },
                )
            )
        return items

    # ── composition ───────────────────────────────────────────────────

    def items(self, sources: ResolvedSources) -> list[AttentionItem]:
        candidates: list[AttentionItem] = []
        candidates.extend(self._command_items(sources))
        candidates.extend(self._director_task_items(sources))
        candidates.extend(self._director_alert_items(sources))
        candidates.extend(self._meta_incident_items(sources))
        candidates.extend(self._security_items(sources))
        candidates.extend(self._situation_gap_items(sources))
        candidates.extend(self._recommendation_items(self.recommendations(sources)))
        # Deterministic dedupe: one item per (kind, source, authoritative id).
        deduped: dict[str, AttentionItem] = {}
        for item in candidates:
            deduped.setdefault(item.item_id, item)
        return list(deduped.values())

    def decision_queue(self, sources: ResolvedSources) -> list[DecisionQueueEntry]:
        entries: dict[str, DecisionQueueEntry] = {}
        outbox_by_decision: dict[str, Mapping[str, Any]] = {}
        for row in sources.action_outbox:
            decision_id = str(row.get("decision_id") or "").strip()
            if decision_id:
                outbox_by_decision.setdefault(decision_id, row)

        for row in sources.decisions:
            if bool(row.get("approved")):
                continue
            if row.get("outcome") or row.get("outcome_at"):
                continue
            decision_id = str(row.get("decision_id") or row.get("id") or "").strip()
            if not decision_id:
                continue
            risk = str(row.get("risk_level") or "unknown")
            outbox = outbox_by_decision.get(decision_id)
            intent_id = str((outbox or {}).get("intent_id") or "").strip()
            endpoint = (
                f"/control-plane/action-intents/{intent_id}/approve"
                if intent_id
                else None
            )
            entry = DecisionQueueEntry(
                entry_id=f"dq:decision:{decision_id}",
                workspace_id=self.workspace_id,
                source_type="governed_decision",
                authoritative_table="decisions",
                authoritative_id=decision_id,
                title=str(row.get("action_name") or "Governed action"),
                risk=risk,
                status="pending_approval",
                requested_at=iso(parse_timestamp(row.get("created_at"))),
                required_role="operator",
                governed_endpoint=endpoint,
                governed_authority="KCPG_GATEWAY",
                freshness=compute_freshness(row.get("created_at"), 900, now=self.now),
                metadata={
                    "correlationId": row.get("correlation_id"),
                    "readEndpoint": f"/api/v1/decisions/{decision_id}",
                },
            )
            entries.setdefault(entry.entry_id, entry)

        for row in sources.director_tasks:
            if str(row.get("status") or "").strip().lower() != "approval_required":
                continue
            task_id = str(row.get("id") or "").strip()
            if not task_id:
                continue
            payload = _payload(row)
            entry = DecisionQueueEntry(
                entry_id=f"dq:director_task:{task_id}",
                workspace_id=self.workspace_id,
                source_type="director_task_approval",
                authoritative_table="director_tasks",
                authoritative_id=task_id,
                title=str(payload.get("capability") or payload.get("title") or "Director task"),
                risk=str(payload.get("risk") or "medium").lower(),
                status="approval_required",
                requested_at=iso(parse_timestamp(row.get("created_at"))),
                required_role="operator",
                governed_endpoint=f"/director/tasks/{task_id}/approve",
                governed_authority="DIRECTOR_GOVERNED_APPROVAL",
                freshness=compute_freshness(row.get("created_at"), 900, now=self.now),
                metadata=_safe_metadata(row, payload=payload),
            )
            entries.setdefault(entry.entry_id, entry)

        return list(entries.values())

    def _state(self, health: Iterable[SourceHealth]) -> str:
        statuses = [item.status for item in health]
        if not statuses:
            return "UNKNOWN"
        if all(status == SourceStatus.UNAVAILABLE.value for status in statuses):
            return "UNKNOWN"
        if any(status != SourceStatus.LIVE.value for status in statuses):
            return "DEGRADED"
        return "LIVE"

    def build(self, sources: ResolvedSources) -> dict[str, Any]:
        if str(sources.workspace_id) != self.workspace_id:
            raise PermissionError("source snapshot belongs to a different workspace")
        items = self.items(sources)
        recommendations = self.recommendations(sources)
        queue = self.decision_queue(sources)
        summary = summarize_items(items)
        summary["decisionQueue"] = len(queue)
        summary["recommendations"] = len(recommendations)
        summary["sourcesLive"] = sum(1 for h in sources.health if h.status == SourceStatus.LIVE.value)
        summary["sourcesUnavailable"] = sum(
            1 for h in sources.health if h.status == SourceStatus.UNAVAILABLE.value
        )
        return {
            "schema": OPERATIONAL_ATTENTION_SCHEMA,
            "contractVersion": self.VERSION,
            "generatedAt": iso(self.now),
            "workspaceId": self.workspace_id,
            "state": self._state(sources.health),
            "summary": summary,
            "sources": [health.as_dict() for health in sources.health],
            "items": [item.as_dict() for item in items],
            "decisionQueue": [entry.as_dict() for entry in queue],
            "recommendations": [recommendation.as_dict() for recommendation in recommendations],
            "authority": {
                "readOnly": True,
                "actionAuthorityGranted": False,
                "advisoryOnly": True,
                "governedAuthorities": GOVERNED_AUTHORITIES,
                "governedEndpointTemplates": GOVERNED_ENDPOINT_TEMPLATES,
                "note": READ_ONLY_AUTHORITY_NOTE,
            },
        }

    def build_decision_queue(self, sources: ResolvedSources) -> dict[str, Any]:
        if str(sources.workspace_id) != self.workspace_id:
            raise PermissionError("source snapshot belongs to a different workspace")
        queue = self.decision_queue(sources)
        return {
            "schema": DECISION_QUEUE_SCHEMA,
            "contractVersion": self.VERSION,
            "generatedAt": iso(self.now),
            "workspaceId": self.workspace_id,
            "state": self._state(sources.health),
            "summary": {
                "total": len(queue),
                "bySourceType": _count_by(queue, "source_type"),
                "byRisk": _count_by(queue, "risk"),
            },
            "sources": [health.as_dict() for health in sources.health],
            "entries": [entry.as_dict() for entry in queue],
            "authority": {
                "readOnly": True,
                "actionAuthorityGranted": False,
                "secondApprovalAuthorityCreated": False,
                "governedAuthorities": GOVERNED_AUTHORITIES,
                "governedEndpointTemplates": GOVERNED_ENDPOINT_TEMPLATES,
                "note": READ_ONLY_AUTHORITY_NOTE,
            },
        }

    def build_page(
        self,
        sources: ResolvedSources,
        *,
        limit: int = 50,
        cursor: str | None = None,
        kinds: Iterable[str] | None = None,
        severities: Iterable[str] | None = None,
        statuses: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Bounded, filtered operator page. The full snapshot stays available via ``build``."""
        if str(sources.workspace_id) != self.workspace_id:
            raise PermissionError("source snapshot belongs to a different workspace")
        bounded = clamp_limit(limit)
        filtered = _filter_items(self.items(sources), kinds, severities, statuses)
        page, next_cursor, has_more = paginate_items(
            filtered, workspace_id=self.workspace_id, limit=bounded, cursor=cursor
        )
        recommendations = self.recommendations(sources)
        queue = self.decision_queue(sources)
        summary = summarize_items(filtered)
        summary["decisionQueue"] = len(queue)
        summary["recommendations"] = len(recommendations)
        summary["sourcesLive"] = sum(1 for h in sources.health if h.status == SourceStatus.LIVE.value)
        summary["sourcesUnavailable"] = sum(
            1 for h in sources.health if h.status == SourceStatus.UNAVAILABLE.value
        )
        return {
            "schema": OPERATIONAL_ATTENTION_SCHEMA,
            "contractVersion": self.VERSION,
            "generatedAt": iso(self.now),
            "workspaceId": self.workspace_id,
            "state": self._state(sources.health),
            "summary": summary,
            "sources": [health.as_dict() for health in sources.health],
            "items": [item.as_dict() for item in page],
            "pagination": {
                "limit": bounded,
                "returned": len(page),
                "hasMore": has_more,
                "nextCursor": next_cursor,
                "filters": {
                    "kind": sorted(set(kinds or [])),
                    "severity": sorted(set(severities or [])),
                    "status": sorted(set(statuses or [])),
                },
            },
            "decisionQueueCount": len(queue),
            "recommendationCount": len(recommendations),
            "authority": {
                "readOnly": True,
                "actionAuthorityGranted": False,
                "advisoryOnly": True,
                "governedAuthorities": GOVERNED_AUTHORITIES,
                "governedEndpointTemplates": GOVERNED_ENDPOINT_TEMPLATES,
                "note": READ_ONLY_AUTHORITY_NOTE,
            },
        }

    def build_decision_queue_page(
        self,
        sources: ResolvedSources,
        *,
        limit: int = 50,
        cursor: str | None = None,
        source_types: Iterable[str] | None = None,
        risks: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        if str(sources.workspace_id) != self.workspace_id:
            raise PermissionError("source snapshot belongs to a different workspace")
        bounded = clamp_limit(limit)
        queue = self.decision_queue(sources)
        if source_types:
            allowed = {str(value) for value in source_types}
            queue = [entry for entry in queue if entry.source_type in allowed]
        if risks:
            allowed_risks = {str(value).lower() for value in risks}
            queue = [entry for entry in queue if entry.risk.lower() in allowed_risks]
        page, next_cursor, has_more = paginate_decision_queue(
            queue, workspace_id=self.workspace_id, limit=bounded, cursor=cursor
        )
        return {
            "schema": DECISION_QUEUE_SCHEMA,
            "contractVersion": self.VERSION,
            "generatedAt": iso(self.now),
            "workspaceId": self.workspace_id,
            "state": self._state(sources.health),
            "summary": {
                "total": len(queue),
                "bySourceType": _count_by(queue, "source_type"),
                "byRisk": _count_by(queue, "risk"),
            },
            "sources": [health.as_dict() for health in sources.health],
            "entries": [entry.as_dict() for entry in page],
            "pagination": {
                "limit": bounded,
                "returned": len(page),
                "hasMore": has_more,
                "nextCursor": next_cursor,
            },
            "authority": {
                "readOnly": True,
                "actionAuthorityGranted": False,
                "secondApprovalAuthorityCreated": False,
                "governedAuthorities": GOVERNED_AUTHORITIES,
                "governedEndpointTemplates": GOVERNED_ENDPOINT_TEMPLATES,
                "note": READ_ONLY_AUTHORITY_NOTE,
            },
        }

    def build_recommendations(self, sources: ResolvedSources) -> dict[str, Any]:
        if str(sources.workspace_id) != self.workspace_id:
            raise PermissionError("source snapshot belongs to a different workspace")
        recommendations = self.recommendations(sources)
        health = [h.as_dict() for h in sources.health if h.source == SOURCE_DIRECTOR_RECOMMENDATIONS]
        return {
            "schema": "DirectorRecommendationCollection/v1",
            "contractVersion": self.VERSION,
            "generatedAt": iso(self.now),
            "workspaceId": self.workspace_id,
            "state": self._state(sources.health),
            "summary": {
                "total": len(recommendations),
                "expired": sum(1 for rec in recommendations if rec.is_expired_at(self.now)),
                "advisoryOnly": True,
            },
            "sources": health,
            "recommendations": [recommendation.as_dict() for recommendation in recommendations],
            "authority": {
                "readOnly": True,
                "actionAuthorityGranted": False,
                "advisoryOnly": True,
                "note": READ_ONLY_AUTHORITY_NOTE,
            },
        }


def _filter_items(
    items: Iterable[AttentionItem],
    kinds: Iterable[str] | None,
    severities: Iterable[str] | None,
    statuses: Iterable[str] | None,
) -> list[AttentionItem]:
    kind_filter = {str(value) for value in kinds} if kinds else None
    severity_filter = {str(value).lower() for value in severities} if severities else None
    status_filter = {str(value).lower() for value in statuses} if statuses else None
    filtered: list[AttentionItem] = []
    for item in items:
        if kind_filter is not None and item.kind not in kind_filter:
            continue
        if severity_filter is not None and item.severity.lower() not in severity_filter:
            continue
        if status_filter is not None and item.status.lower() not in status_filter:
            continue
        filtered.append(item)
    return filtered


def _count_by(entries: Iterable[DecisionQueueEntry], attribute: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in entries:
        value = str(getattr(entry, attribute, "unknown"))
        counts[value] = counts.get(value, 0) + 1
    return counts


__all__ = [
    "OperationalAttentionReadModel",
    "GOVERNED_AUTHORITIES",
    "GOVERNED_ENDPOINT_TEMPLATES",
]
